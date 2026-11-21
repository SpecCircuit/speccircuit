"""Rootless Podman ``ExecutionEnvironment``.

Only this module spawns host processes for verification, and only the Podman executable
as an argument vector. Every container is created from a digest-pinned image with
``--pull=never``, no network, all capabilities dropped, no new privileges, a read-only root,
no host mounts, no host environment, bounded PIDs/memory/CPU/tmpfs, and a fixed non-root
user. The revision archive is streamed over stdin into the container where a stdlib-only
extractor validates it; the host never parses repository content.

This is local internal isolation for a trusted pilot. It is not cross-tenant protection,
and a successful run says nothing about semantic behavior.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import os
import re
import stat
import subprocess
import tarfile
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from time import monotonic
from uuid import uuid4

from speccircuit_core.execution import (
    ApprovedCommand,
    ArtifactIntegrityError,
    ArtifactRef,
    ArtifactSink,
    ArtifactStore,
    CommandResult,
    ContractModel,
    ExecutionAttempt,
    ExecutionCancelled,
    ExecutionInfrastructureError,
    ReportArtifact,
    ResourceLimits,
    RunSpec,
    SourceRevision,
    WorkspaceHandle,
)

from ..vcs.archive_policy import PREFIXED_ARCHIVE_MEDIA_TYPE
from .extract_archive import EXIT_REJECTED
from .extract_archive import SOURCE as EXTRACT_SOURCE
from .image import UNPINNED_IMAGE_DIGEST, is_unpinned_digest

_IMAGE_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_IMAGE_REFERENCE = re.compile(r"^[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*$")
_NAME_SAFE = re.compile(r"[^A-Za-z0-9_.-]")
_HOST_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "USER",
    "LANG",
    "TMPDIR",
    "XDG_RUNTIME_DIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "CONTAINERS_CONF",
    "CONTAINERS_STORAGE_CONF",
    "CONTAINERS_REGISTRIES_CONF",
    "DBUS_SESSION_BUS_ADDRESS",
)
CONTAINER_USER = "1000:1000"
CONTAINER_WORKSPACE = "/workspace"
CONTAINER_HOSTNAME = "verification"
MAX_ARCHIVE_ENTRIES = 200_000
# An installed node_modules tree is file-heavy; its archive gets a separate, larger bound.
MAX_DEPENDENCY_ENTRIES = 2_000_000
# Lockfiles at the revision root, in lookup order; the first present one keys the archive.
DEPENDENCY_LOCKFILES = (
    "pnpm-lock.yaml",
    "package-lock.json",
    "npm-shrinkwrap.json",
    "yarn.lock",
    "bun.lock",
)
_MAX_LOCKFILE_BYTES = 128 * 1024 * 1024
_DEPENDENCY_SUFFIXES = (".tar.gz", ".tgz", ".tar")
PODMAN_CONTROL_TIMEOUT_SECONDS = 60.0
TMP_BYTES_CAP = 256 * 1024 * 1024
# ``podman exec`` reports a process killed by signal N as exit 128+N; 137 also covers OOM.
_SIGNAL_EXIT_LOW = 129
_SIGNAL_EXIT_HIGH = 159
_OOM_EXIT = 137

REPORT_READER_SOURCE = r"""
import os
import sys
path = sys.argv[1]
limit = int(sys.argv[2])
if not os.path.lexists(path):
    sys.exit(3)
if os.path.islink(path) or not os.path.isfile(path):
    sys.exit(4)
size = os.path.getsize(path)
if size > limit:
    sys.exit(5)
with open(path, "rb") as handle:
    remaining = limit
    while remaining > 0:
        chunk = handle.read(min(65536, remaining))
        if not chunk:
            break
        sys.stdout.buffer.write(chunk)
        remaining -= len(chunk)
sys.stdout.flush()
sys.exit(0)
"""

# Runs before a command that expects reports, so that a report found afterwards was
# written during that command:
#
# * a file or symlink already at an expected report path is removed. It is either a report
#   an earlier command of the same attempt left behind or a file the reviewed revision
#   ships, and a runner that fails before writing its report would otherwise leave it to be
#   read as this command's evidence. Exit 3 when one cannot be removed;
# * the report's parent directory is created, because not every runner does that:
#   ``node --test --test-reporter-destination=<dir>/<file>`` fails with ENOENT when
#   ``<dir>`` is missing. A directory that cannot be created just yields a missing report.
#
# A working directory that does not exist is left alone; the command then fails as before.
REPORT_PREPARE_SOURCE = r"""
import os
import sys
base = sys.argv[1]
stale = False
if os.path.isdir(base):
    for relative in sys.argv[2:]:
        path = os.path.join(base, relative)
        try:
            if os.path.islink(path) or os.path.isfile(path):
                os.unlink(path)
        except OSError:
            pass
        if os.path.lexists(path):
            stale = True
            continue
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
        except OSError:
            pass
sys.exit(3 if stale else 0)
"""


@dataclass(frozen=True, slots=True)
class RunOutcome:
    """Bounded result of one host ``podman`` invocation."""

    returncode: int | None
    stdout: bytes
    stderr: bytes
    timed_out: bool = False
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    killed_on_overflow: bool = False


Runner = Callable[..., RunOutcome]


class PodmanPreflight(ContractModel):
    """Host readiness facts; VK9 refuses shadow/blocking start unless every field holds."""

    rootless: bool
    version: str
    image_present: bool
    image_digest: str


def _host_environment() -> dict[str, str]:
    environment = {key: os.environ[key] for key in _HOST_ENV_ALLOWLIST if key in os.environ}
    environment.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    return environment


class _BoundedReader(threading.Thread):
    def __init__(self, stream, limit: int, on_overflow: Callable[[], None]) -> None:
        super().__init__(daemon=True)
        self._stream = stream
        self._limit = limit
        self._on_overflow = on_overflow
        self.chunks: list[bytes] = []
        self.size = 0
        self.truncated = False

    def run(self) -> None:
        try:
            while True:
                chunk = self._stream.read(65536)
                if not chunk:
                    break
                if self.truncated:
                    continue
                room = self._limit - self.size
                if len(chunk) > room:
                    self.chunks.append(chunk[:room])
                    self.size += room
                    self.truncated = True
                    self._on_overflow()
                    continue
                self.chunks.append(chunk)
                self.size += len(chunk)
        except (OSError, ValueError):
            return
        finally:
            with contextlib.suppress(OSError):
                self._stream.close()

    def value(self) -> bytes:
        return b"".join(self.chunks)


def subprocess_runner(
    argv: Sequence[str],
    *,
    input: bytes | None = None,
    timeout: float | None = None,
    max_output_bytes: int = 4 * 1024 * 1024,
    kill_on_overflow: bool = True,
) -> RunOutcome:
    """Run an argument vector without a shell, bounding output and wall time."""

    try:
        process = subprocess.Popen(
            list(argv),
            stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_host_environment(),
            close_fds=True,
            shell=False,
            start_new_session=True,
        )
    except OSError as error:
        raise ExecutionInfrastructureError(
            "podman_unavailable", "podman executable could not be started"
        ) from error
    killed = threading.Event()

    def overflow() -> None:
        if kill_on_overflow and not killed.is_set():
            killed.set()
            with contextlib.suppress(OSError):
                process.kill()

    stdout_reader = _BoundedReader(process.stdout, max_output_bytes, overflow)
    stderr_reader = _BoundedReader(process.stderr, max_output_bytes, overflow)
    stdout_reader.start()
    stderr_reader.start()

    def feed() -> None:
        try:
            if input is not None and process.stdin is not None:
                process.stdin.write(input)
        except (BrokenPipeError, OSError):
            pass
        finally:
            if process.stdin is not None:
                with contextlib.suppress(OSError):
                    process.stdin.close()

    writer = threading.Thread(target=feed, daemon=True)
    writer.start()
    timed_out = False
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        with contextlib.suppress(OSError):
            process.kill()
        process.wait()
    writer.join(timeout=5)
    stdout_reader.join(timeout=5)
    stderr_reader.join(timeout=5)
    return RunOutcome(
        returncode=None if timed_out else process.returncode,
        stdout=stdout_reader.value(),
        stderr=stderr_reader.value(),
        timed_out=timed_out,
        stdout_truncated=stdout_reader.truncated,
        stderr_truncated=stderr_reader.truncated,
        killed_on_overflow=killed.is_set(),
    )


@dataclass(slots=True)
class _Container:
    name: str
    attempt_id: str
    workspace_id: str
    limits: ResourceLimits
    marker: Path
    artifact_count: int = 0
    cancelled: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)


def _cpus_for(limits: ResourceLimits) -> str:
    # CPU-seconds divided by wall-seconds is the parallelism the limits permit; clamp to a
    # small integer so a generous CPU budget cannot claim the whole host.
    parallelism = max(1, min(8, limits.cpu_seconds // limits.wall_time_seconds))
    return str(parallelism)


def revision_lockfile_digest(archive: bytes, *, strip: bool) -> str | None:
    """of the first root lockfile in a revision archive, read without extracting.

    ``strip`` drops a provider tarball's single top-level directory, as extraction does.
    """

    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:*") as bundle:
            found: dict[str, tarfile.TarInfo] = {}
            for member in bundle:
                if not member.isreg() or member.size > _MAX_LOCKFILE_BYTES:
                    continue
                name = member.name.removeprefix("./")
                if strip:
                    name = name.split("/", 1)[1] if "/" in name else ""
                if name in DEPENDENCY_LOCKFILES and name not in found:
                    found[name] = member
            for name in DEPENDENCY_LOCKFILES:
                member = found.get(name)
                extracted = None if member is None else bundle.extractfile(member)
                if extracted is not None:
                    return hashlib.sha256(extracted.read()).hexdigest()
    except (tarfile.TarError, OSError):
        return None
    return None


class PodmanExecutionEnvironment:
    """Disposable rootless Podman containers, one per attempt, destroyed after use."""

    def __init__(
        self,
        *,
        podman_executable: str,
        image_digest: str,
        workspace_root: Path | str,
        runner: Runner | None = None,
        label_prefix: str = "speccircuit-verification",
        image_reference: str = "localhost/speccircuit-verification",
        dependency_root: Path | str | None = None,
    ) -> None:
        """``dependency_root`` is an operator-approved directory of installed-dependency
        archives named ``<sha256 of the revision's lockfile>.tar[.gz]``.

        The sandbox has no network, so a JavaScript test runner can only start when the
        repository's dependencies are already installed. After the revision is extracted,
        the archive whose name matches the revision's own lockfile digest is streamed into
        the workspace through the same validating extractor. No match means no
        dependencies: report-based checks then produce no report and stay inconclusive.
        """
        if not isinstance(podman_executable, str) or not podman_executable.strip():
            raise ExecutionInfrastructureError("podman_unavailable", "podman executable unset")
        if "\x00" in podman_executable or any(c.isspace() for c in podman_executable):
            raise ExecutionInfrastructureError("podman_unavailable", "podman executable invalid")
        if not isinstance(image_digest, str) or _IMAGE_DIGEST.fullmatch(image_digest) is None:
            raise ExecutionInfrastructureError(
                "image_digest_invalid", "image must be referenced by a sha256 digest"
            )
        if is_unpinned_digest(image_digest):
            raise ExecutionInfrastructureError(
                "image_unpinned", "the placeholder image digest cannot execute checks"
            )
        if _IMAGE_REFERENCE.fullmatch(image_reference) is None:
            raise ExecutionInfrastructureError(
                "image_digest_invalid", "image reference must be a bare repository name"
            )
        if _NAME_SAFE.search(label_prefix) or not label_prefix:
            raise ValueError("label prefix must be a safe container label")
        root = Path(workspace_root)
        if not root.is_absolute():
            raise ExecutionInfrastructureError(
                "workspace_root_invalid", "workspace root must be absolute"
            )
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        resolved = root.resolve(strict=True)
        if not resolved.is_dir():
            raise ExecutionInfrastructureError(
                "workspace_root_invalid", "workspace root must be a directory"
            )
        mode = stat.S_IMODE(resolved.stat().st_mode)
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            os.chmod(resolved, 0o700)
        self._dependency_root: Path | None = None
        if dependency_root is not None:
            dependencies = Path(dependency_root)
            if not dependencies.is_absolute() or not dependencies.is_dir():
                raise ExecutionInfrastructureError(
                    "dependency_root_invalid", "dependency root must be an absolute directory"
                )
            self._dependency_root = dependencies.resolve(strict=True)
        self._podman = podman_executable
        self._image_digest = image_digest
        self._image_reference = image_reference
        self._root = resolved
        self._runner: Runner = runner or subprocess_runner
        self._prefix = label_prefix
        self._lock = threading.Lock()
        self._containers: dict[str, _Container] = {}
        self._cancelled: set[str] = set()

    # ----------------------------------------------------------------- helpers

    @property
    def image(self) -> str:
        return f"{self._image_reference}@{self._image_digest}"

    def _invoke(
        self,
        arguments: Sequence[str],
        *,
        failure_code: str,
        input: bytes | None = None,
        timeout: float = PODMAN_CONTROL_TIMEOUT_SECONDS,
        max_output_bytes: int = 1024 * 1024,
        kill_on_overflow: bool = True,
    ) -> RunOutcome:
        try:
            return self._runner(
                (self._podman, *arguments),
                input=input,
                timeout=timeout,
                max_output_bytes=max_output_bytes,
                kill_on_overflow=kill_on_overflow,
            )
        except ExecutionInfrastructureError:
            raise
        except Exception as error:
            raise ExecutionInfrastructureError(failure_code) from error

    def _container(self, workspace: WorkspaceHandle) -> _Container:
        with self._lock:
            container = self._containers.get(workspace.workspace_id)
        if container is None or container.attempt_id != workspace.attempt_id:
            if self._is_cancelled(workspace.attempt_id):
                raise ExecutionCancelled(workspace.attempt_id)
            raise ExecutionInfrastructureError("workspace_unknown")
        return container

    def _name(self, attempt_id: str, workspace_id: str) -> str:
        raw = f"{self._prefix}-{attempt_id}-{workspace_id}"
        return _NAME_SAFE.sub("-", raw)[:200]

    def _is_cancelled(self, attempt_id: str) -> bool:
        with self._lock:
            return attempt_id in self._cancelled

    # --------------------------------------------------------------- lifecycle

    def create_argv(
        self, attempt: ExecutionAttempt, spec: RunSpec, *, name: str, workspace_id: str
    ) -> tuple[str, ...]:
        """Return the exact ``podman create`` vector; tests pin every security flag here."""

        limits = spec.limits
        tmp_bytes = min(limits.writable_bytes, TMP_BYTES_CAP)
        return (
            "create",
            "--pull=never",
            f"--name={name}",
            f"--label={self._prefix}=1",
            f"--label={self._prefix}.attempt={attempt.attempt_id}",
            f"--label={self._prefix}.workspace={workspace_id}",
            "--network=none",
            "--no-hosts",
            f"--hostname={CONTAINER_HOSTNAME}",
            "--ipc=none",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--read-only",
            # No --env-host flag: the host environment is never passed by default, and the
            # flag does not exist on remote clients (macOS/Windows `podman machine`), where
            # `podman create` rejects it with "unknown flag". No --env is ever passed either.
            "--log-driver=none",
            f"--user={CONTAINER_USER}",
            f"--pids-limit={limits.max_pids}",
            f"--memory={limits.memory_bytes}",
            f"--memory-swap={limits.memory_bytes}",
            f"--cpus={_cpus_for(limits)}",
            # Podman's --tmpfs accepts only ro/rw, size, mode, nosuid, nodev, noexec and
            # tmpcopyup; uid=/gid= are Docker-only and rejected ("invalid mount option"),
            # and tmpcopyup does not inherit the image directory's owner. The mount is
            # therefore root-owned with the sticky world-writable mode /tmp already uses.
            # Every exec runs as CONTAINER_USER with all capabilities dropped, so no other
            # principal exists inside the container to read it. --mount type=tmpfs with
            # U=true would chown it, but --mount is deliberately denied by the tests.
            f"--tmpfs={CONTAINER_WORKSPACE}:rw,nosuid,nodev,size={limits.writable_bytes},mode=1777",
            f"--tmpfs=/tmp:rw,nosuid,nodev,size={tmp_bytes},mode=1777",
            f"--workdir={CONTAINER_WORKSPACE}",
            "--stop-timeout=2",
            self.image,
            "sleep",
            "infinity",
        )

    def create(self, attempt: ExecutionAttempt, spec: RunSpec) -> WorkspaceHandle:
        attempt = ExecutionAttempt.model_validate(attempt)
        spec = RunSpec.model_validate(spec)
        if spec.environment.image_digest != self._image_digest:
            raise ExecutionInfrastructureError(
                "image_digest_mismatch", "run spec image does not match the pinned image"
            )
        if spec.environment.network_mode != "none":
            raise ExecutionInfrastructureError("network_mode_denied")
        if self._is_cancelled(attempt.attempt_id):
            raise ExecutionCancelled(attempt.attempt_id)
        workspace_id = f"ws{uuid4().hex[:20]}"
        name = self._name(attempt.attempt_id, workspace_id)
        marker = self._root / f"{name}.container"
        created = self._invoke(
            self.create_argv(attempt, spec, name=name, workspace_id=workspace_id),
            failure_code="container_create_failed",
        )
        if created.timed_out or created.returncode != 0:
            self._invoke(("rm", "-f", "-v", name), failure_code="container_create_failed")
            raise ExecutionInfrastructureError("container_create_failed")
        try:
            marker.touch(mode=0o600, exist_ok=False)
        except OSError as error:
            self._invoke(("rm", "-f", "-v", name), failure_code="container_create_failed")
            raise ExecutionInfrastructureError("workspace_marker_failed") from error
        container = _Container(
            name=name,
            attempt_id=attempt.attempt_id,
            workspace_id=workspace_id,
            limits=spec.limits,
            marker=marker,
        )
        with self._lock:
            self._containers[workspace_id] = container
        started = self._invoke(("start", name), failure_code="container_start_failed")
        if started.timed_out or started.returncode != 0:
            self._remove(container)
            raise ExecutionInfrastructureError("container_start_failed")
        if self._is_cancelled(attempt.attempt_id):
            self._remove(container)
            raise ExecutionCancelled(attempt.attempt_id)
        return WorkspaceHandle(attempt_id=attempt.attempt_id, workspace_id=workspace_id)

    def materialize(
        self,
        workspace: WorkspaceHandle,
        revision: SourceRevision,
        artifacts: ArtifactStore,
    ) -> None:
        container = self._container(workspace)
        if self._is_cancelled(container.attempt_id):
            raise ExecutionCancelled(container.attempt_id)
        revision = SourceRevision.model_validate(revision)
        if revision.revision_artifact is None:
            raise ExecutionInfrastructureError("revision_artifact_missing")
        try:
            archive = artifacts.read(revision.revision_artifact)
        except ArtifactIntegrityError as error:
            raise ExecutionInfrastructureError("revision_artifact_unreadable") from error
        if len(archive) != revision.revision_artifact.size_bytes:
            raise ExecutionInfrastructureError("revision_artifact_unreadable")
        limits = container.limits
        outcome = self._invoke(
            (
                "exec",
                "-i",
                f"--user={CONTAINER_USER}",
                f"--workdir={CONTAINER_WORKSPACE}",
                "--",
                container.name,
                "python3",
                "-c",
                EXTRACT_SOURCE,
                CONTAINER_WORKSPACE,
                str(MAX_ARCHIVE_ENTRIES),
                str(limits.writable_bytes),
                str(limits.writable_bytes),
                *self._strip_arguments(revision),
            ),
            failure_code="revision_materialize_failed",
            input=archive,
            timeout=float(limits.wall_time_seconds),
            max_output_bytes=64 * 1024,
        )
        if outcome.timed_out:
            raise ExecutionInfrastructureError("revision_materialize_timeout")
        if outcome.returncode == EXIT_REJECTED:
            raise ExecutionInfrastructureError("revision_archive_rejected")
        if outcome.returncode != 0:
            raise ExecutionInfrastructureError("revision_materialize_failed")
        self._materialize_dependencies(container, revision, archive)

    def dependency_archive(
        self, revision: SourceRevision, archive: bytes
    ) -> Path | None:
        """The operator's dependency archive for this revision's lockfile, if one exists."""

        if self._dependency_root is None:
            return None
        digest = revision_lockfile_digest(
            archive, strip=bool(self._strip_arguments(revision))
        )
        if digest is None:
            return None
        for suffix in _DEPENDENCY_SUFFIXES:
            candidate = self._dependency_root / f"{digest}{suffix}"
            if candidate.is_file() and not candidate.is_symlink():
                return candidate
        return None

    def _materialize_dependencies(
        self, container: _Container, revision: SourceRevision, archive: bytes
    ) -> None:
        path = self.dependency_archive(revision, archive)
        if path is None:
            return
        try:
            payload = path.read_bytes()
        except OSError as error:
            raise ExecutionInfrastructureError("dependency_archive_unreadable") from error
        limits = container.limits
        outcome = self._invoke(
            (
                "exec",
                "-i",
                f"--user={CONTAINER_USER}",
                f"--workdir={CONTAINER_WORKSPACE}",
                "--",
                container.name,
                "python3",
                "-c",
                EXTRACT_SOURCE,
                CONTAINER_WORKSPACE,
                str(MAX_DEPENDENCY_ENTRIES),
                str(limits.writable_bytes),
                str(limits.writable_bytes),
            ),
            failure_code="dependency_materialize_failed",
            input=payload,
            timeout=float(limits.wall_time_seconds),
            max_output_bytes=64 * 1024,
        )
        if outcome.timed_out:
            raise ExecutionInfrastructureError("dependency_materialize_timeout")
        if outcome.returncode == EXIT_REJECTED:
            raise ExecutionInfrastructureError("dependency_archive_rejected")
        if outcome.returncode != 0:
            raise ExecutionInfrastructureError("dependency_materialize_failed")

    @staticmethod
    def _strip_arguments(revision: SourceRevision) -> tuple[str, ...]:
        """Ask the extractor to strip a provider tarball's single top-level directory."""

        artifact = revision.revision_artifact
        if artifact is not None and artifact.media_type == PREFIXED_ARCHIVE_MEDIA_TYPE:
            return ("1",)
        return ()

    def exec_argv(self, container_name: str, command: ApprovedCommand) -> tuple[str, ...]:
        workdir = CONTAINER_WORKSPACE
        if command.working_directory is not None:
            workdir = f"{CONTAINER_WORKSPACE}/{command.working_directory}"
        return (
            "exec",
            f"--user={CONTAINER_USER}",
            f"--workdir={workdir}",
            "--",
            container_name,
            *command.argv,
        )

    def report_prepare_argv(
        self, container_name: str, command: ApprovedCommand
    ) -> tuple[str, ...] | None:
        """Return the exec vector that clears and prepares the expected report paths.

        ``None`` when the command expects no report.
        """

        if not command.expected_reports:
            return None
        base = PurePosixPath(CONTAINER_WORKSPACE)
        if command.working_directory is not None:
            base = base / command.working_directory
        return (
            "exec",
            f"--user={CONTAINER_USER}",
            "--",
            container_name,
            "python3",
            "-c",
            REPORT_PREPARE_SOURCE,
            str(base),
            *(expected.path for expected in command.expected_reports),
        )

    def run(
        self,
        workspace: WorkspaceHandle,
        command: ApprovedCommand,
        *,
        command_index: int,
        limits: ResourceLimits,
        artifacts: ArtifactSink,
    ) -> CommandResult:
        container = self._container(workspace)
        if self._is_cancelled(container.attempt_id) or container.cancelled:
            raise ExecutionCancelled(container.attempt_id)
        command = ApprovedCommand.model_validate(command)
        limits = ResourceLimits.model_validate(limits)
        timeout = float(limits.wall_time_seconds)
        if command.timeout_seconds is not None:
            timeout = float(min(command.timeout_seconds, limits.wall_time_seconds))
        reports_trusted = True
        prepare = self.report_prepare_argv(container.name, command)
        if prepare is not None:
            prepared = self._invoke(
                prepare, failure_code="report_prepare_failed", max_output_bytes=1024
            )
            # A report path that could not be cleared may still hold a file this command
            # did not write, so nothing found there afterwards is read as its evidence.
            reports_trusted = prepared.returncode == 0 and not prepared.timed_out
        started = monotonic()
        outcome = self._invoke(
            self.exec_argv(container.name, command),
            failure_code="command_exec_failed",
            timeout=timeout,
            max_output_bytes=limits.output_bytes,
        )
        duration_ms = max(0, int((monotonic() - started) * 1000))
        if self._is_cancelled(container.attempt_id) or container.cancelled:
            raise ExecutionCancelled(container.attempt_id)
        stdout_ref = artifacts.store(
            outcome.stdout, media_type="text/plain", classification="command_stdout"
        )
        stderr_ref = artifacts.store(
            outcome.stderr, media_type="text/plain", classification="command_stderr"
        )
        base = {
            "command_index": command_index,
            "template_id": command.template_id,
            "template_version": command.template_version,
            "duration_ms": duration_ms,
            "stdout": stdout_ref,
            "stderr": stderr_ref,
            "stdout_truncated": outcome.stdout_truncated,
            "stderr_truncated": outcome.stderr_truncated,
        }
        if outcome.timed_out:
            self._kill(container)
            return CommandResult(**base, status="timed_out", limit_exceeded="wall_time")
        if outcome.killed_on_overflow:
            self._kill(container)
            return CommandResult(**base, status="limit_exceeded", limit_exceeded="output")
        returncode = outcome.returncode if outcome.returncode is not None else 1
        if reports_trusted:
            reports = self._collect_reports(container, command, limits, artifacts)
        else:
            reports = tuple(
                ReportArtifact(kind=expected.kind, path=expected.path, state="unreadable")
                for expected in command.expected_reports
            )
        if returncode == _OOM_EXIT and self._oom_killed(container):
            return CommandResult(
                **base, status="limit_exceeded", limit_exceeded="memory", reports=reports
            )
        if _SIGNAL_EXIT_LOW <= returncode <= _SIGNAL_EXIT_HIGH:
            return CommandResult(
                **base, status="signaled", signal=returncode - 128, reports=reports
            )
        return CommandResult(**base, status="exited", exit_code=returncode, reports=reports)

    def _oom_killed(self, container: _Container) -> bool:
        outcome = self._invoke(
            ("inspect", "--format", "{{.State.OOMKilled}}", container.name),
            failure_code="container_inspect_failed",
        )
        return outcome.returncode == 0 and outcome.stdout.strip().lower() == b"true"

    def _collect_reports(
        self,
        container: _Container,
        command: ApprovedCommand,
        limits: ResourceLimits,
        artifacts: ArtifactSink,
    ) -> tuple[ReportArtifact, ...]:
        reports: list[ReportArtifact] = []
        base = PurePosixPath(CONTAINER_WORKSPACE)
        if command.working_directory is not None:
            base = base / command.working_directory
        for expected in command.expected_reports:
            state = "missing"
            artifact: ArtifactRef | None = None
            with container.lock:
                over_count = container.artifact_count >= limits.max_artifact_count
            if over_count:
                reports.append(
                    ReportArtifact(kind=expected.kind, path=expected.path, state="oversized")
                )
                continue
            outcome = self._invoke(
                (
                    "exec",
                    f"--user={CONTAINER_USER}",
                    "--",
                    container.name,
                    "python3",
                    "-c",
                    REPORT_READER_SOURCE,
                    str(base / expected.path),
                    str(limits.max_artifact_bytes),
                ),
                failure_code="report_read_failed",
                max_output_bytes=limits.max_artifact_bytes + 1,
                kill_on_overflow=False,
            )
            if outcome.timed_out:
                state = "unreadable"
            elif outcome.returncode == 3:
                state = "missing"
            elif outcome.returncode == 5 or outcome.stdout_truncated:
                state = "oversized"
            elif outcome.returncode != 0:
                state = "unreadable"
            else:
                media_type = (
                    "application/xml" if expected.kind == "junit_xml" else "application/json"
                )
                artifact = artifacts.store(
                    outcome.stdout, media_type=media_type, classification="report"
                )
                with container.lock:
                    container.artifact_count += 1
                state = "present"
            reports.append(
                ReportArtifact(
                    kind=expected.kind, path=expected.path, state=state, artifact=artifact
                )
            )
        return tuple(reports)

    def _kill(self, container: _Container) -> None:
        self._invoke(
            ("kill", "--signal=KILL", container.name), failure_code="container_kill_failed"
        )

    def _remove(self, container: _Container) -> bool:
        removed = self._invoke(
            ("rm", "-f", "-v", container.name), failure_code="workspace_destroy_failed"
        )
        exists = self._invoke(
            ("container", "exists", container.name), failure_code="workspace_destroy_failed"
        )
        gone = not exists.timed_out and exists.returncode == 1
        if gone:
            with contextlib.suppress(OSError):
                container.marker.unlink(missing_ok=True)
            with self._lock:
                self._containers.pop(container.workspace_id, None)
        return gone and not removed.timed_out

    def cancel(self, attempt_id: str) -> bool:
        if not isinstance(attempt_id, str) or not attempt_id:
            raise ValueError("attempt_id must be a non-empty string")
        with self._lock:
            self._cancelled.add(attempt_id)
            targets = [c for c in self._containers.values() if c.attempt_id == attempt_id]
        for container in targets:
            container.cancelled = True
            with contextlib.suppress(ExecutionInfrastructureError):
                self._kill(container)
            with contextlib.suppress(ExecutionInfrastructureError):
                self._remove(container)
        return True

    def destroy(self, workspace: WorkspaceHandle) -> bool:
        with self._lock:
            container = self._containers.get(workspace.workspace_id)
        if container is None:
            # Already removed by cancellation; verify by name so a stale container cannot linger.
            name = self._name(workspace.attempt_id, workspace.workspace_id)
            exists = self._invoke(
                ("container", "exists", name), failure_code="workspace_destroy_failed"
            )
            if exists.returncode == 0:
                self._invoke(("rm", "-f", "-v", name), failure_code="workspace_destroy_failed")
                exists = self._invoke(
                    ("container", "exists", name), failure_code="workspace_destroy_failed"
                )
                if exists.returncode != 1:
                    raise ExecutionInfrastructureError("workspace_destroy_failed")
            return True
        if not self._remove(container):
            raise ExecutionInfrastructureError("workspace_destroy_failed")
        return True

    # -------------------------------------------------------------- operations

    def reconcile_orphans(self) -> tuple[str, ...]:
        """Remove every labelled container left behind by an earlier process."""

        listed = self._invoke(
            ("ps", "-a", "--filter", f"label={self._prefix}=1", "--format", "{{.Names}}"),
            failure_code="podman_unavailable",
        )
        if listed.timed_out or listed.returncode != 0:
            raise ExecutionInfrastructureError("podman_unavailable")
        names = tuple(
            line.strip()
            for line in listed.stdout.decode("utf-8", errors="replace").splitlines()
            if line.strip() and _NAME_SAFE.search(line.strip()) is None
        )
        for name in names:
            self._invoke(("rm", "-f", "-v", name), failure_code="workspace_destroy_failed")
            exists = self._invoke(
                ("container", "exists", name), failure_code="workspace_destroy_failed"
            )
            if exists.returncode != 1:
                raise ExecutionInfrastructureError("workspace_destroy_failed")
        for marker in sorted(self._root.glob(f"{self._prefix}-*.container")):
            if not marker.is_symlink() and marker.is_file():
                marker.unlink(missing_ok=True)
        with self._lock:
            self._containers.clear()
        return names

    def preflight(self) -> PodmanPreflight:
        """Prove rootless Podman and the pinned image are present, or raise a coded error."""

        version = self._invoke(
            ("version", "--format", "{{.Client.Version}}"), failure_code="podman_unavailable"
        )
        if version.timed_out or version.returncode != 0:
            raise ExecutionInfrastructureError("podman_unavailable")
        rootless = self._invoke(
            ("info", "--format", "{{.Host.Security.Rootless}}"), failure_code="podman_unavailable"
        )
        if rootless.timed_out or rootless.returncode != 0:
            raise ExecutionInfrastructureError("podman_unavailable")
        if rootless.stdout.strip().lower() != b"true":
            raise ExecutionInfrastructureError("podman_not_rootless")
        image = self._invoke(("image", "exists", self.image), failure_code="podman_unavailable")
        if image.timed_out or image.returncode != 0:
            raise ExecutionInfrastructureError("image_missing")
        return PodmanPreflight(
            rootless=True,
            version=version.stdout.decode("utf-8", errors="replace").strip()[:64],
            image_present=True,
            image_digest=self._image_digest,
        )


__all__ = [
    "CONTAINER_HOSTNAME",
    "CONTAINER_USER",
    "CONTAINER_WORKSPACE",
    "DEPENDENCY_LOCKFILES",
    "MAX_ARCHIVE_ENTRIES",
    "MAX_DEPENDENCY_ENTRIES",
    "PODMAN_CONTROL_TIMEOUT_SECONDS",
    "REPORT_PREPARE_SOURCE",
    "REPORT_READER_SOURCE",
    "UNPINNED_IMAGE_DIGEST",
    "PodmanExecutionEnvironment",
    "PodmanPreflight",
    "RunOutcome",
    "Runner",
    "revision_lockfile_digest",
    "subprocess_runner",
]
