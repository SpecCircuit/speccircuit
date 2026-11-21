"""Immutable behavior revisions, evidence references, and movable pointers.

A revision is insert-once: its semantic identity is the existing ``BehaviorModel.revision``
digest and its stored body is digest-verified on load. Pointers move by compare-and-swap
on ``(expected revision, expected version)`` and every move appends history; nothing
here ever edits a revision.
"""

from __future__ import annotations

from typing import Annotated, Literal, get_args

from pydantic import Field, StringConstraints, model_validator

from ..behavior.models import BehaviorModel
from .common import (
    MAX_EVIDENCE_REFS,
    MAX_PARENTS,
    PROGRAM_SCHEMA_VERSION,
    ActorRef,
    GitRevision,
    PointerKind,
    ProgramId,
    ProgramModel,
    RunRef,
    Sha256,
    program_digest,
)

RevisionOrigin = Literal["promotion", "correction", "reconciliation", "migration_backfill"]
REVISION_ORIGINS: tuple[RevisionOrigin, ...] = get_args(RevisionOrigin)
EvidenceKind = Literal[
    "verification_evidence",
    "claim_assessment",
    "gate_decision",
    "change_provenance",
]
EVIDENCE_KINDS: tuple[EvidenceKind, ...] = get_args(EvidenceKind)
EvidenceAvailability = Literal["available", "withdrawn"]
PointerMoveReason = Literal["promotion", "transaction", "explicit", "resolution"]
POINTER_MOVE_REASONS: tuple[PointerMoveReason, ...] = get_args(PointerMoveReason)


class EvidenceReference(ProgramModel):
    """A pinned reference to one record; ``withdrawn`` keeps ID, digest, status."""

    kind: EvidenceKind
    record_id: ProgramId
    digest: Sha256
    status: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
    availability: EvidenceAvailability = "available"
    run_id: RunRef | None = None

    def withdrawn(self) -> EvidenceReference:
        return self.model_copy(update={"availability": "withdrawn", "run_id": None})


def compute_body_digest(body: BehaviorModel) -> str:
    """Digest of the complete stored body, annotations included (the revision excludes them)."""

    return program_digest(BehaviorModel.model_validate(body))


class BehaviorRevisionRecord(ProgramModel):
    schema_version: Literal[PROGRAM_SCHEMA_VERSION] = PROGRAM_SCHEMA_VERSION
    project_id: ProgramId
    project_behavior_id: ProgramId
    behavior_revision: Sha256
    parent_revisions: tuple[Sha256, ...] = Field(default_factory=tuple, max_length=MAX_PARENTS)
    origin: RevisionOrigin
    source_git_revision: GitRevision | None = None
    source_comparison_sha: Sha256 | None = None
    transaction_id: ProgramId | None = None
    promotion_id: ProgramId | None = None
    evidence_refs: tuple[EvidenceReference, ...] = Field(
        default_factory=tuple, max_length=MAX_EVIDENCE_REFS
    )
    actor: ActorRef | None = None
    exceptional: bool = Field(default=False, strict=True)
    body_digest: Sha256
    body: BehaviorModel

    @model_validator(mode="after")
    def validate_record(self) -> BehaviorRevisionRecord:
        if self.body.id != self.project_behavior_id:
            raise ValueError("revision body ID must equal the project behavior ID")
        if self.body.revision != self.behavior_revision:
            raise ValueError("behavior revision must equal the body's semantic revision")
        if compute_body_digest(self.body) != self.body_digest:
            raise ValueError("body digest does not match the recorded body")
        if len(set(self.parent_revisions)) != len(self.parent_revisions):
            raise ValueError("parent revisions must be distinct")
        if self.behavior_revision in self.parent_revisions:
            raise ValueError("a revision cannot be its own parent")
        if self.origin == "correction" and self.transaction_id is None:
            raise ValueError("a correction revision requires its transaction ID")
        if self.origin == "promotion" and self.promotion_id is None:
            raise ValueError("a promotion revision requires its promotion ID")
        if self.origin in {"promotion", "correction"} and self.actor is None:
            raise ValueError("promotion and correction revisions require an actor")
        return self


def make_revision_record(body: BehaviorModel, **fields: object) -> BehaviorRevisionRecord:
    """Build a record whose identity and body digest are derived from ``body``."""

    body = BehaviorModel.model_validate(body)
    return BehaviorRevisionRecord(
        project_behavior_id=body.id,
        behavior_revision=body.revision,
        body_digest=compute_body_digest(body),
        body=body,
        **fields,
    )


class BehaviorPointer(ProgramModel):
    project_id: ProgramId
    project_behavior_id: ProgramId
    kind: PointerKind
    revision: Sha256
    version: int = Field(ge=1, strict=True)


class PointerMove(ProgramModel):
    """One compare-and-swap pointer move; ``expected_version`` 0 creates the pointer."""

    project_id: ProgramId
    project_behavior_id: ProgramId
    kind: PointerKind
    expected_revision: Sha256 | None
    expected_version: int = Field(ge=0, strict=True)
    revision: Sha256
    reason: PointerMoveReason
    transaction_id: ProgramId | None = None
    promotion_id: ProgramId | None = None
    resolution_id: ProgramId | None = None
    actor: ActorRef | None = None

    @property
    def new_version(self) -> int:
        return self.expected_version + 1

    @model_validator(mode="after")
    def validate_move(self) -> PointerMove:
        if (self.expected_version == 0) != (self.expected_revision is None):
            raise ValueError("pointer creation has no expected revision; moves require one")
        required = {
            "promotion": self.promotion_id,
            "transaction": self.transaction_id,
            "resolution": self.resolution_id,
        }.get(self.reason, "explicit")
        if required is None:
            raise ValueError(f"{self.reason} pointer moves must reference their cause")
        if self.actor is None:
            # Every pointer move is a human action; nothing automatic moves a pointer.
            raise ValueError("pointer moves require an actor")
        return self


__all__ = [
    "EVIDENCE_KINDS",
    "POINTER_MOVE_REASONS",
    "REVISION_ORIGINS",
    "BehaviorPointer",
    "BehaviorRevisionRecord",
    "EvidenceAvailability",
    "EvidenceKind",
    "EvidenceReference",
    "PointerMove",
    "PointerMoveReason",
    "RevisionOrigin",
    "compute_body_digest",
    "make_revision_record",
]
