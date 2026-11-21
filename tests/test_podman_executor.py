"""VK6: environment run executor, Podman argument vectors, and the in-sandbox extractor."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from speccircuit_adapters.execution import (
    CONTAINER_USER,
    CONTAINER_WORKSPACE,
    DEADLINE_FAILURE_CODE,
    DESTROY_FAILURE_CODE,
    EXTRACT_ARCHIVE_SOURCE,
    UNEXPECTED_FAILURE_CODE,
    UNPINNED_IMAGE_DIGEST,
    EnvironmentRunExecutor,
    PodmanExecutionEnvironment,
    RunOutcome,
    VerificationImageLock,
    load_image_lock,
)
from speccircuit_adapters.execution.podman import REPORT_PREPARE_SOURCE, REPORT_READER_SOURCE
from speccircuit_adapters.vcs.archive_policy import PREFIXED_ARCHIVE_MEDIA_TYPE
from speccircuit_core.execution import (
    ApprovedCommand,
    ArtifactRef,
    CommandResult,
    EnvironmentSpec,
    ExecutionAttempt,
    ExecutionCancelled,
    ExecutionInfrastructureError,
    ExpectedReport,
    ResourceLimits,
    RunSpec,
    SourceRevision,
    WorkspaceHandle,
)
from speccircuit_verification.policy import ProtectedRegistry
from support.execution_fakes import FakeExecutionEnvironment, InMemoryArtifactStore
from support.podman_host import real_environment

BASE = "a" * 40
HEAD = "b" * 40
DIGEST = "sha256:" + "c" * 64
NOW = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)
IMAGE_LOCK = Path(__file__).resolve().parents[1] / "containers" / "verification" / "image.lock.json"


# ------------------------------------------------------------------ builders


def limits(**overrides: int) -> ResourceLimits:
    values = {
        "wall_time_seconds": 120,
        "cpu_seconds": 240,
        "memory_bytes": 512 * 1024 * 1024,
        "max_pids": 64,
        "writable_bytes": 64 * 1024 * 1024,
        "output_bytes": 4096,
        "max_artifact_count": 2,
        "max_artifact_bytes": 8192,
    }
    values.update(overrides)
    return ResourceLimits(**values)


def environment_spec(digest: str = DIGEST) -> EnvironmentSpec:
    return EnvironmentSpec(
        adapter="podman-rootless",
        platform="linux-amd64",
        image_digest=digest,
        toolchain_version="test image",
    )


def archive(store: InMemoryArtifactStore, content: bytes = b"tar bytes") -> ArtifactRef:
    return store.store(content, media_type="application/x-tar", classification="revision_archive")


def command(index: int = 0, **overrides) -> ApprovedCommand:
    values = {
        "template_id": f"check.{index}",
        "template_version": 1,
        "argv": ("python3", "-c", f"print({index})"),
    }
    values.update(overrides)
    return ApprovedCommand(**values)


def run_spec(
    store: InMemoryArtifactStore,
    *,
    commands: tuple[ApprovedCommand, ...] | None = None,
    deadline: datetime | None = None,
    digest: str = DIGEST,
    archive_ref: ArtifactRef | None = None,
    resource_limits: ResourceLimits | None = None,
) -> RunSpec:
    return RunSpec(
        request_id="req-1",
        profile_id="pilot.python",
        profile_version=1,
        policy_digest="d" * 64,
        source=SourceRevision(
            repository="team/repo",
            base_sha=BASE,
            head_sha=HEAD,
            revision_artifact=archive_ref or archive(store),
        ),
        environment=environment_spec(digest),
        limits=resource_limits or limits(),
        deadline=deadline or NOW + timedelta(minutes=30),
        commands=commands or (command(0), command(1)),
    )


def attempt(spec: RunSpec, number: int = 1) -> ExecutionAttempt:
    return ExecutionAttempt(
        attempt_id=f"att-{number}",
        request_id=spec.request_id,
        run_spec_digest=spec.digest(),
        attempt_number=number,
        environment=spec.environment.identity(),
        created_at=NOW,
    )


def exited(store: InMemoryArtifactStore, exit_code: int = 0) -> Callable:
    def script(cmd: ApprovedCommand, index: int) -> CommandResult:
        stdout = store.store(b"ok", media_type="text/plain", classification="command_stdout")
        return CommandResult(
            command_index=index,
            template_id=cmd.template_id,
            template_version=cmd.template_version,
            status="exited",
            exit_code=exit_code,
            duration_ms=3,
            stdout=stdout,
        )

    return script


# ------------------------------------------------------- executor driver tests


def test_executor_runs_lifecycle_in_order_and_destroys_workspace() -> None:
    store = InMemoryArtifactStore()
    environment = FakeExecutionEnvironment(default=exited(store))
    executor = EnvironmentRunExecutor(environment, clock=lambda: NOW)
    spec = run_spec(store)
    result = executor.execute(spec, attempt(spec), store)

    assert result.status == "completed"
    assert result.workspace_destroyed is True
    assert result.failure_code is None
    assert result.cancellation_requested is False
    assert [c.status for c in result.commands] == ["exited", "exited"]
    assert [c.command_index for c in result.commands] == [0, 1]
    assert [call[0] for call in environment.calls] == [
        "create",
        "materialize",
        "run",
        "run",
        "destroy",
    ]
    assert not environment.live_workspaces
    assert result.run_spec_digest == spec.digest()


def test_cancel_before_start_returns_cancelled_without_creating_a_workspace() -> None:
    store = InMemoryArtifactStore()
    environment = FakeExecutionEnvironment(default=exited(store))
    executor = EnvironmentRunExecutor(environment, clock=lambda: NOW)
    spec = run_spec(store)
    current = attempt(spec)
    assert executor.cancel(current.attempt_id) is True
    result = executor.execute(spec, current, store)

    assert result.status == "cancelled"
    assert result.cancellation_requested is True
    assert result.workspace_destroyed is True
    assert all(c.status == "not_started" for c in result.commands)
    assert [call[0] for call in environment.calls] == ["cancel"]


def test_cancel_mid_run_stops_remaining_commands_and_destroys() -> None:
    store = InMemoryArtifactStore()
    environment = FakeExecutionEnvironment()
    executor = EnvironmentRunExecutor(environment, clock=lambda: NOW)
    spec = run_spec(store, commands=(command(0), command(1), command(2)))
    current = attempt(spec)

    def first_then_cancel(cmd: ApprovedCommand, index: int) -> CommandResult:
        executor.cancel(current.attempt_id)
        return exited(store)(cmd, index)

    environment.scripts["check.0"] = first_then_cancel
    result = executor.execute(spec, current, store)

    assert result.status == "cancelled"
    assert result.cancellation_requested is True
    assert [c.status for c in result.commands] == ["exited", "not_started", "not_started"]
    assert environment.calls[-1][0] == "destroy"
    assert not environment.live_workspaces


def test_infrastructure_error_on_create_is_explicit_and_never_a_verdict() -> None:
    store = InMemoryArtifactStore()
    environment = FakeExecutionEnvironment(fail_on_create="container_create_failed")
    executor = EnvironmentRunExecutor(environment, clock=lambda: NOW)
    spec = run_spec(store)
    result = executor.execute(spec, attempt(spec), store)

    assert result.status == "infrastructure_error"
    assert result.failure_code == "container_create_failed"
    assert result.workspace_destroyed is True
    assert all(c.status == "not_started" for c in result.commands)
    assert [call[0] for call in environment.calls] == ["create"]


def test_infrastructure_error_during_materialize_keeps_its_code_and_destroys() -> None:
    store = InMemoryArtifactStore()

    class Rejecting(FakeExecutionEnvironment):
        def materialize(self, workspace, revision, artifacts) -> None:
            self.calls.append(("materialize", workspace.workspace_id))
            raise ExecutionInfrastructureError("revision_archive_rejected")

    environment = Rejecting()
    executor = EnvironmentRunExecutor(environment, clock=lambda: NOW)
    spec = run_spec(store)
    result = executor.execute(spec, attempt(spec), store)

    assert result.status == "infrastructure_error"
    assert result.failure_code == "revision_archive_rejected"
    assert result.workspace_destroyed is True
    assert [call[0] for call in environment.calls] == ["create", "materialize", "destroy"]


def test_unexpected_exception_is_mapped_without_leaking_its_message() -> None:
    store = InMemoryArtifactStore()
    environment = FakeExecutionEnvironment()

    def explode(cmd: ApprovedCommand, index: int) -> CommandResult:
        raise RuntimeError("/host/secret/path leaked")

    environment.default = explode
    executor = EnvironmentRunExecutor(environment, clock=lambda: NOW)
    spec = run_spec(store)
    result = executor.execute(spec, attempt(spec), store)

    assert result.status == "infrastructure_error"
    assert result.failure_code == UNEXPECTED_FAILURE_CODE
    assert "/host/secret" not in result.model_dump_json()
    assert environment.calls[-1][0] == "destroy"


@pytest.mark.parametrize("mode", ["returns_false", "raises"])
def test_destroy_failure_is_recorded_and_fails_explicitly(mode: str) -> None:
    store = InMemoryArtifactStore()

    class Sticky(FakeExecutionEnvironment):
        def destroy(self, workspace: WorkspaceHandle) -> bool:
            self.calls.append(("destroy", workspace.workspace_id))
            if mode == "raises":
                raise ExecutionInfrastructureError("workspace_destroy_failed")
            return False

    environment = Sticky(default=exited(store))
    executor = EnvironmentRunExecutor(environment, clock=lambda: NOW)
    spec = run_spec(store)
    result = executor.execute(spec, attempt(spec), store)

    assert result.workspace_destroyed is False
    assert result.failure_code == DESTROY_FAILURE_CODE
    assert result.status == "infrastructure_error"
    assert [c.status for c in result.commands] == ["exited", "exited"]


def test_deadline_stops_remaining_commands_without_faking_results() -> None:
    store = InMemoryArtifactStore()
    environment = FakeExecutionEnvironment(default=exited(store))
    ticks = iter([NOW, NOW, NOW + timedelta(hours=1), NOW + timedelta(hours=1)])
    executor = EnvironmentRunExecutor(environment, clock=lambda: next(ticks))
    spec = run_spec(store, deadline=NOW + timedelta(minutes=5))
    result = executor.execute(spec, attempt(spec), store)

    assert result.status == "completed"
    assert result.failure_code == DEADLINE_FAILURE_CODE
    assert [c.status for c in result.commands] == ["exited", "not_started"]
    assert result.workspace_destroyed is True


def test_each_attempt_gets_a_fresh_workspace_and_prior_artifacts_are_unreachable() -> None:
    store = InMemoryArtifactStore()
    environment = FakeExecutionEnvironment(default=exited(store))
    executor = EnvironmentRunExecutor(environment, clock=lambda: NOW)
    spec = run_spec(store)
    executor.execute(spec, attempt(spec, 1), store)
    executor.execute(spec, attempt(spec, 2), store)

    created = [call[1] for call in environment.calls if call[0] == "create"]
    destroyed = environment.destroyed_workspaces
    assert created == ["att-1", "att-2"]
    assert len(destroyed) == 2 and destroyed[0] != destroyed[1]
    assert not environment.live_workspaces


def test_executor_rejects_attempt_that_does_not_match_the_spec() -> None:
    store = InMemoryArtifactStore()
    executor = EnvironmentRunExecutor(FakeExecutionEnvironment(), clock=lambda: NOW)
    spec = run_spec(store)
    other = run_spec(store, commands=(command(5),))
    with pytest.raises(ValueError, match="does not belong"):
        executor.execute(spec, attempt(other), store)
    with pytest.raises(ValueError):
        executor.cancel("")


# ---------------------------------------------------------- Podman argv tests


class ScriptedPodman:
    """Records every ``podman`` argv and simulates container existence."""

    def __init__(self) -> None:
        self.calls: list[tuple[tuple[str, ...], bytes | None, float | None, int]] = []
        self.live: set[str] = set()
        self.exec_handler: Callable[[tuple[str, ...], bytes | None], RunOutcome] | None = None
        self.create_returncode = 0
        self.start_returncode = 0
        self.rm_removes = True
        self.oom = False
        self.rootless = b"true"
        self.version_returncode = 0
        self.image_exists_returncode = 0
        self.ps_names: list[str] = []

    def __call__(
        self,
        argv,
        *,
        input=None,
        timeout=None,
        max_output_bytes=0,
        kill_on_overflow=True,
    ) -> RunOutcome:
        argv = tuple(argv)
        self.calls.append((argv, input, timeout, max_output_bytes))
        sub = argv[1]
        if sub == "create":
            name = next(a for a in argv if a.startswith("--name=")).removeprefix("--name=")
            if self.create_returncode == 0:
                self.live.add(name)
            return RunOutcome(self.create_returncode, b"", b"")
        if sub == "start":
            return RunOutcome(self.start_returncode, b"", b"")
        if sub == "rm":
            if self.rm_removes:
                self.live.discard(argv[-1])
            return RunOutcome(0, b"", b"")
        if sub == "container" and argv[2] == "exists":
            return RunOutcome(0 if argv[3] in self.live else 1, b"", b"")
        if sub == "kill":
            return RunOutcome(0, b"", b"")
        if sub == "inspect":
            return RunOutcome(0, b"true\n" if self.oom else b"false\n", b"")
        if sub == "exec":
            if self.exec_handler is not None:
                return self.exec_handler(argv, input)
            return RunOutcome(0, b"", b"")
        if sub == "ps":
            return RunOutcome(0, "\n".join(self.ps_names).encode() + b"\n", b"")
        if sub == "version":
            return RunOutcome(self.version_returncode, b"5.2.0\n", b"")
        if sub == "info":
            return RunOutcome(0, self.rootless + b"\n", b"")
        if sub == "image" and argv[2] == "exists":
            return RunOutcome(self.image_exists_returncode, b"", b"")
        raise AssertionError(f"unexpected podman call: {argv}")

    def argv_for(self, subcommand: str) -> list[tuple[str, ...]]:
        return [call[0] for call in self.calls if call[0][1] == subcommand]


def podman_environment(tmp_path: Path, runner: ScriptedPodman | None = None):
    runner = runner or ScriptedPodman()
    environment = PodmanExecutionEnvironment(
        podman_executable="/usr/bin/podman",
        image_digest=DIGEST,
        workspace_root=tmp_path / "workspaces",
        runner=runner,
    )
    return environment, runner


def test_create_argv_pins_every_hardening_flag_and_mounts_nothing_from_the_host(
    tmp_path: Path,
) -> None:
    environment, runner = podman_environment(tmp_path)
    store = InMemoryArtifactStore()
    spec = run_spec(store)
    handle = environment.create(attempt(spec), spec)
    (create,) = runner.argv_for("create")

    assert create[0] == "/usr/bin/podman"
    assert "--pull=never" in create
    assert f"localhost/speccircuit-verification@{DIGEST}" in create
    assert create[-2:] == ("sleep", "infinity")
    for flag in (
        "--network=none",
        "--no-hosts",
        "--hostname=verification",
        "--ipc=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--read-only",
        "--log-driver=none",
        f"--user={CONTAINER_USER}",
        "--pids-limit=64",
        f"--memory={512 * 1024 * 1024}",
        f"--memory-swap={512 * 1024 * 1024}",
        "--cpus=2",
        f"--workdir={CONTAINER_WORKSPACE}",
    ):
        assert flag in create, flag
    tmpfs = [a for a in create if a.startswith("--tmpfs=")]
    assert any(
        a.startswith(f"--tmpfs={CONTAINER_WORKSPACE}:rw,")
        and f"size={64 * 1024 * 1024}" in a
        and "nosuid" in a
        and "nodev" in a
        and "mode=1777" in a
        for a in tmpfs
    )
    # uid=/gid= are Docker-only tmpfs options; Podman rejects them at container creation.
    assert not any("uid=" in a or "gid=" in a for a in tmpfs)
    # --env-host is unavailable on remote clients (podman machine) and defaults to false;
    # the vector must neither enable it nor pass it at all.
    assert not any(a.startswith("--env-host") for a in create)
    assert any(a.startswith("--tmpfs=/tmp:rw,") for a in tmpfs)
    forbidden_prefixes = ("-e", "--env=", "-v", "--volume", "--mount", "--device", "--privileged")
    assert not [a for a in create if a in {"-e", "-v"} or a.startswith(forbidden_prefixes[1:])]
    assert not any(a.startswith("--env=") for a in create)
    assert not any(":latest" in a for a in create)
    assert any(a.startswith("--label=speccircuit-verification.attempt=att-1") for a in create)
    assert runner.argv_for("start")[0][2] == handle_name(create)
    assert handle.attempt_id == "att-1"
    assert (tmp_path / "workspaces").stat().st_mode & 0o077 == 0
    marker = tmp_path / "workspaces" / f"{handle_name(create)}.container"
    assert marker.is_file()
    assert environment.destroy(handle) is True
    assert not marker.exists()


def handle_name(create_argv: tuple[str, ...]) -> str:
    return next(a for a in create_argv if a.startswith("--name=")).removeprefix("--name=")


def test_environment_refuses_unpinned_or_tagged_images_and_relative_roots(tmp_path: Path) -> None:
    with pytest.raises(ExecutionInfrastructureError) as unpinned:
        PodmanExecutionEnvironment(
            podman_executable="podman",
            image_digest=UNPINNED_IMAGE_DIGEST,
            workspace_root=tmp_path,
            runner=ScriptedPodman(),
        )
    assert unpinned.value.failure_code == "image_unpinned"
    for bad in ("python:3.12", "sha256:abc", "latest", ""):
        with pytest.raises(ExecutionInfrastructureError) as invalid:
            PodmanExecutionEnvironment(
                podman_executable="podman",
                image_digest=bad,
                workspace_root=tmp_path,
                runner=ScriptedPodman(),
            )
        assert invalid.value.failure_code == "image_digest_invalid"
    with pytest.raises(ExecutionInfrastructureError) as reference:
        PodmanExecutionEnvironment(
            podman_executable="podman",
            image_digest=DIGEST,
            workspace_root=tmp_path,
            runner=ScriptedPodman(),
            image_reference="localhost/speccircuit-verification:latest",
        )
    assert reference.value.failure_code == "image_digest_invalid"
    with pytest.raises(ExecutionInfrastructureError) as root:
        PodmanExecutionEnvironment(
            podman_executable="podman",
            image_digest=DIGEST,
            workspace_root="relative/root",
            runner=ScriptedPodman(),
        )
    assert root.value.failure_code == "workspace_root_invalid"
    with pytest.raises(ExecutionInfrastructureError):
        PodmanExecutionEnvironment(
            podman_executable="pod man",
            image_digest=DIGEST,
            workspace_root=tmp_path,
            runner=ScriptedPodman(),
        )


def test_create_refuses_spec_with_a_different_image_and_cleans_up_failed_creates(
    tmp_path: Path,
) -> None:
    environment, runner = podman_environment(tmp_path)
    store = InMemoryArtifactStore()
    other = run_spec(store, digest="sha256:" + "e" * 64)
    with pytest.raises(ExecutionInfrastructureError) as mismatch:
        environment.create(attempt(other), other)
    assert mismatch.value.failure_code == "image_digest_mismatch"
    assert runner.argv_for("create") == []

    runner.create_returncode = 125
    spec = run_spec(store)
    with pytest.raises(ExecutionInfrastructureError) as failed:
        environment.create(attempt(spec), spec)
    assert failed.value.failure_code == "container_create_failed"
    assert runner.argv_for("rm")

    runner.create_returncode = 0
    runner.start_returncode = 1
    with pytest.raises(ExecutionInfrastructureError) as start_failed:
        environment.create(attempt(spec), spec)
    assert start_failed.value.failure_code == "container_start_failed"
    assert not runner.live


def test_materialize_streams_the_archive_and_rejects_hostile_content(tmp_path: Path) -> None:
    environment, runner = podman_environment(tmp_path)
    store = InMemoryArtifactStore()
    payload = b"\x00hostile tar bytes\x00"
    spec = run_spec(store, archive_ref=archive(store, payload))
    handle = environment.create(attempt(spec), spec)
    seen: list[tuple[tuple[str, ...], bytes | None]] = []

    def handler(argv, input) -> RunOutcome:
        seen.append((argv, input))
        return RunOutcome(0, b"3\n", b"")

    runner.exec_handler = handler
    environment.materialize(handle, spec.source, store)
    ((argv, streamed),) = seen
    assert streamed == payload
    assert argv[1:3] == ("exec", "-i")
    assert f"--user={CONTAINER_USER}" in argv
    assert "--" in argv
    assert argv[argv.index("--") + 2 :][:2] == ("python3", "-c")
    assert argv[argv.index("-c") + 1] == EXTRACT_ARCHIVE_SOURCE
    assert argv[-4] == CONTAINER_WORKSPACE
    assert argv[-2] == argv[-1] == str(64 * 1024 * 1024)

    runner.exec_handler = lambda argv, input: RunOutcome(3, b"", b"parent_segment\n")
    with pytest.raises(ExecutionInfrastructureError) as rejected:
        environment.materialize(handle, spec.source, store)
    assert rejected.value.failure_code == "revision_archive_rejected"

    runner.exec_handler = lambda argv, input: RunOutcome(4, b"", b"io_error\n")
    with pytest.raises(ExecutionInfrastructureError) as failed:
        environment.materialize(handle, spec.source, store)
    assert failed.value.failure_code == "revision_materialize_failed"

    runner.exec_handler = lambda argv, input: RunOutcome(None, b"", b"", timed_out=True)
    with pytest.raises(ExecutionInfrastructureError) as slow:
        environment.materialize(handle, spec.source, store)
    assert slow.value.failure_code == "revision_materialize_timeout"

    store.tamper(spec.source.revision_artifact, b"different")
    with pytest.raises(ExecutionInfrastructureError) as tampered:
        environment.materialize(handle, spec.source, store)
    assert tampered.value.failure_code == "revision_artifact_unreadable"


def test_run_execs_argument_vector_after_separator_and_bounds_output(tmp_path: Path) -> None:
    environment, runner = podman_environment(tmp_path)
    store = InMemoryArtifactStore()
    spec = run_spec(
        store,
        commands=(
            command(
                0,
                argv=("python3", "-m", "pytest", "-q"),
                working_directory="pkg/sub",
                timeout_seconds=30,
                expected_reports=(ExpectedReport(kind="junit_xml", path="out/junit.xml"),),
            ),
        ),
    )
    handle = environment.create(attempt(spec), spec)
    execs: list[tuple[str, ...]] = []

    def handler(argv, input) -> RunOutcome:
        execs.append(argv)
        if "python3" in argv and argv[argv.index("python3") + 1] == "-c":
            return RunOutcome(0, b"<testsuite/>", b"")
        return RunOutcome(1, b"x" * 4096, b"warn", stdout_truncated=True)

    runner.exec_handler = handler
    result = environment.run(
        handle, spec.commands[0], command_index=0, limits=spec.limits, artifacts=store
    )
    # The report path is cleared and prepared first, relative to the working directory.
    prepare = execs[0]
    name = handle_name(runner.argv_for("create")[0])
    assert prepare[1:] == environment.report_prepare_argv(name, spec.commands[0])
    assert f"--user={CONTAINER_USER}" in prepare
    assert prepare[prepare.index("-c") + 1 :] == (
        REPORT_PREPARE_SOURCE,
        f"{CONTAINER_WORKSPACE}/pkg/sub",
        "out/junit.xml",
    )
    run_argv = execs[1]
    assert run_argv[1] == "exec"
    assert f"--user={CONTAINER_USER}" in run_argv
    assert f"--workdir={CONTAINER_WORKSPACE}/pkg/sub" in run_argv
    separator = run_argv.index("--")
    assert run_argv[separator + 2 :] == ("python3", "-m", "pytest", "-q")
    assert not any(a.startswith(("--env", "-e")) for a in run_argv[:separator])
    _, _, timeout, max_output = next(c for c in runner.calls if c[0] == run_argv)
    assert timeout == 30.0 and max_output == 4096
    assert result.status == "exited" and result.exit_code == 1
    assert result.stdout_truncated is True and result.stderr_truncated is False
    assert store.read(result.stdout) == b"x" * 4096
    assert store.read(result.stderr) == b"warn"
    assert result.stdout.classification == "command_stdout"
    assert len(result.reports) == 1 and result.reports[0].state == "present"
    assert store.read(result.reports[0].artifact) == b"<testsuite/>"
    reader = execs[2]
    assert reader[reader.index("-c") + 2] == f"{CONTAINER_WORKSPACE}/pkg/sub/out/junit.xml"
    assert reader[-1] == "8192"
    assert len(execs) == 3
    serialized = result.model_dump_json()
    assert str(tmp_path) not in serialized and "workspaces" not in serialized


def test_report_paths_are_prepared_before_every_command_that_expects_reports(
    tmp_path: Path,
) -> None:
    environment, runner = podman_environment(tmp_path)
    reporting = command(
        0,
        expected_reports=(
            ExpectedReport(kind="junit_xml", path=".speccircuit-verification/junit.xml"),
            ExpectedReport(kind="json", path="reports/deep/summary.json", required=False),
            ExpectedReport(kind="json", path="top.json", required=False),
        ),
    )
    prepare = environment.report_prepare_argv("box", reporting)
    assert prepare is not None
    separator = prepare.index("--")
    assert prepare[: separator + 2] == ("exec", f"--user={CONTAINER_USER}", "--", "box")
    assert prepare[separator + 2 :] == (
        "python3",
        "-c",
        REPORT_PREPARE_SOURCE,
        CONTAINER_WORKSPACE,
        ".speccircuit-verification/junit.xml",
        "reports/deep/summary.json",
        "top.json",
    )
    # A command without reports gets no extra exec.
    silent = command(0)
    assert environment.report_prepare_argv("box", silent) is None
    store = InMemoryArtifactStore()
    spec = run_spec(store, commands=(silent, reporting))
    handle = environment.create(attempt(spec), spec)
    environment.run(handle, silent, command_index=0, limits=spec.limits, artifacts=store)
    assert [call for call in runner.argv_for("exec") if REPORT_PREPARE_SOURCE in call] == []
    environment.run(handle, reporting, command_index=1, limits=spec.limits, artifacts=store)
    execs = runner.argv_for("exec")
    # Order matters: prepare, then the command, then the readers.
    assert REPORT_PREPARE_SOURCE in execs[1] and execs[2][-3:] == reporting.argv
    assert execs[3:] and all(REPORT_READER_SOURCE in call for call in execs[3:])


@pytest.mark.parametrize(
    "prepared",
    [RunOutcome(3, b"", b""), RunOutcome(None, b"", b"", timed_out=True)],
    ids=["stale_report_not_removed", "timed_out"],
)
def test_reports_are_not_read_when_their_paths_could_not_be_cleared(
    tmp_path: Path, prepared: RunOutcome
) -> None:
    environment, runner = podman_environment(tmp_path)
    store = InMemoryArtifactStore()
    reporting = command(
        0,
        expected_reports=(
            ExpectedReport(kind="junit_xml", path="out/junit.xml"),
            ExpectedReport(kind="json", path="out/extra.json", required=False),
        ),
    )
    spec = run_spec(store, commands=(reporting,))
    handle = environment.create(attempt(spec), spec)

    def handler(argv, input) -> RunOutcome:
        if REPORT_PREPARE_SOURCE in argv:
            return prepared
        if REPORT_READER_SOURCE in argv:
            raise AssertionError("a report that may predate the command must not be read")
        return RunOutcome(0, b"", b"")

    runner.exec_handler = handler
    result = environment.run(
        handle, reporting, command_index=0, limits=spec.limits, artifacts=store
    )
    # The command still ran; its reports are explicit non-evidence, never a planted pass.
    assert result.status == "exited" and result.exit_code == 0
    assert [(report.state, report.artifact) for report in result.reports] == [
        ("unreadable", None),
        ("unreadable", None),
    ]


def _prepare_reports(base: Path, *relative: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", REPORT_PREPARE_SOURCE, str(base), *relative],
        capture_output=True,
        timeout=30,
        check=False,
    )


def test_report_prepare_script_removes_earlier_reports_and_creates_parents(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    package = workspace / "pkg"
    (package / "out").mkdir(parents=True)
    planted = package / "out" / "junit.xml"
    planted.write_text("<testsuite><testcase name='shipped with the revision'/></testsuite>")
    elsewhere = workspace / "elsewhere.xml"
    elsewhere.write_text("<testsuite/>")
    (package / "linked.xml").symlink_to(elsewhere)
    (package / "taken").write_text("a file where a directory is wanted\n")

    done = _prepare_reports(
        package,
        "out/junit.xml",
        "linked.xml",
        ".speccircuit-verification/junit-node.xml",
        "reports/deep/summary.json",
        "taken/report.json",
    )
    assert done.returncode == 0 and done.stdout == b"" and done.stderr == b""
    assert not planted.exists()
    # The symlink is removed, never followed: its target is not a report of this command.
    assert not (package / "linked.xml").is_symlink() and elsewhere.is_file()
    assert (package / ".speccircuit-verification").is_dir()
    assert (package / "reports" / "deep").is_dir()
    assert (package / "taken").is_file()

    # A working directory that does not exist is not created: the command must fail as
    # it did before rather than run in a directory this step invented.
    missing = _prepare_reports(workspace / "absent", ".speccircuit-verification/junit.xml")
    assert missing.returncode == 0
    assert not (workspace / "absent").exists()


def test_report_prepare_script_fails_when_an_earlier_report_cannot_be_removed(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "junit.xml").mkdir(parents=True)  # a directory where the report belongs
    occupied = _prepare_reports(workspace, "junit.xml", "out/other.xml")
    assert occupied.returncode == 3
    # The remaining paths are still prepared.
    assert (workspace / "out").is_dir()

    if os.geteuid() != 0:  # root ignores directory permissions
        locked = workspace / "locked"
        locked.mkdir()
        (locked / "junit.xml").write_text("<testsuite/>")
        locked.chmod(0o555)
        try:
            assert _prepare_reports(workspace, "locked/junit.xml").returncode == 3
            assert (locked / "junit.xml").is_file()
        finally:
            locked.chmod(0o755)


def test_run_maps_timeout_overflow_oom_and_signals_distinctly(tmp_path: Path) -> None:
    environment, runner = podman_environment(tmp_path)
    store = InMemoryArtifactStore()
    spec = run_spec(store)
    handle = environment.create(attempt(spec), spec)
    cmd = spec.commands[0]

    runner.exec_handler = lambda argv, input: RunOutcome(None, b"partial", b"", timed_out=True)
    timed_out = environment.run(handle, cmd, command_index=0, limits=spec.limits, artifacts=store)
    assert timed_out.status == "timed_out" and timed_out.limit_exceeded == "wall_time"
    assert timed_out.exit_code is None
    assert runner.argv_for("kill")[-1][2] == "--signal=KILL"

    runner.exec_handler = lambda argv, input: RunOutcome(
        -9, b"flood", b"", stdout_truncated=True, killed_on_overflow=True
    )
    overflow = environment.run(handle, cmd, command_index=0, limits=spec.limits, artifacts=store)
    assert overflow.status == "limit_exceeded" and overflow.limit_exceeded == "output"
    assert overflow.stdout_truncated is True
    assert len(runner.argv_for("kill")) == 2

    runner.oom = True
    runner.exec_handler = lambda argv, input: RunOutcome(137, b"", b"Killed")
    oom = environment.run(handle, cmd, command_index=0, limits=spec.limits, artifacts=store)
    assert oom.status == "limit_exceeded" and oom.limit_exceeded == "memory"

    runner.oom = False
    killed = environment.run(handle, cmd, command_index=0, limits=spec.limits, artifacts=store)
    assert killed.status == "signaled" and killed.signal == 9

    runner.exec_handler = lambda argv, input: RunOutcome(130, b"", b"")
    interrupted = environment.run(handle, cmd, command_index=0, limits=spec.limits, artifacts=store)
    assert interrupted.status == "signaled" and interrupted.signal == 2

    runner.exec_handler = lambda argv, input: RunOutcome(0, b"done", b"")
    ok = environment.run(handle, cmd, command_index=1, limits=spec.limits, artifacts=store)
    assert ok.status == "exited" and ok.exit_code == 0 and ok.command_index == 1


def test_report_collection_states_and_artifact_count_bound(tmp_path: Path) -> None:
    environment, runner = podman_environment(tmp_path)
    store = InMemoryArtifactStore()
    reports = (
        ExpectedReport(kind="junit_xml", path="a.xml"),
        ExpectedReport(kind="json", path="b.json"),
        ExpectedReport(kind="json", path="c.json", required=False),
        ExpectedReport(kind="json", path="d.json", required=False),
        ExpectedReport(kind="json", path="e.json", required=False),
    )
    spec = run_spec(store, commands=(command(0, expected_reports=reports),))
    handle = environment.create(attempt(spec), spec)
    codes = {"a.xml": (0, b"<x/>"), "b.json": (3, b""), "c.json": (4, b""), "d.json": (5, b"")}

    def handler(argv, input) -> RunOutcome:
        if "-c" in argv and "lexists" in argv[argv.index("-c") + 1]:
            path = argv[argv.index("-c") + 2].rsplit("/", 1)[-1]
            code, body = codes.get(path, (0, b"{}"))
            return RunOutcome(code, body, b"")
        return RunOutcome(0, b"", b"")

    runner.exec_handler = handler
    result = environment.run(
        handle, spec.commands[0], command_index=0, limits=spec.limits, artifacts=store
    )
    states = {report.path: report.state for report in result.reports}
    assert states == {
        "a.xml": "present",
        "b.json": "missing",
        "c.json": "unreadable",
        "d.json": "oversized",
        "e.json": "present",
    }
    assert result.reports[0].artifact is not None and result.reports[1].artifact is None
    # Third present report would exceed max_artifact_count=2 on a second run.
    again = environment.run(
        handle, spec.commands[0], command_index=0, limits=spec.limits, artifacts=store
    )
    assert {r.path: r.state for r in again.reports}["a.xml"] == "oversized"


def test_cancel_kills_and_removes_and_blocks_further_runs(tmp_path: Path) -> None:
    environment, runner = podman_environment(tmp_path)
    store = InMemoryArtifactStore()
    spec = run_spec(store)
    current = attempt(spec)
    handle = environment.create(current, spec)
    assert environment.cancel(current.attempt_id) is True
    assert runner.argv_for("kill") and runner.argv_for("rm")
    assert not runner.live
    with pytest.raises(ExecutionCancelled):
        environment.run(
            handle, spec.commands[0], command_index=0, limits=spec.limits, artifacts=store
        )
    with pytest.raises(ExecutionCancelled):
        environment.materialize(handle, spec.source, store)
    assert environment.destroy(handle) is True
    with pytest.raises(ExecutionCancelled):
        environment.create(current, spec)
    fresh = attempt(spec, 2)
    assert environment.create(fresh, spec).attempt_id == "att-2"


def test_destroy_verifies_removal_and_fails_when_the_container_survives(tmp_path: Path) -> None:
    environment, runner = podman_environment(tmp_path)
    store = InMemoryArtifactStore()
    spec = run_spec(store)
    handle = environment.create(attempt(spec), spec)
    runner.rm_removes = False
    with pytest.raises(ExecutionInfrastructureError) as survived:
        environment.destroy(handle)
    assert survived.value.failure_code == "workspace_destroy_failed"
    assert runner.argv_for("container")
    runner.rm_removes = True
    assert environment.destroy(handle) is True
    (rm,) = runner.argv_for("rm")[-1:]
    assert rm[2:4] == ("-f", "-v")
    with pytest.raises(ExecutionInfrastructureError) as unknown:
        environment.run(
            handle, spec.commands[0], command_index=0, limits=spec.limits, artifacts=store
        )
    assert unknown.value.failure_code == "workspace_unknown"


def test_reconcile_orphans_removes_labelled_containers_and_markers(tmp_path: Path) -> None:
    environment, runner = podman_environment(tmp_path)
    runner.ps_names = ["speccircuit-verification-att-9-wsold", "speccircuit-verification-att-8-wsx"]
    runner.live.update(runner.ps_names)
    stale = tmp_path / "workspaces" / "speccircuit-verification-att-9-wsold.container"
    stale.touch()
    removed = environment.reconcile_orphans()
    assert removed == tuple(runner.ps_names)
    (ps,) = runner.argv_for("ps")
    assert "--filter" in ps and "label=speccircuit-verification=1" in ps
    assert not runner.live
    assert not stale.exists()


def test_preflight_reports_each_failure_code(tmp_path: Path) -> None:
    environment, runner = podman_environment(tmp_path)
    result = environment.preflight()
    assert result.rootless is True and result.image_present is True
    assert result.image_digest == DIGEST and result.version == "5.2.0"
    (image_check,) = runner.argv_for("image")
    assert image_check[3] == f"localhost/speccircuit-verification@{DIGEST}"

    runner.rootless = b"false"
    with pytest.raises(ExecutionInfrastructureError) as rootful:
        environment.preflight()
    assert rootful.value.failure_code == "podman_not_rootless"

    runner.rootless = b"true"
    runner.image_exists_returncode = 1
    with pytest.raises(ExecutionInfrastructureError) as missing:
        environment.preflight()
    assert missing.value.failure_code == "image_missing"

    runner.version_returncode = 127
    with pytest.raises(ExecutionInfrastructureError) as unavailable:
        environment.preflight()
    assert unavailable.value.failure_code == "podman_unavailable"


def test_executor_and_podman_environment_compose_through_the_core_ports(tmp_path: Path) -> None:
    environment, runner = podman_environment(tmp_path)
    runner.exec_handler = lambda argv, input: RunOutcome(0, b"ok", b"")
    executor = EnvironmentRunExecutor(environment, clock=lambda: NOW)
    store = InMemoryArtifactStore()
    spec = run_spec(store)
    result = executor.execute(spec, attempt(spec), store)
    assert result.status == "completed" and result.workspace_destroyed is True
    assert [c.exit_code for c in result.commands] == [0, 0]
    assert not runner.live
    assert not list((tmp_path / "workspaces").glob("*.container"))


# ------------------------------------------------------------------ image lock


def test_image_lock_placeholder_is_unpinned_and_refused() -> None:
    lock = load_image_lock(IMAGE_LOCK)
    assert lock.status == "unpinned" and lock.pinned is False
    assert lock.image_digest == UNPINNED_IMAGE_DIGEST
    with pytest.raises(ExecutionInfrastructureError) as refused:
        lock.require_pinned()
    assert refused.value.failure_code == "image_unpinned"
    document = json.loads(IMAGE_LOCK.read_text(encoding="utf-8"))
    with pytest.raises(ValueError, match="pinned lock"):
        VerificationImageLock.model_validate({**document, "pinned": True})
    real = {
        **document,
        "imageDigest": DIGEST,
        "baseImageDigest": DIGEST,
        "debianSnapshot": "20260915T000000Z",
        "builtAt": "2026-09-08T12:00:00Z",
        "sbomDigest": "f" * 64,
        "pinned": True,
    }
    assert VerificationImageLock.model_validate(real).require_pinned() == DIGEST
    assert VerificationImageLock.model_validate(real).debian_snapshot == "20260915T000000Z"
    with pytest.raises(ValueError):
        VerificationImageLock.model_validate({**real, "debianSnapshot": "2026-09-15"})
    with pytest.raises(ValueError, match="marked pinned"):
        VerificationImageLock.model_validate({**real, "pinned": False})
    with pytest.raises(ValueError):
        VerificationImageLock.model_validate({**real, "imageDigest": "python:3.12"})
    with pytest.raises(ExecutionInfrastructureError) as relative:
        load_image_lock("containers/verification/image.lock.json")
    assert relative.value.failure_code == "image_lock_invalid"


# ----------------------------------------------------- in-sandbox extractor


def make_tar(members: list[tuple[str, bytes | None, str, str | None]]) -> bytes:
    """Build a tar from ``(name, content, type, linkname)`` tuples."""

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for name, content, kind, linkname in members:
            info = tarfile.TarInfo(name)
            if kind == "dir":
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
            elif kind == "sym":
                info.type = tarfile.SYMTYPE
                info.linkname = linkname or ""
            elif kind == "hard":
                info.type = tarfile.LNKTYPE
                info.linkname = linkname or ""
            elif kind == "fifo":
                info.type = tarfile.FIFOTYPE
            elif kind == "chr":
                info.type = tarfile.CHRTYPE
                info.devmajor, info.devminor = 1, 3
            else:
                info.type = tarfile.REGTYPE
                info.size = len(content or b"")
                info.mode = 0o644
            tar.addfile(info, io.BytesIO(content) if content is not None else None)
    return buffer.getvalue()


def extract(
    tmp_path: Path,
    payload: bytes,
    *,
    entries=1000,
    entry=1 << 20,
    total=1 << 22,
    create_dest: bool = True,
):
    dest = tmp_path / "workspace"
    if create_dest:
        dest.mkdir(exist_ok=True)
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            EXTRACT_ARCHIVE_SOURCE,
            str(dest),
            str(entries),
            str(entry),
            str(total),
        ],
        input=payload,
        capture_output=True,
        check=False,
        timeout=60,
    )
    return completed.returncode, completed.stderr.decode().strip(), dest


def test_extractor_accepts_a_well_formed_revision_archive(tmp_path: Path) -> None:
    payload = make_tar(
        [
            ("src", None, "dir", None),
            ("src/app.py", b"print('hi')\n", "reg", None),
            ("README.md", b"# doc", "reg", None),
            ("src/link.py", None, "sym", "app.py"),
            ("bin", None, "dir", None),
            ("bin/tool", b"#!/usr/bin/env python3\n", "reg", None),
        ]
    )
    code, stderr, dest = extract(tmp_path, payload)
    assert code == 0, stderr
    assert (dest / "src" / "app.py").read_bytes() == b"print('hi')\n"
    assert (dest / "README.md").read_bytes() == b"# doc"
    assert (dest / "src" / "link.py").is_symlink()
    assert (dest / "src" / "link.py").read_bytes() == b"print('hi')\n"


@pytest.mark.parametrize(
    ("members", "expected"),
    [
        ([("/etc/passwd", b"x", "reg", None)], "absolute_path"),
        ([("../escaped.txt", b"x", "reg", None)], "parent_segment"),
        ([("a/../escaped.txt", b"x", "reg", None)], "parent_segment"),
        ([("a//b.txt", b"x", "reg", None)], "empty_segment"),
        ([("a/./b.txt", b"x", "reg", None)], "dot_segment"),
        ([("a\\b.txt", b"x", "reg", None)], "backslash_in_path"),
        ([("C:/x.txt", b"x", "reg", None)], "drive_path"),
        ([("a.txt", b"x", "reg", None), ("./a.txt", b"y", "reg", None)], "duplicate_path"),
        ([("a.txt", b"x", "reg", None), ("b.txt", None, "hard", "a.txt")], "hardlink"),
        ([("dev", None, "chr", None)], "device"),
        ([("pipe", None, "fifo", None)], "fifo"),
        ([("etc", None, "sym", "/etc")], "symlink_target"),
        ([("up", None, "sym", "../../outside")], "symlink_target"),
        ([("d", None, "dir", None), ("d/up", None, "sym", "../../outside")], "symlink_target"),
    ],
)
def test_extractor_rejects_hostile_members_before_any_command_runs(
    tmp_path: Path, members, expected: str
) -> None:
    code, stderr, dest = extract(tmp_path, make_tar(members))
    assert code == 3
    assert stderr == expected
    assert not (tmp_path / "escaped.txt").exists()
    assert not (tmp_path / "outside").exists()
    assert not (dest / "etc").exists()


def test_extractor_enforces_bounds_and_rejects_non_archives(tmp_path: Path) -> None:
    many = make_tar([(f"f{i}.txt", b"x", "reg", None) for i in range(5)])
    code, stderr, _ = extract(tmp_path, many, entries=4)
    assert (code, stderr) == (3, "entries_exceeded")
    big = make_tar([("big.bin", b"x" * 2048, "reg", None)])
    code, stderr, _ = extract(tmp_path, big, entry=1024)
    assert (code, stderr) == (3, "entry_too_large")
    code, stderr, _ = extract(
        tmp_path, make_tar([(f"t{i}", b"x" * 700, "reg", None) for i in range(3)]), total=2000
    )
    assert (code, stderr) == (3, "total_too_large")
    code, stderr, _ = extract(tmp_path, b"this is not a tar archive at all" * 40)
    assert (code, stderr) == (3, "not_tar")
    code, stderr, _ = extract(tmp_path / "missing-parent", make_tar([]), create_dest=False)
    assert (code, stderr) == (3, "dest_missing")
    usage = subprocess.run(
        [sys.executable, "-c", EXTRACT_ARCHIVE_SOURCE, "/workspace"],
        input=b"",
        capture_output=True,
        check=False,
        timeout=60,
    )
    assert usage.returncode == 2


def github_tarball(members: list[tuple[str, bytes | None, str, str | None]]) -> bytes:
    """Build a GitHub-shaped tarball: gzip, pax global header, one top-level directory."""

    buffer = io.BytesIO()
    with tarfile.open(
        fileobj=buffer,
        mode="w:gz",
        format=tarfile.PAX_FORMAT,
        pax_headers={"comment": "a" * 40},
    ) as tar:
        for name, content, kind, linkname in members:
            info = tarfile.TarInfo(name)
            if kind == "dir":
                info.type = tarfile.DIRTYPE
                info.mode = 0o775
            elif kind == "sym":
                info.type = tarfile.SYMTYPE
                info.linkname = linkname or ""
            else:
                info.type = tarfile.REGTYPE
                info.size = len(content or b"")
                info.mode = 0o664
            tar.addfile(info, io.BytesIO(content) if content is not None else None)
    return buffer.getvalue()


def extract_prefixed(tmp_path: Path, payload: bytes, strip: str = "1"):
    dest = tmp_path / "workspace"
    dest.mkdir(exist_ok=True)
    completed = subprocess.run(
        [sys.executable, "-c", EXTRACT_ARCHIVE_SOURCE, str(dest), "1000", str(1 << 20),
         str(1 << 22), strip],
        input=payload,
        capture_output=True,
        check=False,
        timeout=60,
    )
    return completed.returncode, completed.stderr.decode().strip(), dest


def test_extractor_strips_the_single_github_tarball_prefix(tmp_path: Path) -> None:
    prefix = "acme-widgets-aaaaaaa"
    payload = github_tarball(
        [
            (f"{prefix}/", None, "dir", None),
            (f"{prefix}/README.md", b"hello\n", "reg", None),
            (f"{prefix}/pkg/", None, "dir", None),
            (f"{prefix}/pkg/mod.py", b"x = 1\n", "reg", None),
            (f"{prefix}/pkg/link", None, "sym", "../README.md"),
        ]
    )
    code, stderr, dest = extract_prefixed(tmp_path, payload)
    assert (code, stderr) == (0, "")
    assert (dest / "README.md").read_bytes() == b"hello\n"
    assert (dest / "pkg" / "mod.py").read_bytes() == b"x = 1\n"
    assert os.readlink(dest / "pkg" / "link") == "../README.md"
    assert not (dest / prefix).exists()


@pytest.mark.parametrize(
    ("members", "expected"),
    [
        (
            [("one/a.txt", b"a", "reg", None), ("two/b.txt", b"b", "reg", None)],
            "prefix_mismatch",
        ),
        ([("top.txt", b"a", "reg", None)], "prefix_mismatch"),
        ([("p/", None, "dir", None), ("p/link", None, "sym", "../../escape")], "symlink_target"),
        ([("p/", None, "dir", None), ("p/../escape.txt", b"x", "reg", None)], "parent_segment"),
    ],
    ids=["two-prefixes", "file-at-top", "escaping-symlink", "parent-segment"],
)
def test_extractor_rejects_prefixed_archives_that_leave_the_prefix(
    tmp_path: Path, members, expected: str
) -> None:
    code, stderr, _ = extract_prefixed(tmp_path, github_tarball(members))
    assert (code, stderr) == (3, expected)
    assert not (tmp_path / "escape").exists()


def test_extractor_refuses_an_unknown_strip_argument(tmp_path: Path) -> None:
    code, _, _ = extract_prefixed(tmp_path, github_tarball([]), strip="2")
    assert code == 2


def test_materialize_asks_the_extractor_to_strip_only_prefixed_archives(tmp_path: Path) -> None:
    environment, runner = podman_environment(tmp_path)
    store = InMemoryArtifactStore()
    ref = store.store(
        b"gz", media_type=PREFIXED_ARCHIVE_MEDIA_TYPE, classification="revision_archive"
    )
    spec = run_spec(store, archive_ref=ref)
    handle = environment.create(attempt(spec), spec)
    seen: list[tuple[str, ...]] = []

    def handler(argv, input) -> RunOutcome:
        seen.append(argv)
        return RunOutcome(0, b"1\n", b"")

    runner.exec_handler = handler
    environment.materialize(handle, spec.source, store)
    ((argv,),) = (seen,)
    assert argv[-1] == "1"
    assert argv[-5] == CONTAINER_WORKSPACE


def test_extractor_source_is_self_contained_stdlib_only() -> None:
    assert "speccircuit" not in EXTRACT_ARCHIVE_SOURCE.lower()
    assert "subprocess" not in EXTRACT_ARCHIVE_SOURCE
    assert 'filter="data"' in EXTRACT_ARCHIVE_SOURCE


# --------------------------------------------------------- real Podman smoke


@pytest.mark.podman
def test_real_podman_executes_python_and_destroys_the_container(tmp_path: Path) -> None:
    environment = real_environment(tmp_path / "workspaces")
    store = InMemoryArtifactStore()
    payload = make_tar([("hello.py", b"print('sandbox ok')\n", "reg", None)])
    spec = RunSpec(
        request_id="req-real",
        profile_id="pilot.python",
        profile_version=1,
        policy_digest="d" * 64,
        source=SourceRevision(
            repository="team/repo",
            base_sha=BASE,
            head_sha=HEAD,
            revision_artifact=archive(store, payload),
        ),
        environment=environment_spec(environment.image.split("@", 1)[1]),
        limits=limits(),
        deadline=datetime.now(UTC) + timedelta(minutes=5),
        commands=(command(0, argv=("python3", "hello.py")),),
    )
    executor = EnvironmentRunExecutor(environment)
    result = executor.execute(spec, attempt(spec), store)
    assert result.status == "completed" and result.workspace_destroyed is True
    assert result.commands[0].exit_code == 0
    assert store.read(result.commands[0].stdout).strip() == b"sandbox ok"
    assert environment.reconcile_orphans() == ()


@pytest.mark.podman
def test_real_podman_runs_a_node_reproduction_with_offline_dependencies(tmp_path: Path) -> None:
    """The shipped ``node.test.reproduce`` vector, in the image, without a network.

    The test file imports a package that exists only in the operator's dependency archive,
    and Node writes its JUnit report into a directory the revision does not contain.
    """

    lockfile = b'{"lockfileVersion": 3}\n'
    dependencies = tmp_path / "dependencies"
    dependencies.mkdir()
    (dependencies / f"{hashlib.sha256(lockfile).hexdigest()}.tar").write_bytes(
        make_tar(
            [
                (
                    "node_modules/tiny-money/package.json",
                    b'{"name": "tiny-money", "version": "1.0.0", "type": "module",'
                    b' "exports": "./index.js"}',
                    "reg",
                    None,
                ),
                (
                    "node_modules/tiny-money/index.js",
                    b"export const cents = (value) => Math.round(value * 100);\n",
                    "reg",
                    None,
                ),
            ]
        )
    )
    environment = real_environment(tmp_path / "workspaces", dependency_root=dependencies)
    store = InMemoryArtifactStore()
    target = "test/refund.test.mjs"
    payload = make_tar(
        [
            ("package-lock.json", lockfile, "reg", None),
            (
                target,
                b"import test from 'node:test';\n"
                b"import assert from 'node:assert';\n"
                b"import { cents } from 'tiny-money';\n"
                b"test('refund keeps the audit record', () => assert.equal(cents(1.1), 111));\n",
                "reg",
                None,
            ),
        ]
    )
    profile = ProtectedRegistry.installed().profile("pilot.typescript", 1)
    template = next(t for t in profile.templates if t.template_id == "node.test.reproduce")
    reproduce = command(
        0,
        template_id=template.template_id,
        template_version=template.version,
        argv=tuple(argument.replace("{test_target}", target) for argument in template.argv),
        expected_reports=tuple(
            ExpectedReport(kind=report.kind, path=report.path)
            for report in template.expected_reports
        ),
    )
    spec = RunSpec(
        request_id="req-real-node",
        profile_id="pilot.typescript",
        profile_version=1,
        policy_digest="d" * 64,
        source=SourceRevision(
            repository="team/repo",
            base_sha=BASE,
            head_sha=HEAD,
            revision_artifact=archive(store, payload),
        ),
        environment=environment_spec(environment.image.split("@", 1)[1]),
        limits=limits(max_pids=256, output_bytes=64 * 1024, max_artifact_bytes=64 * 1024),
        deadline=datetime.now(UTC) + timedelta(minutes=5),
        commands=(reproduce,),
    )
    result = EnvironmentRunExecutor(environment).execute(spec, attempt(spec), store)
    assert result.status == "completed" and result.workspace_destroyed is True
    (ran,) = result.commands
    # The assertion in the test file fails, so Node exits 1 and reports that failure.
    assert ran.status == "exited" and ran.exit_code == 1
    (report,) = ran.reports
    assert report.state == "present"
    document = store.read(report.artifact)
    assert b"refund keeps the audit record" in document and b"<failure" in document
    assert environment.reconcile_orphans() == ()
