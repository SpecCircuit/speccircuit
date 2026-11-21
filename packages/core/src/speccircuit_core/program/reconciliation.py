"""Reconciliation of analyzed behaviors against persistent project history.

Exact ``projectBehaviorId`` matches and recorded lineage reconcile automatically. Every
heuristic candidate (rename, split, merge, collision, missing, new) stays ``ambiguous``
until a human records a typed resolution. A model may *propose* a candidate; such a
candidate is labelled advisory and can never resolve itself.
"""

from __future__ import annotations

from typing import Annotated, Literal, get_args

from pydantic import Field, model_validator

from .common import (
    MAX_CANDIDATES,
    PROGRAM_SCHEMA_VERSION,
    ActorRef,
    BoundedCodes,
    ProgramId,
    ProgramModel,
    Rationale,
    RunRef,
    Sha256,
    program_digest,
)

CandidateKind = Literal[
    "exact", "lineage", "rename", "split", "merge", "collision", "missing", "new"
]
CANDIDATE_KINDS: tuple[CandidateKind, ...] = get_args(CandidateKind)
AUTOMATIC_KINDS: frozenset[str] = frozenset({"exact", "lineage"})
HEURISTIC_KINDS: frozenset[str] = frozenset(CANDIDATE_KINDS) - AUTOMATIC_KINDS
CandidateStatus = Literal["reconciled", "ambiguous", "resolved", "dismissed"]
ResolutionDecision = Literal["accept_candidate", "treat_as_new", "retire", "dismiss"]
RESOLUTION_DECISIONS: tuple[ResolutionDecision, ...] = get_args(ResolutionDecision)

RationaleCode = Literal[
    "exact_behavior_id",
    "exact_step_ids",
    "lineage_promotion",
    "lineage_transaction",
    "title_similar",
    "title_identical",
    "structure_similar",
    "source_path_overlap",
    "symbol_overlap",
    "step_overlap_partial",
    "multiple_sources",
    "multiple_targets",
    "id_collision",
    "no_analyzed_match",
    "no_persistent_match",
    "outside_coverage",
    "model_proposed",
]
RATIONALE_CODES: tuple[RationaleCode, ...] = get_args(RationaleCode)


class PersistentSide(ProgramModel):
    project_behavior_id: ProgramId
    revision: Sha256


class AnalyzedSide(ProgramModel):
    comparison_item_id: ProgramId
    behavior_id: ProgramId
    revision: Sha256


class StepMatch(ProgramModel):
    persistent_step_id: ProgramId
    analyzed_step_id: ProgramId


class ReconciliationCandidate(ProgramModel):
    candidate_id: ProgramId
    kind: CandidateKind
    status: CandidateStatus
    persistent: tuple[PersistentSide, ...] = Field(default_factory=tuple, max_length=16)
    analyzed: tuple[AnalyzedSide, ...] = Field(default_factory=tuple, max_length=16)
    step_matches: tuple[StepMatch, ...] = Field(default_factory=tuple, max_length=1_000)
    rationale_codes: tuple[RationaleCode, ...] = Field(min_length=1, max_length=16)
    confidence: int = Field(ge=0, le=100, strict=True)
    advisory: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def validate_candidate(self) -> ReconciliationCandidate:
        if self.kind in AUTOMATIC_KINDS:
            if self.advisory:
                raise ValueError("an advisory proposal cannot be an automatic match")
            if self.status != "reconciled":
                raise ValueError("exact and lineage candidates are reconciled automatically")
            if len(self.persistent) != 1 or len(self.analyzed) != 1:
                raise ValueError("automatic matches pair exactly one behavior on each side")
        elif self.status == "reconciled":
            raise ValueError("heuristic candidates are never reconciled automatically")
        if self.kind == "missing" and (self.analyzed or len(self.persistent) != 1):
            raise ValueError("a missing candidate names one persistent behavior only")
        if self.kind == "new" and (self.persistent or len(self.analyzed) != 1):
            raise ValueError("a new candidate names one analyzed behavior only")
        if self.kind == "split" and (len(self.persistent) != 1 or len(self.analyzed) < 2):
            raise ValueError("a split maps one persistent behavior to several analyzed ones")
        if self.kind == "merge" and (len(self.persistent) < 2 or len(self.analyzed) != 1):
            raise ValueError("a merge maps several persistent behaviors to one analyzed one")
        if self.kind in {"rename", "collision"} and (
            len(self.persistent) != 1 or len(self.analyzed) != 1
        ):
            raise ValueError(f"a {self.kind} pairs one behavior on each side")
        if self.advisory and "model_proposed" not in self.rationale_codes:
            raise ValueError("advisory candidates carry the model_proposed rationale")
        return self


class ReconciliationRun(ProgramModel):
    schema_version: Literal[PROGRAM_SCHEMA_VERSION] = PROGRAM_SCHEMA_VERSION
    reconciliation_id: ProgramId
    project_id: ProgramId
    attachment_id: ProgramId
    run_id: RunRef | None = None
    comparison_content_sha: Sha256
    coverage_digest: Sha256 | None = None
    candidates: tuple[ReconciliationCandidate, ...] = Field(max_length=MAX_CANDIDATES)
    candidate_set_digest: Sha256

    @model_validator(mode="after")
    def validate_run(self) -> ReconciliationRun:
        ids = [candidate.candidate_id for candidate in self.candidates]
        if len(ids) != len(set(ids)):
            raise ValueError("candidate IDs must be unique within a reconciliation")
        if compute_candidate_set_digest(self.candidates) != self.candidate_set_digest:
            raise ValueError("candidate set digest does not match the candidates")
        return self

    @property
    def open_ambiguity(self) -> tuple[ReconciliationCandidate, ...]:
        return tuple(c for c in self.candidates if c.status == "ambiguous")


def compute_candidate_set_digest(candidates: tuple[ReconciliationCandidate, ...]) -> str:
    """Digest over the candidate set's matching content, independent of resolution state."""

    return program_digest(
        [
            candidate.model_dump(mode="json", by_alias=True, exclude={"status"})
            for candidate in candidates
        ]
    )


class AmbiguityResolution(ProgramModel):
    schema_version: Literal[PROGRAM_SCHEMA_VERSION] = PROGRAM_SCHEMA_VERSION
    resolution_id: ProgramId
    reconciliation_id: ProgramId
    candidate_id: ProgramId
    decision: ResolutionDecision
    actor: ActorRef
    rationale: Annotated[Rationale, Field()] | None = None
    rationale_codes: BoundedCodes = ()
    transaction_id: ProgramId | None = None
    promotion_id: ProgramId | None = None


__all__ = [
    "AUTOMATIC_KINDS",
    "CANDIDATE_KINDS",
    "HEURISTIC_KINDS",
    "RATIONALE_CODES",
    "RESOLUTION_DECISIONS",
    "AmbiguityResolution",
    "AnalyzedSide",
    "CandidateKind",
    "CandidateStatus",
    "PersistentSide",
    "RationaleCode",
    "ReconciliationCandidate",
    "ReconciliationRun",
    "ResolutionDecision",
    "StepMatch",
    "compute_candidate_set_digest",
]
