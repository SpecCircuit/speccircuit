"""Ports the persistent-program services call; adapters implement them.

Store semantics every implementation must honour (the shared store contract tests check
them against each implementation):

* revisions, transactions, comparisons, promotions, reconciliations, and resolutions are
  insert-once: an identical repeat is a no-op, a different body under the same identity
  raises ``InsertConflictError``;
* every body is digest-verified on load and tampering raises ``IntegrityViolation``;
* pointer moves are compare-and-swap on ``(expected revision, expected version)``; a lost
  race raises ``PointerConflictError`` and appends nothing;
* ``transaction()`` makes every write inside it, including project events, one atomic
  unit: an exception leaves no partial state;
* evidence pinned by a promotion survives run cleanup and turns ``withdrawn`` (keeping ID,
  digest, and status) only through ``withdraw_run_evidence``.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import Literal, Protocol, runtime_checkable

from speccircuit_core.behavior import BehaviorComparison, BehaviorModel
from speccircuit_core.program import (
    AccessStatus,
    AmbiguityResolution,
    BehaviorCommandTransaction,
    BehaviorPointer,
    BehaviorRevisionRecord,
    EvidenceReference,
    PointerKind,
    PointerMove,
    ProjectBehaviorRef,
    ProjectEvent,
    ProjectEventType,
    ProjectRef,
    PromotionRecord,
    ProviderObjectRef,
    PublicationAttempt,
    PublicationPayload,
    PublicationRecord,
    PublicationTarget,
    ReconciliationRun,
    RepositoryAttachment,
    RepositoryIdentity,
    SeedingStatus,
    SemanticComparison,
    SnapshotCoverage,
    TransactionOutcome,
)
from speccircuit_core.program.events import PayloadValue


class ProgramStoreError(RuntimeError):
    """Base class for typed program persistence failures."""


class InsertConflictError(ProgramStoreError):
    """A different body already exists under an insert-once identity."""


class IntegrityViolation(ProgramStoreError):
    """A stored body or event failed digest or chain verification on load."""


class PointerConflictError(ProgramStoreError):
    """The pointer was not at the expected revision and version."""


class NotFoundError(ProgramStoreError, LookupError):
    """A referenced project, attachment, behavior, or record does not exist."""


@dataclass(frozen=True, slots=True)
class ReviewedComparison:
    """One run's persisted behavior comparison as the program sees it.

    ``repository`` is the identity the run resolved (provider kind, host, repository key);
    promotion refuses when it differs from the target attachment. ``seeding`` maps item
    IDs to their identity-seeding status.
    """

    run_id: str
    comparison: BehaviorComparison
    content_sha: str
    repository: RepositoryIdentity
    coverage: SnapshotCoverage | None = None
    seeding: Mapping[str, SeedingStatus] = field(default_factory=dict)
    # The PR the run reviewed; ``None`` for local reviews, which can never be published.
    pull_request: int | None = None


@runtime_checkable
class ReviewedComparisonSource(Protocol):
    def load(self, run_id: str, content_sha: str) -> ReviewedComparison | None: ...


@runtime_checkable
class EvidenceSource(Protocol):
    """Records (evidence, assessments, gate decisions) relevant to one item."""

    def evidence_for_item(
        self, run_id: str, content_sha: str, item_id: str
    ) -> tuple[EvidenceReference, ...]: ...


@runtime_checkable
class AdvisoryCandidateSource(Protocol):
    """Optional model-assisted reconciliation proposals; always advisory, never applied."""

    def propose(
        self, persistent: tuple[BehaviorModel, ...], analyzed: tuple[BehaviorModel, ...]
    ) -> tuple[tuple[str, str, int], ...]: ...


class PublicationProviderError(ProgramStoreError):
    """A provider refused or failed a publication call; ``category`` is sanitized."""

    def __init__(self, category: str, message: str | None = None) -> None:
        super().__init__(message or category)
        self.category = category


@dataclass(frozen=True, slots=True)
class ProtectedGateSummary:
    """The layers for one run, kept separate for publication.

    ``mode`` and ``repository_allowlisted`` decide whether a protected-requirements status
    may be published at all; ``publication_scope`` says whether the active decision covers
    publication. ``rationale_codes`` are the typed codes of that decision; publication reads
    them to tell an ``inconclusive`` gate that required nothing from one whose required
    evidence is missing. Check statuses, claim support, and the scoped gate stay distinct
    layers; the human review decision is never recorded by the product.
    """

    mode: Literal["disabled", "shadow", "blocking"]
    repository_allowlisted: bool
    publication_scope: bool
    gate_status: str | None = None
    decision_id: str | None = None
    decision_digest: str | None = None
    rationale_codes: tuple[str, ...] = ()
    check_status_counts: Mapping[str, int] = field(default_factory=dict)
    claim_support_counts: Mapping[str, int] = field(default_factory=dict)


@runtime_checkable
class ProtectedGateSource(Protocol):
    def summary(self, run_id: str) -> ProtectedGateSummary | None: ...


@runtime_checkable
class PublisherResolver(Protocol):
    """Maps an attachment's *publish* grant to a provider port, or ``None``.

    Implementations must never fall back to the read credential: no publish grant means
    no port, so publication is impossible with only a read grant.
    """

    def for_attachment(self, attachment: RepositoryAttachment) -> PublicationPort | None: ...


@dataclass(frozen=True, slots=True)
class StoredTransaction:
    transaction: BehaviorCommandTransaction
    digest: str
    outcome: TransactionOutcome


@runtime_checkable
class ProgramEventSink(Protocol):
    def append_event(
        self, project_id: str, event_type: ProjectEventType, payload: dict[str, PayloadValue]
    ) -> ProjectEvent: ...

    def list_events(self, project_id: str) -> tuple[ProjectEvent, ...]: ...


@runtime_checkable
class ProgramStore(ProgramEventSink, Protocol):
    def transaction(self) -> AbstractContextManager[None]: ...

    # Projects and attachments
    def create_project(self, project: ProjectRef) -> None: ...
    def get_project(self, project_id: str) -> ProjectRef | None: ...
    def list_projects(self) -> tuple[ProjectRef, ...]: ...
    def add_attachment(self, attachment: RepositoryAttachment) -> None: ...
    def get_attachment(self, attachment_id: str) -> RepositoryAttachment | None: ...
    def list_attachments(self, project_id: str) -> tuple[RepositoryAttachment, ...]: ...
    def set_attachment_access(
        self, attachment_id: str, status: AccessStatus
    ) -> RepositoryAttachment: ...
    def set_attachment_publication(
        self, attachment_id: str, *, enabled: bool, publish_grant_ref: str | None
    ) -> RepositoryAttachment: ...

    # Behaviors and revisions
    def ensure_behavior(self, behavior: ProjectBehaviorRef) -> bool: ...
    def get_behavior(self, project_id: str, behavior_id: str) -> ProjectBehaviorRef | None: ...
    def list_behaviors(self, project_id: str) -> tuple[ProjectBehaviorRef, ...]: ...
    def set_behavior_retired(self, project_id: str, behavior_id: str, retired: bool) -> None: ...
    def insert_revision(self, record: BehaviorRevisionRecord) -> bool: ...
    def get_revision(
        self, project_id: str, behavior_id: str, revision: str
    ) -> BehaviorRevisionRecord | None: ...
    def list_revisions(
        self, project_id: str, behavior_id: str
    ) -> tuple[BehaviorRevisionRecord, ...]: ...

    # Pointers
    def get_pointer(
        self, project_id: str, behavior_id: str, kind: PointerKind
    ) -> BehaviorPointer | None: ...
    def move_pointer(self, move: PointerMove) -> BehaviorPointer: ...
    def pointer_history(self, project_id: str, behavior_id: str) -> tuple[PointerMove, ...]: ...

    # Transactions and promotions
    def get_transaction(self, project_id: str, transaction_id: str) -> StoredTransaction | None: ...
    def record_transaction(
        self, transaction: BehaviorCommandTransaction, outcome: TransactionOutcome
    ) -> None: ...
    def list_transactions(
        self, project_id: str, behavior_id: str
    ) -> tuple[StoredTransaction, ...]: ...
    def record_promotion(self, record: PromotionRecord) -> None: ...
    def get_promotion(self, project_id: str, promotion_id: str) -> PromotionRecord | None: ...
    def list_promotions(
        self, project_id: str, behavior_id: str | None = None
    ) -> tuple[PromotionRecord, ...]: ...
    def withdraw_run_evidence(self, run_id: str) -> int: ...

    # Reconciliation
    def record_reconciliation(self, run: ReconciliationRun) -> None: ...
    def get_reconciliation(
        self, project_id: str, reconciliation_id: str
    ) -> ReconciliationRun | None: ...
    def list_reconciliations(self, project_id: str) -> tuple[ReconciliationRun, ...]: ...
    def record_resolution(self, resolution: AmbiguityResolution) -> None: ...
    def list_resolutions(
        self, project_id: str, reconciliation_id: str | None = None
    ) -> tuple[AmbiguityResolution, ...]: ...

    # Comparisons and coverage
    def put_comparison(self, comparison: SemanticComparison) -> None: ...
    def get_comparison(self, project_id: str, comparison_id: str) -> SemanticComparison | None: ...
    def put_coverage(self, run_id: str, coverage: SnapshotCoverage) -> str: ...
    def get_coverage(self, digest: str) -> SnapshotCoverage | None: ...

    # Publication
    def get_publication(self, idempotency_key: str) -> PublicationRecord | None: ...
    def save_publication(self, record: PublicationRecord) -> None: ...
    def list_publications(
        self, project_id: str, target_id: str | None = None
    ) -> tuple[PublicationRecord, ...]: ...
    def record_attempt(self, attempt: PublicationAttempt) -> None: ...
    def list_attempts(self, idempotency_key: str) -> tuple[PublicationAttempt, ...]: ...


@runtime_checkable
class PublicationPort(Protocol):
    """Provider-native, idempotent output for one repository attachment.

    Implementations locate their own objects by a hidden marker or external ID derived
    from the idempotency key, so a retry after an accepted-but-unrecorded write updates the
    existing object instead of creating a duplicate.
    """

    def upsert_comment(
        self, target: PublicationTarget, marker: str, payload: PublicationPayload
    ) -> ProviderObjectRef: ...

    def upsert_report(
        self, target: PublicationTarget, external_id: str, payload: PublicationPayload
    ) -> ProviderObjectRef: ...

    def list_owned_objects(self, target: PublicationTarget) -> tuple[ProviderObjectRef, ...]: ...

    def mark_superseded(
        self, target: PublicationTarget, obj: ProviderObjectRef, successor_marker: str
    ) -> None: ...

    def current_head(self, target: PublicationTarget) -> str: ...


__all__ = [
    "AdvisoryCandidateSource",
    "EvidenceSource",
    "InsertConflictError",
    "IntegrityViolation",
    "NotFoundError",
    "PointerConflictError",
    "ProgramEventSink",
    "ProtectedGateSource",
    "ProtectedGateSummary",
    "PublicationProviderError",
    "PublisherResolver",
    "ProgramStore",
    "ProgramStoreError",
    "PublicationPort",
    "ReviewedComparison",
    "ReviewedComparisonSource",
    "StoredTransaction",
]
