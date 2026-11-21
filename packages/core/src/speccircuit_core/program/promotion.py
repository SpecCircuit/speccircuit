"""Explicit, actor-attributed promotion of a reviewed behavior into project history."""

from __future__ import annotations

from typing import Literal, get_args

from pydantic import Field

from .common import (
    MAX_EVIDENCE_REFS,
    PROGRAM_SCHEMA_VERSION,
    ActorRef,
    PointerKind,
    ProgramId,
    ProgramModel,
    Rationale,
    RunRef,
    Sha256,
)
from .revisions import EvidenceReference

PromotionSide = Literal["after", "before"]
SeedingStatus = Literal["seeded", "unseeded", "seeding_failed"]
SEEDING_STATUSES: tuple[SeedingStatus, ...] = get_args(SeedingStatus)
PromotionRefusal = Literal[
    "comparison_failed",
    "comparison_mismatch",
    "unknown_item",
    "side_absent",
    "unresolved_ambiguity",
    "access_lost",
    "unknown_attachment",
    "behavior_mismatch",
    "pointer_conflict",
    "writes_disabled",
    "repository_mismatch",
    "reconciliation_required",
    "unknown_project",
]
PROMOTION_REFUSALS: tuple[PromotionRefusal, ...] = get_args(PromotionRefusal)


class PromotionRequest(ProgramModel):
    schema_version: Literal[PROGRAM_SCHEMA_VERSION] = PROGRAM_SCHEMA_VERSION
    promotion_id: ProgramId
    project_id: ProgramId
    attachment_id: ProgramId
    run_id: RunRef
    comparison_content_sha: Sha256
    comparison_item_id: ProgramId
    side: PromotionSide = "after"
    target_pointer: PointerKind = "current"
    project_behavior_id: ProgramId | None = None
    actor: ActorRef
    rationale: Rationale | None = None


class PromotionRecord(ProgramModel):
    schema_version: Literal[PROGRAM_SCHEMA_VERSION] = PROGRAM_SCHEMA_VERSION
    promotion_id: ProgramId
    project_id: ProgramId
    attachment_id: ProgramId
    run_id: RunRef | None
    run_withdrawn: bool = Field(default=False, strict=True)
    comparison_content_sha: Sha256
    comparison_item_id: ProgramId
    comparison_status: Literal["complete", "partial"]
    side: PromotionSide
    target_pointer: PointerKind
    project_behavior_id: ProgramId
    behavior_revision: Sha256
    parent_revision: Sha256 | None
    # The analyzed identity before re-identification; recorded lineage for reconciliation.
    source_behavior_id: ProgramId
    source_behavior_revision: Sha256
    resolution_id: ProgramId | None = None
    created_behavior: bool = Field(strict=True)
    coverage_digest: Sha256 | None = None
    seeding: SeedingStatus = "unseeded"
    evidence_refs: tuple[EvidenceReference, ...] = Field(
        default_factory=tuple, max_length=MAX_EVIDENCE_REFS
    )
    actor: ActorRef
    rationale: Rationale | None = None


__all__ = [
    "PROMOTION_REFUSALS",
    "SEEDING_STATUSES",
    "PromotionRecord",
    "PromotionRefusal",
    "PromotionRequest",
    "PromotionSide",
    "SeedingStatus",
]
