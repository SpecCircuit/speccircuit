"""Bounded full-text search over one immutable repository revision.

Graph tools only see symbols the indexer recognized, so a value handed between files as
data (an icon name rewritten in JSX and switched on elsewhere, a route string, a
translation key) has no edge to follow. This index lets the reviewer and the snapshot
collector find such readers by text. It is built from the provider's revision archive in
memory: only regular, UTF-8, size-bounded members are kept, and nothing is extracted to
disk.
"""

from __future__ import annotations

import fnmatch
import io
import re
import tarfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Protocol

# Generated, vendored, or build output: searching it returns noise, never a reader.
DEFAULT_SKIPPED_DIRECTORIES = frozenset(
    {".git", "node_modules", "dist", "build", "coverage", ".next", "__pycache__", ".venv"}
)
DEFAULT_MAX_FILE_BYTES = 512 * 1024
DEFAULT_MAX_TOTAL_BYTES = 512 * 1024 * 1024
MAX_PATTERN_CHARS = 200
MAX_SEARCH_RESULTS = 100
_MAX_LINE_CHARS = 240


@dataclass(frozen=True, slots=True)
class SearchMatch:
    path: str
    line: int
    text: str


@dataclass(frozen=True, slots=True)
class SearchResult:
    matches: tuple[SearchMatch, ...]
    files_with_matches: int
    truncated: bool


class RepositorySearch(Protocol):
    """Read and search one revision's text files."""

    @property
    def revision(self) -> str: ...

    def paths(self) -> tuple[str, ...]: ...

    def read(self, path: str) -> str | None: ...

    def search(
        self,
        pattern: str,
        *,
        regex: bool = False,
        path_glob: str | None = None,
        limit: int = 50,
    ) -> SearchResult: ...


def _skipped(path: str, skipped: frozenset[str]) -> bool:
    return any(part in skipped for part in PurePosixPath(path).parts[:-1])


def _member_path(name: str, strip_top_level: bool) -> str | None:
    parts = [part for part in PurePosixPath(name).parts if part not in {"", "."}]
    if strip_top_level:
        parts = parts[1:]
    if not parts or any(part == ".." for part in parts) or name.startswith("/"):
        return None
    return "/".join(parts)


@dataclass(frozen=True, slots=True)
class InMemoryRepositorySearch:
    """A revision's text files held in memory; ``files`` maps path to content."""

    revision: str
    files: Mapping[str, str]
    omitted: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def from_tar(
        cls,
        archive: bytes,
        *,
        revision: str,
        strip_top_level: bool = False,
        max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
        max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
        skipped_directories: Iterable[str] = DEFAULT_SKIPPED_DIRECTORIES,
    ) -> InMemoryRepositorySearch:
        """Read regular UTF-8 members, skipping binaries, large files, and build output.

        ``strip_top_level`` drops the single generated directory a provider tarball
        wraps every member in. Omitted paths are kept with their reason (``binary``,
        ``limit``, ``skipped``) so a miss can be told apart from an absent file.
        """

        if max_file_bytes < 1 or max_total_bytes < 1:
            raise ValueError("search bounds must be positive")
        skipped = frozenset(skipped_directories)
        files: dict[str, str] = {}
        omitted: dict[str, str] = {}
        total = 0
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:*") as tar:
            for member in tar:
                if not member.isreg():
                    continue
                path = _member_path(member.name, strip_top_level)
                if path is None:
                    continue
                if _skipped(path, skipped):
                    omitted[path] = "skipped"
                    continue
                if member.size > max_file_bytes or total + member.size > max_total_bytes:
                    omitted[path] = "limit"
                    continue
                handle = tar.extractfile(member)
                if handle is None:
                    continue
                raw = handle.read(max_file_bytes + 1)
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    omitted[path] = "binary"
                    continue
                if "\x00" in text:
                    omitted[path] = "binary"
                    continue
                files[path] = text
                total += len(raw)
        return cls(revision=revision, files=dict(sorted(files.items())), omitted=omitted)

    def paths(self) -> tuple[str, ...]:
        return tuple(self.files)

    def read(self, path: str) -> str | None:
        return self.files.get(path)

    def search(
        self,
        pattern: str,
        *,
        regex: bool = False,
        path_glob: str | None = None,
        limit: int = 50,
    ) -> SearchResult:
        """Return matching lines in path order, at most ``limit`` (and 100) of them."""

        if not pattern or len(pattern) > MAX_PATTERN_CHARS:
            raise ValueError(f"pattern must be 1 to {MAX_PATTERN_CHARS} characters")
        if limit < 1:
            raise ValueError("limit must be positive")
        limit = min(limit, MAX_SEARCH_RESULTS)
        try:
            compiled = re.compile(pattern if regex else re.escape(pattern))
        except re.error as error:
            raise ValueError(f"invalid regular expression: {error}") from None
        matches: list[SearchMatch] = []
        files_with_matches = 0
        truncated = False
        for path, content in self.files.items():
            if path_glob and not fnmatch.fnmatchcase(path, path_glob):
                continue
            if compiled.search(content) is None:
                continue
            files_with_matches += 1
            for number, line in enumerate(content.splitlines(), start=1):
                if compiled.search(line) is None:
                    continue
                if len(matches) >= limit:
                    truncated = True
                    break
                matches.append(SearchMatch(path, number, line.strip()[:_MAX_LINE_CHARS]))
        return SearchResult(tuple(matches), files_with_matches, truncated)
