"""Product-computed three-way semantic comparisons.

The identity of a comparison is ``digest(leftRevision, rightRevision, comparisonKind,
diffAlgorithmVersion)``. Coverage, ambiguity, and evidence references travel beside
the diff and never enter that identity.
"""

from __future__ import annotations

from typing import Literal, get_args

from pydantic import Field, model_validator

from ..behavior.diff import SemanticDiff
from ..behavior.drakon import DRAKON_TEXT_FORMAT_VERSION
from .common import (
    MAX_CANDIDATES,
    MAX_EVIDENCE_REFS,
    PROGRAM_SCHEMA_VERSION,
    ProgramId,
    ProgramModel,
    Sha256,
    program_digest,
)
from .revisions import EvidenceReference

ComparisonKind = Literal["source_vs_current", "current_vs_desired", "source_vs_desired"]
COMPARISON_KINDS: tuple[ComparisonKind, ...] = get_args(ComparisonKind)
DIFF_ALGORITHM_VERSION = f"diff_behavior_v1+{DRAKON_TEXT_FORMAT_VERSION}"


def compute_semantic_comparison_id(
    left_revision: str | None,
    right_revision: str | None,
    kind: str,
    diff_algorithm_version: str = DIFF_ALGORITHM_VERSION,
) -> str:
    digest = program_digest(
        {
            "leftRevision": left_revision,
            "rightRevision": right_revision,
            "comparisonKind": kind,
            "diffAlgorithmVersion": diff_algorithm_version,
        }
    )
    return f"cmp_{digest[:32]}"


class SemanticComparison(ProgramModel):
    schema_version: Literal[PROGRAM_SCHEMA_VERSION] = PROGRAM_SCHEMA_VERSION
    comparison_id: ProgramId
    project_id: ProgramId
    project_behavior_id: ProgramId
    kind: ComparisonKind
    left_revision: Sha256 | None
    right_revision: Sha256 | None
    diff_algorithm_version: Literal[DIFF_ALGORITHM_VERSION] = DIFF_ALGORITHM_VERSION
    diff: SemanticDiff
    coverage_digest: Sha256 | None = None
    ambiguity_candidate_ids: tuple[ProgramId, ...] = Field(
        default_factory=tuple, max_length=MAX_CANDIDATES
    )
    evidence_refs: tuple[EvidenceReference, ...] = Field(
        default_factory=tuple, max_length=MAX_EVIDENCE_REFS
    )

    @model_validator(mode="after")
    def validate_comparison(self) -> SemanticComparison:
        if self.left_revision is None and self.right_revision is None:
            raise ValueError("a comparison needs at least one revision")
        expected = compute_semantic_comparison_id(
            self.left_revision, self.right_revision, self.kind, self.diff_algorithm_version
        )
        if self.comparison_id != expected:
            raise ValueError("comparison ID does not match its revisions and kind")
        if self.diff.base_revision != self.left_revision:
            raise ValueError("diff base must be the left revision")
        if self.diff.target_revision != self.right_revision:
            raise ValueError("diff target must be the right revision")
        if self.diff.behavior_id != self.project_behavior_id:
            raise ValueError("diff behavior must be the project behavior")
        return self

    @property
    def has_ambiguity(self) -> bool:
        return bool(self.ambiguity_candidate_ids)


__all__ = [
    "COMPARISON_KINDS",
    "DIFF_ALGORITHM_VERSION",
    "ComparisonKind",
    "SemanticComparison",
    "compute_semantic_comparison_id",
]
