"""Complete immutable revision materialization from a local Git repository.

The provider reads Git objects only, through fixed plumbing (``cat-file`` and
``ls-tree``) with the same hardened environment as the read-only comparison
adapter: no checkout, no hooks, no filters or smudge, no working-tree reads, and
no ref re-resolution. The result is a deterministic tar built by
``archive_policy`` and stored as an opaque, content-addressed
``revision_archive`` artifact. Extraction and validation happen inside the
sandbox, never on the host.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Iterable, Sequence
from pathlib import Path

from speccircuit_core.execution import (
    ArtifactSink,
    RevisionMaterializationError,
    RevisionUnsupportedError,
    SourceRevision,
)

from .archive_policy import (
    ARCHIVE_MEDIA_TYPE,
    EXECUTABLE_MODE,
    FILE_MODE,
    SYMLINK_MODE,
    ArchiveBounds,
    ArchiveEntry,
    ArchivePolicyError,
    build_deterministic_tar,
    normalize_archive_path,
    validate_entries,
    validate_symlink_target,
)
from .local_git import LocalGitError, LocalGitRepository

_IMMUTABLE_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_GIT_TIMEOUT_SECONDS = 120
_MODE_FILE = "100644"
_MODE_EXECUTABLE = "100755"
_MODE_SYMLINK = "120000"
_MODE_GITLINK = "160000"


class RevisionArtifactError(RevisionMaterializationError):
    """A sanitized failure to materialize an immutable revision."""


class RevisionArtifactUnsupported(RevisionArtifactError, RevisionUnsupportedError):
    """The provider or repository shape cannot be materialized; never a pass."""


class LocalGitRevisionArtifactProvider:
    """Materialize one exact head commit from a selected local repository."""

    def __init__(
        self,
        repository: LocalGitRepository | Path | str,
        *,
        approved_roots: Iterable[Path | str] = (),
        git_executable: str = "git",
        bounds: ArchiveBounds | None = None,
    ) -> None:
        if isinstance(repository, LocalGitRepository):
            self._root = repository.root
        else:
            try:
                self._root = LocalGitRepository(
                    repository,
                    approved_roots=approved_roots,
                    git_executable=git_executable,
                ).root
            except LocalGitError as error:
                raise RevisionArtifactError(str(error)) from None
        self._git_executable = git_executable
        self._bounds = bounds or ArchiveBounds()

    @property
    def root(self) -> Path:
        return self._root

    def materialize_revision(
        self, source: SourceRevision, artifacts: ArtifactSink
    ) -> SourceRevision:
        head = source.head_sha
        if _IMMUTABLE_SHA.fullmatch(head) is None:
            raise RevisionArtifactError("head revision must be a lowercase full immutable SHA")
        object_type = self._text(self._run(("cat-file", "-t", head), "object type"))
        if object_type != "commit":
            raise RevisionArtifactError("head revision does not name a commit object")
        descriptors = self._list_tree(head)
        entries = tuple(entry for entry, _ in descriptors)
        try:
            validate_entries(entries, self._bounds)
        except ArchivePolicyError as error:
            raise RevisionArtifactError(f"revision violates the archive policy: {error}") from None
        blobs = self._read_blobs(tuple(sha for _, sha in descriptors))
        members: list[tuple[ArchiveEntry, bytes]] = []
        for entry, sha in descriptors:
            content = blobs[sha]
            if entry.kind == "symlink":
                try:
                    target = content.decode("utf-8", errors="strict")
                except UnicodeDecodeError:
                    raise RevisionArtifactError("symlink target is not valid UTF-8") from None
                try:
                    validate_symlink_target(entry.path, target)
                except ArchivePolicyError as error:
                    raise RevisionArtifactError(
                        f"revision violates the archive policy: {error}"
                    ) from None
                members.append((ArchiveEntry(entry.path, "symlink", SYMLINK_MODE, 0, target), b""))
            else:
                if len(content) != entry.size:
                    raise RevisionArtifactError("blob size does not match the tree listing")
                members.append((entry, content))
        try:
            archive = build_deterministic_tar(members, self._bounds)
        except ArchivePolicyError as error:
            raise RevisionArtifactError(f"revision violates the archive policy: {error}") from None
        ref = artifacts.store(
            archive, media_type=ARCHIVE_MEDIA_TYPE, classification="revision_archive"
        )
        return SourceRevision(
            repository=source.repository,
            base_sha=source.base_sha,
            head_sha=head,
            revision_artifact=ref,
        )

    def _list_tree(self, head: str) -> tuple[tuple[ArchiveEntry, str], ...]:
        output = self._run(("ls-tree", "-r", "-z", "--long", head, "--"), "tree listing")
        descriptors: list[tuple[ArchiveEntry, str]] = []
        for raw in output.split(b"\x00"):
            if not raw:
                continue
            if len(descriptors) >= self._bounds.max_entries:
                raise RevisionArtifactError("revision exceeds the archive entry-count bound")
            header, separator, raw_path = raw.partition(b"\t")
            if not separator:
                raise RevisionArtifactError("local Git returned a malformed tree entry")
            fields = header.decode("ascii", errors="strict").split()
            if len(fields) != 4:
                raise RevisionArtifactError("local Git returned a malformed tree entry")
            mode, object_type, sha, size_text = fields
            try:
                path = normalize_archive_path(raw_path.decode("utf-8", errors="strict"))
            except (UnicodeDecodeError, ArchivePolicyError):
                raise RevisionArtifactError("revision contains an unsafe path") from None
            if mode == _MODE_GITLINK or object_type == "commit":
                raise RevisionArtifactUnsupported("submodules are not supported")
            if object_type != "blob" or _IMMUTABLE_SHA.fullmatch(sha) is None:
                raise RevisionArtifactError("local Git returned an unexpected tree object")
            if not size_text.isdecimal():
                raise RevisionArtifactError("local Git returned a malformed blob size")
            size = int(size_text)
            if mode == _MODE_SYMLINK:
                if size > self._bounds.max_entry_bytes:
                    raise RevisionArtifactError("symlink target exceeds the entry byte bound")
                entry = ArchiveEntry(path, "symlink", SYMLINK_MODE, 0, "pending")
            elif mode == _MODE_EXECUTABLE:
                entry = ArchiveEntry(path, "file", EXECUTABLE_MODE, size)
            elif mode == _MODE_FILE:
                entry = ArchiveEntry(path, "file", FILE_MODE, size)
            else:
                raise RevisionArtifactUnsupported(f"tree entry mode {mode} is not supported")
            descriptors.append((entry, sha))
        return tuple(descriptors)

    def _read_blobs(self, shas: Sequence[str]) -> dict[str, bytes]:
        unique = tuple(dict.fromkeys(shas))
        if not unique:
            return {}
        request = "".join(f"{sha}\n" for sha in unique).encode("ascii")
        output = self._run(("cat-file", "--batch"), "blob read", stdin=request)
        blobs: dict[str, bytes] = {}
        position = 0
        for sha in unique:
            newline = output.find(b"\n", position)
            if newline < 0:
                raise RevisionArtifactError("local Git returned a truncated batch response")
            header = output[position:newline].decode("ascii", errors="strict").split()
            if len(header) != 3 or header[0] != sha or header[1] != "blob":
                raise RevisionArtifactError("local Git returned an unexpected batch object")
            size = int(header[2])
            start = newline + 1
            end = start + size
            if end + 1 > len(output) or output[end : end + 1] != b"\n":
                raise RevisionArtifactError("local Git returned a truncated batch object")
            blobs[sha] = output[start:end]
            position = end + 1
        return blobs

    @staticmethod
    def _text(value: bytes) -> str:
        return value.decode("utf-8", errors="strict").strip()

    def _run(
        self, arguments: Sequence[str], operation: str, *, stdin: bytes | None = None
    ) -> bytes:
        environment = os.environ.copy()
        environment.update(
            {
                "GIT_EXTERNAL_DIFF": "",
                "GIT_LITERAL_PATHSPECS": "1",
                "GIT_NO_LAZY_FETCH": "1",
                "GIT_NO_REPLACE_OBJECTS": "1",
                "GIT_OPTIONAL_LOCKS": "0",
                "GIT_PAGER": "cat",
                "GIT_TERMINAL_PROMPT": "0",
            }
        )
        try:
            result = subprocess.run(
                (
                    self._git_executable,
                    "--no-optional-locks",
                    "-C",
                    str(self._root),
                    *arguments,
                ),
                check=False,
                capture_output=True,
                cwd=self._root,
                env=environment,
                input=stdin,
                timeout=_GIT_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise RevisionArtifactError(f"local Git {operation} could not be executed") from error
        if result.returncode != 0:
            raise RevisionArtifactError(f"local Git {operation} failed")
        return result.stdout


__all__ = [
    "LocalGitRevisionArtifactProvider",
    "RevisionArtifactError",
    "RevisionArtifactUnsupported",
]
