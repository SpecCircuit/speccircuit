"""Per-run, content-addressed, permission-restricted artifact storage on the local disk.

Layout is ``<root>/<run_id>/<sha256>``. Writes are atomic (temporary file, fsync,
``os.replace``), files are ``0o600`` and directories ``0o700``, symlinks are refused on
every path, and every read re-verifies size and digest. The ``storage_id`` in an
``ArtifactRef`` is an opaque identifier, never a filesystem path. There is no cross-run
deduplication: deleting a run removes exactly its own directory.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import tempfile
from pathlib import Path

from speccircuit_core.execution import (
    ArtifactClassification,
    ArtifactIntegrityError,
    ArtifactRef,
    content_digest,
)

DEFAULT_MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_RUN_ARTIFACTS = 1_000
DEFAULT_MAX_RUN_BYTES = 1024**3
_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_DIR_MODE = stat.S_IRWXU
_FILE_MODE = stat.S_IRUSR | stat.S_IWUSR


class ArtifactBoundError(ValueError):
    """A store would exceed the per-artifact or per-run bound."""


class ArtifactRootError(RuntimeError):
    """The artifact root or a run directory is unusable or unsafe."""


def _no_follow_open(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NOFOLLOW)


class LocalArtifactRoot:
    """``ArtifactStore`` bound to one run under an absolute protected root."""

    def __init__(
        self,
        root: Path | str,
        *,
        run_id: str,
        max_artifact_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES,
        max_run_artifacts: int = DEFAULT_MAX_RUN_ARTIFACTS,
        max_run_bytes: int = DEFAULT_MAX_RUN_BYTES,
    ) -> None:
        candidate = Path(root)
        if not candidate.is_absolute():
            raise ArtifactRootError("artifact root must be an absolute path")
        if not _RUN_ID.fullmatch(run_id):
            raise ArtifactRootError("run_id is not a safe artifact directory name")
        if min(max_artifact_bytes, max_run_artifacts, max_run_bytes) < 1:
            raise ArtifactRootError("artifact bounds must be positive")
        candidate.mkdir(mode=_DIR_MODE, parents=True, exist_ok=True)
        if candidate.is_symlink():
            raise ArtifactRootError("artifact root must not be a symlink")
        self._root = candidate.resolve(strict=True)
        if not self._root.is_dir():
            raise ArtifactRootError("artifact root must be a directory")
        os.chmod(self._root, _DIR_MODE)
        self._run_id = run_id
        self._max_artifact_bytes = max_artifact_bytes
        self._max_run_artifacts = max_run_artifacts
        self._max_run_bytes = max_run_bytes

    @classmethod
    def for_run(cls, root: Path | str, run_id: str, **bounds: int) -> LocalArtifactRoot:
        return cls(root, run_id=run_id, **bounds)

    @property
    def root(self) -> Path:
        return self._root

    @property
    def run_id(self) -> str:
        return self._run_id

    # --- paths -----------------------------------------------------------------------------

    def _run_directory(self, run_id: str, *, create: bool) -> Path:
        if not _RUN_ID.fullmatch(run_id):
            raise ArtifactRootError("run_id is not a safe artifact directory name")
        directory = self._root / run_id
        if directory.is_symlink():
            raise ArtifactRootError("run artifact directory must not be a symlink")
        if create:
            directory.mkdir(mode=_DIR_MODE, exist_ok=True)
            os.chmod(directory, _DIR_MODE)
        if directory.exists() and not directory.is_dir():
            raise ArtifactRootError("run artifact directory is not a directory")
        return directory

    def _artifact_path(self, digest: str, *, create: bool) -> Path:
        if not _DIGEST.fullmatch(digest):
            raise ArtifactIntegrityError("artifact digest is not a SHA-256 hex string")
        path = self._run_directory(self._run_id, create=create) / digest
        if path.is_symlink():
            raise ArtifactRootError("artifact path must not be a symlink")
        return path

    @staticmethod
    def storage_id_for(run_id: str, digest: str) -> str:
        run_hash = hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:16]
        return f"run-{run_hash}-{digest[:24]}"

    def _run_usage(self) -> tuple[int, int]:
        directory = self._root / self._run_id
        if not directory.is_dir() or directory.is_symlink():
            return 0, 0
        count = 0
        total = 0
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_symlink():
                    raise ArtifactRootError("run artifact directory contains a symlink")
                if entry.is_file(follow_symlinks=False):
                    count += 1
                    total += entry.stat(follow_symlinks=False).st_size
        return count, total

    # --- ArtifactStore -------------------------------------------------------------------

    def store(
        self,
        content: bytes,
        *,
        media_type: str,
        classification: ArtifactClassification,
    ) -> ArtifactRef:
        content = bytes(content)
        if len(content) > self._max_artifact_bytes:
            raise ArtifactBoundError("artifact exceeds the per-artifact size bound")
        digest = content_digest(content)
        ref = ArtifactRef(
            digest=digest,
            size_bytes=len(content),
            media_type=media_type,
            classification=classification,
            storage_id=self.storage_id_for(self._run_id, digest),
        )
        path = self._artifact_path(digest, create=True)
        if path.exists():
            self.read(ref)
            return ref
        count, total = self._run_usage()
        if count + 1 > self._max_run_artifacts:
            raise ArtifactBoundError("run exceeds the artifact count bound")
        if total + len(content) > self._max_run_bytes:
            raise ArtifactBoundError("run exceeds the artifact byte bound")
        descriptor, name = tempfile.mkstemp(
            dir=path.parent, prefix=f".{digest[:12]}.", suffix=".tmp"
        )
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                os.chmod(temporary, _FILE_MODE)
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        return ref

    def read(self, ref: ArtifactRef) -> bytes:
        ref = ArtifactRef.model_validate(ref)
        if ref.storage_id != self.storage_id_for(self._run_id, ref.digest):
            raise ArtifactIntegrityError("artifact reference does not belong to this run")
        path = self._artifact_path(ref.digest, create=False)
        try:
            with open(path, "rb", opener=_no_follow_open) as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise ArtifactIntegrityError("artifact is not a regular file")
                content = handle.read(ref.size_bytes + 1)
        except FileNotFoundError:
            raise ArtifactIntegrityError("artifact is missing") from None
        except OSError as error:
            raise ArtifactIntegrityError("artifact could not be read") from error
        if len(content) != ref.size_bytes or content_digest(content) != ref.digest:
            raise ArtifactIntegrityError("artifact digest or size mismatch")
        return content

    def exists(self, ref: ArtifactRef) -> bool:
        ref = ArtifactRef.model_validate(ref)
        if ref.storage_id != self.storage_id_for(self._run_id, ref.digest):
            return False
        try:
            path = self._artifact_path(ref.digest, create=False)
        except (ArtifactIntegrityError, ArtifactRootError):
            return False
        return path.is_file() and not path.is_symlink()

    # --- deletion --------------------------------------------------------------------------

    def delete_run(self, run_id: str) -> int:
        """Remove exactly one run's artifact directory; symlinks anywhere abort."""

        directory = self._run_directory(run_id, create=False)
        if not directory.exists():
            return 0
        # Validate the whole tree before removing anything so an unsafe entry aborts
        # without a partial deletion.
        walked = list(os.walk(directory, topdown=False, followlinks=False))
        for current, directories, files in walked:
            base = Path(current)
            for name in (*files, *directories):
                path = base / name
                if path.is_symlink() or not (path.is_file() or path.is_dir()):
                    raise ArtifactRootError("run artifact directory contains a symlink")
        deleted = 0
        for current, directories, files in walked:
            base = Path(current)
            for name in files:
                (base / name).unlink()
                deleted += 1
            for name in directories:
                (base / name).rmdir()
        directory.rmdir()
        return deleted


__all__ = [
    "DEFAULT_MAX_ARTIFACT_BYTES",
    "DEFAULT_MAX_RUN_ARTIFACTS",
    "DEFAULT_MAX_RUN_BYTES",
    "ArtifactBoundError",
    "ArtifactRootError",
    "LocalArtifactRoot",
]
