"""Read-only local Git comparison adapter over immutable repository objects."""

from __future__ import annotations

import fnmatch
import os
import re
import subprocess
from collections.abc import Iterable, Sequence
from pathlib import Path, PurePosixPath

from speccircuit_core.graph import normalize_source_path
from speccircuit_core.models import ChangedFile, PRDiff, RevisionDiff, SourceFile

_IMMUTABLE_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_DEFAULT_SECRET_PATTERNS = (
    ".env",
    ".env.*",
    ".envrc",
    "**/.env",
    "**/.env.*",
    "**/.envrc",
    "**/.aws/**",
    "**/.ssh/**",
    "credentials.json",
    "credentials.yml",
    "credentials.yaml",
    "**/credentials.json",
    "**/credentials.yml",
    "**/credentials.yaml",
    "secrets.json",
    "secrets.yml",
    "secrets.yaml",
    "**/secrets.json",
    "**/secrets.yml",
    "**/secrets.yaml",
    "*.key",
    "*.pem",
    "*.p12",
    "*.pfx",
    "*.jks",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "**/*.key",
    "**/*.pem",
    "**/*.p12",
    "**/*.pfx",
    "**/*.jks",
    "**/.netrc",
    "**/.npmrc",
    "**/.pypirc",
    "**/id_rsa",
    "**/id_dsa",
    "**/id_ecdsa",
    "**/id_ed25519",
)
_STATUS_MAP = {
    "A": "added",
    "C": "copied",
    "D": "deleted",
    "M": "modified",
    "R": "renamed",
    "T": "modified",
}
_LANGUAGE_BY_SUFFIX = {
    ".js": "javascript",
    ".jsx": "jsx",
    ".ts": "typescript",
    ".tsx": "tsx",
}


class LocalGitError(RuntimeError):
    """A sanitized local Git policy, invocation, or object-read failure."""


def is_secret_prone_path(path: str, extra_patterns: Iterable[str] = ()) -> bool:
    """Return whether a normalized repository path is excluded from retrieval."""

    normalized = normalize_source_path(path)
    folded = normalized.casefold()
    patterns = (*_DEFAULT_SECRET_PATTERNS, *tuple(extra_patterns))
    return any(fnmatch.fnmatchcase(folded, pattern.casefold()) for pattern in patterns)


class LocalGitRepository:
    """Read one selected repository without checkout, ref mutation, or source writes."""

    def __init__(
        self,
        repository_root: Path | str,
        *,
        approved_roots: Iterable[Path | str] = (),
        denied_path_patterns: Iterable[str] = (),
        git_executable: str = "git",
    ) -> None:
        approved_input = tuple(approved_roots)
        if not approved_input:
            raise LocalGitError("local repository access is denied until a root is approved")
        try:
            selected = Path(repository_root).resolve(strict=True)
            approved = tuple(Path(root).resolve(strict=True) for root in approved_input)
        except (OSError, RuntimeError) as error:
            raise LocalGitError("a selected or approved local root is unavailable") from error
        if not selected.is_dir() or any(not root.is_dir() for root in approved):
            raise LocalGitError("selected and approved local roots must be directories")
        if not any(selected == root or selected.is_relative_to(root) for root in approved):
            raise LocalGitError("selected repository root is not approved")
        self._root = selected
        self._denied_path_patterns = tuple(denied_path_patterns)
        self._git_executable = git_executable
        top_level_output = self._run(("rev-parse", "--show-toplevel"), "root")
        top_level = Path(self._text(top_level_output)).resolve(strict=True)
        if top_level != selected:
            raise LocalGitError("selected path must be the Git repository root")

    @property
    def root(self) -> Path:
        return self._root

    def resolve_ref(self, ref: str) -> str:
        """Resolve one user-selected ref to a full immutable commit SHA."""

        if (
            not isinstance(ref, str)
            or not ref.strip()
            or "\x00" in ref
            or ref.startswith("-")
        ):
            raise LocalGitError("Git ref must be a non-empty non-option value")
        output = self._text(
            self._run(
                ("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"),
                "ref resolution",
            )
        )
        return self._sha(output, "resolved ref")

    def merge_base(self, base_sha: str, head_sha: str) -> str:
        base = self._sha(base_sha, "base revision")
        head = self._sha(head_sha, "head revision")
        return self._sha(
            self._text(self._run(("merge-base", base, head), "merge-base")),
            "merge-base result",
        )

    def diff(self, base_sha: str, head_sha: str) -> RevisionDiff:
        base = self._sha(base_sha, "base revision")
        head = self._sha(head_sha, "head revision")
        if base == head:
            raise LocalGitError("base and head revisions must be distinct")
        files = self._changed_files(base, head)
        pathspecs = tuple(
            dict.fromkeys(
                path
                for changed in files
                for path in (changed.old_path, changed.path)
                if path is not None
            )
        )
        text = ""
        if pathspecs:
            text = self._run(
                (
                    "diff",
                    "--no-ext-diff",
                    "--no-textconv",
                    "--find-renames",
                    "--find-copies",
                    "--unified=3",
                    base,
                    head,
                    "--",
                    *pathspecs,
                ),
                "diff",
            ).decode("utf-8", errors="strict")
        return RevisionDiff(
            base_revision=base,
            head_revision=head,
            diff=PRDiff(text=text, files=files),
        )

    def list_files(self, revision: str) -> tuple[str, ...]:
        sha = self._sha(revision, "revision")
        output = self._run(
            ("ls-tree", "-r", "--name-only", "-z", sha, "--"), "file listing"
        )
        paths: list[str] = []
        for raw in output.split(b"\x00"):
            if not raw:
                continue
            path = normalize_source_path(raw.decode("utf-8", errors="strict"))
            if not self._is_secret(path):
                paths.append(path)
        return tuple(sorted(paths))

    def read_file(self, revision: str, path: str) -> SourceFile:
        sha = self._sha(revision, "revision")
        normalized = normalize_source_path(path)
        if self._is_secret(normalized):
            raise LocalGitError("secret-prone repository paths are not readable")
        content = self._run(("cat-file", "blob", f"{sha}:{normalized}"), "blob read").decode(
            "utf-8", errors="strict"
        )
        return SourceFile(
            path=normalized,
            content=content,
            revision=sha,
            language=_LANGUAGE_BY_SUFFIX.get(PurePosixPath(normalized).suffix.casefold()),
        )

    def _changed_files(self, base: str, head: str) -> tuple[ChangedFile, ...]:
        output = self._run(
            (
                "diff",
                "--name-status",
                "-z",
                "--find-renames",
                "--find-copies",
                base,
                head,
                "--",
            ),
            "changed-file listing",
        )
        values = output.split(b"\x00")
        index = 0
        changed: list[ChangedFile] = []
        while index < len(values) and values[index]:
            status_text = values[index].decode("ascii", errors="strict")
            index += 1
            status = _STATUS_MAP.get(status_text[:1])
            if status is None:
                raise LocalGitError("local Git returned an unsupported file status")
            if status in {"renamed", "copied"}:
                if index + 1 >= len(values):
                    raise LocalGitError("local Git returned an incomplete rename entry")
                old_path = normalize_source_path(
                    values[index].decode("utf-8", errors="strict")
                )
                path = normalize_source_path(
                    values[index + 1].decode("utf-8", errors="strict")
                )
                index += 2
                if self._is_secret(old_path) or self._is_secret(path):
                    continue
                changed.append(ChangedFile(path=path, old_path=old_path, status=status))
            else:
                if index >= len(values):
                    raise LocalGitError("local Git returned an incomplete changed-file entry")
                path = normalize_source_path(values[index].decode("utf-8", errors="strict"))
                index += 1
                if not self._is_secret(path):
                    changed.append(ChangedFile(path=path, status=status))
        return tuple(changed)

    def _is_secret(self, path: str) -> bool:
        return is_secret_prone_path(path, self._denied_path_patterns)

    @staticmethod
    def _sha(value: str, label: str) -> str:
        if not isinstance(value, str) or _IMMUTABLE_SHA.fullmatch(value) is None:
            raise LocalGitError(f"{label} must be a lowercase full immutable SHA")
        return value

    @staticmethod
    def _text(value: bytes) -> str:
        return value.decode("utf-8", errors="strict").strip()

    def _run(self, arguments: Sequence[str], operation: str) -> bytes:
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
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise LocalGitError(f"local Git {operation} could not be executed") from error
        if result.returncode != 0:
            raise LocalGitError(f"local Git {operation} failed")
        return result.stdout


__all__ = [
    "LocalGitError",
    "LocalGitRepository",
    "is_secret_prone_path",
]
