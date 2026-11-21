"""Revision archive format contract and validator.

This module is deliberately standard-library only and imports nothing from the
platform, so the isolation adapter can copy its source into a sandbox and run the
same validator there before anything is extracted.

Archive contract (``speccircuit-revision-tar-v1``):

* POSIX.1-2001 (PAX) tar; no compression on the host side.
* Members are the repository's regular files and symlinks only, sorted by their
  normalized POSIX path (code-point order). No directory members are emitted;
  an extractor must create parent directories itself.
* ``uid``/``gid`` are ``0``, ``uname``/``gname`` are empty, ``mtime`` is ``0``.
* Regular files carry mode ``0o644`` or ``0o755`` only (the Git executable bit);
  symlinks carry mode ``0o777`` and their target in ``linkname``.
* Anything else (hardlinks, devices, FIFOs, sockets, absolute or traversing
  paths, symlinks escaping the archive root, submodules) is rejected.
"""

from __future__ import annotations

import io
import posixpath
import tarfile
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

ARCHIVE_FORMAT = "speccircuit-revision-tar-v1"
ARCHIVE_MEDIA_TYPE = "application/x-tar"
# A provider-built gzip tar whose members all sit under one generated top-level
# directory (GitHub's immutable tarball). The host stores it opaquely like any other
# revision archive; the sandbox extractor strips that one directory and applies the
# same member contract to what remains.
PREFIXED_ARCHIVE_MEDIA_TYPE = "application/vnd.speccircuit.prefixed-tar+gzip"
FILE_MODE = 0o644
EXECUTABLE_MODE = 0o755
SYMLINK_MODE = 0o777
MAX_PATH_BYTES = 4_096

_UNSAFE_SEGMENTS = frozenset({"", ".", ".."})
_ALLOWED_MEMBER_TYPES = frozenset(
    {tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.SYMTYPE, tarfile.DIRTYPE}
)


class ArchivePolicyError(ValueError):
    """An archive entry or bound violates the revision archive contract."""


@dataclass(frozen=True, slots=True)
class ArchiveBounds:
    """Hard limits applied both when building and when validating an archive."""

    max_entries: int = 200_000
    max_entry_bytes: int = 64 * 1024 * 1024
    max_total_bytes: int = 2 * 1024 * 1024 * 1024
    max_compressed_bytes: int = 512 * 1024 * 1024
    max_expansion_ratio: int = 100

    def __post_init__(self) -> None:
        for name in (
            "max_entries",
            "max_entry_bytes",
            "max_total_bytes",
            "max_compressed_bytes",
            "max_expansion_ratio",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ArchivePolicyError(f"{name} must be a positive integer")


@dataclass(frozen=True, slots=True)
class ArchiveEntry:
    """One validated archive member description (content is supplied separately)."""

    path: str
    kind: Literal["file", "symlink"]
    mode: int
    size: int
    link_target: str | None = None


def normalize_archive_path(path: str) -> str:
    """Return ``path`` if it is a safe, already-normalized relative POSIX path."""

    if not isinstance(path, str) or not path:
        raise ArchivePolicyError("archive path must be a non-empty string")
    if "\x00" in path or "\\" in path:
        raise ArchivePolicyError("archive path contains a forbidden character")
    if path.startswith("/") or (len(path) > 1 and path[1] == ":" and path[0].isalpha()):
        raise ArchivePolicyError("archive path must be relative")
    if len(path.encode("utf-8", errors="surrogateescape")) > MAX_PATH_BYTES:
        raise ArchivePolicyError("archive path is too long")
    segments = path.split("/")
    if any(segment in _UNSAFE_SEGMENTS for segment in segments):
        raise ArchivePolicyError("archive path contains an empty, dot, or parent segment")
    if posixpath.normpath(path) != path:
        raise ArchivePolicyError("archive path is not normalized")
    return path


def validate_symlink_target(path: str, target: str) -> str:
    """Ensure a symlink at ``path`` cannot point outside the archive root."""

    if not isinstance(target, str) or not target:
        raise ArchivePolicyError("symlink target must be a non-empty string")
    if "\x00" in target or "\\" in target:
        raise ArchivePolicyError("symlink target contains a forbidden character")
    if target.startswith("/") or (len(target) > 1 and target[1] == ":" and target[0].isalpha()):
        raise ArchivePolicyError("symlink target must be relative")
    if len(target.encode("utf-8", errors="surrogateescape")) > MAX_PATH_BYTES:
        raise ArchivePolicyError("symlink target is too long")
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(path), target))
    if resolved == ".." or resolved.startswith("../") or resolved.startswith("/"):
        raise ArchivePolicyError("symlink target escapes the archive root")
    return target


def validate_entries(
    entries: Iterable[ArchiveEntry], bounds: ArchiveBounds
) -> tuple[ArchiveEntry, ...]:
    """Validate a proposed member list against the contract and ``bounds``."""

    seen: set[str] = set()
    total = 0
    validated: list[ArchiveEntry] = []
    for entry in entries:
        if len(validated) >= bounds.max_entries:
            raise ArchivePolicyError("archive exceeds the entry-count bound")
        normalize_archive_path(entry.path)
        if entry.path in seen:
            raise ArchivePolicyError("archive contains a duplicate normalized path")
        seen.add(entry.path)
        if entry.kind == "file":
            if entry.mode not in {FILE_MODE, EXECUTABLE_MODE}:
                raise ArchivePolicyError("regular files must use mode 0644 or 0755")
            if entry.link_target is not None:
                raise ArchivePolicyError("regular files cannot carry a link target")
        elif entry.kind == "symlink":
            if entry.mode != SYMLINK_MODE:
                raise ArchivePolicyError("symlinks must use mode 0777")
            if entry.size != 0:
                raise ArchivePolicyError("symlinks carry no content")
            if entry.link_target is None:
                raise ArchivePolicyError("symlinks require a link target")
            validate_symlink_target(entry.path, entry.link_target)
        else:
            raise ArchivePolicyError("unsupported archive entry kind")
        if isinstance(entry.size, bool) or not isinstance(entry.size, int) or entry.size < 0:
            raise ArchivePolicyError("archive entry size must be a non-negative integer")
        if entry.size > bounds.max_entry_bytes:
            raise ArchivePolicyError("archive entry exceeds the per-entry byte bound")
        total += entry.size
        if total > bounds.max_total_bytes:
            raise ArchivePolicyError("archive exceeds the total byte bound")
        validated.append(entry)
    return tuple(validated)


def build_deterministic_tar(
    members: Iterable[tuple[ArchiveEntry, bytes]],
    bounds: ArchiveBounds,
) -> bytes:
    """Serialize validated members as a byte-stable PAX tar."""

    ordered = sorted(members, key=lambda item: item[0].path)
    validate_entries((entry for entry, _ in ordered), bounds)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for entry, content in ordered:
            info = tarfile.TarInfo(name=entry.path)
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            info.mtime = 0
            info.mode = entry.mode
            if entry.kind == "symlink":
                if content:
                    raise ArchivePolicyError("symlink members carry no content")
                info.type = tarfile.SYMTYPE
                info.size = 0
                info.linkname = entry.link_target or ""
                archive.addfile(info)
            else:
                if len(content) != entry.size:
                    raise ArchivePolicyError("archive entry size does not match its content")
                info.type = tarfile.REGTYPE
                info.size = entry.size
                archive.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def validate_tar_members(
    members: Iterable[tarfile.TarInfo],
    *,
    max_entries: int,
    max_entry_bytes: int,
    max_total_bytes: int,
) -> tuple[str, ...]:
    """Validate tar members before extraction; return their normalized paths.

    Rejects absolute or traversing paths, backslashes, duplicates, hardlinks,
    devices, FIFOs, sockets, unsafe symlinks, oversize entries, and oversize
    totals. Directory members are accepted only with a safe path; submodules
    cannot be represented in this format and therefore never validate.
    """

    seen: set[str] = set()
    paths: list[str] = []
    total = 0
    for member in members:
        if len(paths) >= max_entries:
            raise ArchivePolicyError("archive exceeds the entry-count bound")
        if member.type not in _ALLOWED_MEMBER_TYPES:
            raise ArchivePolicyError("archive contains an unsupported member type")
        raw_name = member.name
        if member.isdir():
            raw_name = raw_name.rstrip("/")
            if raw_name in {"", "."}:
                raise ArchivePolicyError("archive contains an unsafe directory member")
        name = normalize_archive_path(raw_name)
        if name in seen:
            raise ArchivePolicyError("archive contains a duplicate normalized path")
        seen.add(name)
        if member.issym():
            validate_symlink_target(name, member.linkname)
            if member.size != 0:
                raise ArchivePolicyError("symlink members carry no content")
        elif member.isdir():
            if member.size != 0:
                raise ArchivePolicyError("directory members carry no content")
        else:
            if member.size < 0:
                raise ArchivePolicyError("archive entry has a negative size")
            if member.size > max_entry_bytes:
                raise ArchivePolicyError("archive entry exceeds the per-entry byte bound")
            total += member.size
            if total > max_total_bytes:
                raise ArchivePolicyError("archive exceeds the total byte bound")
        paths.append(name)
    return tuple(paths)


def expansion_ratio_exceeded(
    compressed_bytes: int, expanded_bytes: int, bounds: ArchiveBounds
) -> bool:
    """Return whether an archive expands beyond the permitted ratio or absolute bounds."""

    if compressed_bytes < 0 or expanded_bytes < 0:
        raise ArchivePolicyError("byte counts must be non-negative")
    if compressed_bytes > bounds.max_compressed_bytes:
        return True
    if expanded_bytes > bounds.max_total_bytes:
        return True
    if compressed_bytes == 0:
        return expanded_bytes > 0
    return expanded_bytes > compressed_bytes * bounds.max_expansion_ratio


__all__ = [
    "ARCHIVE_FORMAT",
    "ARCHIVE_MEDIA_TYPE",
    "EXECUTABLE_MODE",
    "FILE_MODE",
    "MAX_PATH_BYTES",
    "PREFIXED_ARCHIVE_MEDIA_TYPE",
    "SYMLINK_MODE",
    "ArchiveBounds",
    "ArchiveEntry",
    "ArchivePolicyError",
    "build_deterministic_tar",
    "expansion_ratio_exceeded",
    "normalize_archive_path",
    "validate_entries",
    "validate_symlink_target",
    "validate_tar_members",
]
