"""Snapshot coverage and typed changed scope for one analyzed revision pair.

Every requested path is either collected or omitted with a reason code; nothing is
dropped silently. Coverage is deterministic for identical inputs and carries a digest so
comparisons, reconciliation, the UI, and publication can cite exactly what was seen.
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Annotated, Literal, get_args

from pydantic import Field, StringConstraints, field_validator, model_validator

from .common import MAX_COVERAGE_PATHS, PROGRAM_SCHEMA_VERSION, ProgramModel, Sha256, program_digest

OmissionReason = Literal[
    "limit",
    "unsupported_language",
    "binary",
    "read_error",
    "secret_filtered",
    "provider_truncated",
]
OMISSION_REASONS: tuple[OmissionReason, ...] = get_args(OmissionReason)
ChangeKind = Literal["added", "modified", "deleted", "renamed", "copied", "mode_changed"]

RepoPath = Annotated[str, StringConstraints(min_length=1, max_length=1_024)]


def _validate_path(value: str) -> str:
    if "\\" in value or value.startswith("/") or "\x00" in value:
        raise ValueError("coverage paths must be repository-relative POSIX paths")
    parts = PurePosixPath(value).parts
    if any(part in {".", ".."} for part in parts) or str(PurePosixPath(value)) != value:
        raise ValueError("coverage paths must be normalized without dot segments")
    return value


class OmittedPath(ProgramModel):
    path: RepoPath
    reason: OmissionReason

    @field_validator("path")
    @classmethod
    def validate_path(cls, value: str) -> str:
        return _validate_path(value)


class ChangedFile(ProgramModel):
    path: RepoPath
    previous_path: RepoPath | None = None
    change: ChangeKind
    additions: int = Field(ge=0, strict=True)
    deletions: int = Field(ge=0, strict=True)
    binary: bool = Field(default=False, strict=True)

    @field_validator("path", "previous_path")
    @classmethod
    def validate_paths(cls, value: str | None) -> str | None:
        return value if value is None else _validate_path(value)


class ChangedScope(ProgramModel):
    """per-file add/delete counts for the reviewed change."""

    files: tuple[ChangedFile, ...] = Field(default_factory=tuple, max_length=MAX_COVERAGE_PATHS)
    total_additions: int = Field(ge=0, strict=True)
    total_deletions: int = Field(ge=0, strict=True)
    truncated: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def validate_totals(self) -> ChangedScope:
        if not self.truncated and (
            sum(item.additions for item in self.files) != self.total_additions
            or sum(item.deletions for item in self.files) != self.total_deletions
        ):
            raise ValueError("changed-scope totals must equal the per-file counts")
        paths = [item.path for item in self.files]
        if paths != sorted(set(paths)):
            raise ValueError("changed files must be unique and sorted by path")
        return self


class ReverseEdgeCoverage(ProgramModel):
    """How many changed symbols had their in-snapshot callers resolved."""

    changed_symbols: int = Field(ge=0, strict=True)
    symbols_with_resolved_callers: int = Field(ge=0, strict=True)
    caller_edges: int = Field(ge=0, strict=True)

    @model_validator(mode="after")
    def validate_counts(self) -> ReverseEdgeCoverage:
        if self.symbols_with_resolved_callers > self.changed_symbols:
            raise ValueError("resolved symbols cannot exceed changed symbols")
        return self


class SnapshotCoverage(ProgramModel):
    schema_version: Literal[PROGRAM_SCHEMA_VERSION] = PROGRAM_SCHEMA_VERSION
    requested_paths: int = Field(ge=0, strict=True)
    collected_paths: tuple[RepoPath, ...] = Field(
        default_factory=tuple, max_length=MAX_COVERAGE_PATHS
    )
    omitted_paths: tuple[OmittedPath, ...] = Field(
        default_factory=tuple, max_length=MAX_COVERAGE_PATHS
    )
    unsupported_languages: tuple[Annotated[str, StringConstraints(max_length=64)], ...] = Field(
        default_factory=tuple, max_length=64
    )
    unresolved_imports: int = Field(default=0, ge=0, strict=True)
    unresolved_import_samples: tuple[Annotated[str, StringConstraints(max_length=256)], ...] = (
        Field(default_factory=tuple, max_length=50)
    )
    reverse_edges: ReverseEdgeCoverage | None = None
    file_limit_reached: bool = Field(default=False, strict=True)
    provider_tree_truncated: bool = Field(default=False, strict=True)
    provider_compare_truncated: bool = Field(default=False, strict=True)
    changed_scope: ChangedScope | None = None

    @model_validator(mode="after")
    def validate_coverage(self) -> SnapshotCoverage:
        for path in self.collected_paths:
            _validate_path(path)
        if list(self.collected_paths) != sorted(set(self.collected_paths)):
            raise ValueError("collected paths must be unique and sorted")
        omitted = [item.path for item in self.omitted_paths]
        if omitted != sorted(set(omitted)):
            raise ValueError("omitted paths must be unique and sorted")
        if set(omitted) & set(self.collected_paths):
            raise ValueError("a path cannot be both collected and omitted")
        if len(self.collected_paths) + len(self.omitted_paths) != self.requested_paths:
            raise ValueError("every requested path must be collected or omitted")
        if list(self.unsupported_languages) != sorted(set(self.unsupported_languages)):
            raise ValueError("unsupported languages must be unique and sorted")
        return self

    @property
    def partial(self) -> bool:
        """True whenever anything was omitted, truncated, or left unresolved."""

        return bool(
            self.omitted_paths
            or self.file_limit_reached
            or self.provider_tree_truncated
            or self.provider_compare_truncated
            or self.unresolved_imports
            or (self.changed_scope is not None and self.changed_scope.truncated)
        )

    @property
    def digest(self) -> str:
        return compute_coverage_digest(self)


def compute_coverage_digest(coverage: SnapshotCoverage) -> str:
    return program_digest(SnapshotCoverage.model_validate(coverage))


CoverageDigest = Sha256

__all__ = [
    "OMISSION_REASONS",
    "ChangeKind",
    "ChangedFile",
    "ChangedScope",
    "CoverageDigest",
    "OmissionReason",
    "OmittedPath",
    "ReverseEdgeCoverage",
    "SnapshotCoverage",
    "compute_coverage_digest",
]
