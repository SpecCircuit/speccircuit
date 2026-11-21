"""Persistence and artifact ports for verification records.

Adapters implement these; the kernel and application only call them. Every body is
insert-once and hash-verified on load. Gate selection is the only mutable relation and it
is transactional: at most one decision is active per request and protected scope, an
identical repeat is idempotent, a different decision under the same scope fails closed,
and decisions produced by interrupted or cancelled attempts can never be selected.

Whole-run deletion semantics: ``delete_run`` on a store removes every run-attributable
row (requests, attempts, evidence, assessments, decisions, selections, change provenance)
and leaves the global policy activation audit untouched; the application-level
``RunDeletionService`` performs that deletion inside its own transaction and also removes
the run's artifact directory through ``VerificationArtifactRoot.delete_run``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Protocol, runtime_checkable

from pydantic import Field, field_validator

from speccircuit_core.execution import (
    ArtifactStore,
    ContractModel,
    ExecutionAttempt,
    Identifier,
    Sha256Hex,
    require_utc,
)

from .models import (
    CheckGateDecision,
    ClaimSupportAssessment,
    NormalizedEvidence,
    RunId,
    VerificationRequest,
)

AttemptStatus = Literal[
    "queued",
    "running",
    "completed",
    "cancelled",
    "infrastructure_error",
    "interrupted",
]
TerminalAttemptStatus = Literal["completed", "cancelled", "infrastructure_error"]
SelectionOutcome = Literal["selected", "already_selected"]
ProtectedResourceKind = Literal["profile", "policy"]


class GateSelectionConflict(RuntimeError):
    """A different gate decision is already active for the request and scope."""


class GateSelectionRejected(RuntimeError):
    """The decision cannot become active: unknown, wrong scope, or a non-completed attempt."""


class AttemptRecord(ContractModel):
    """Durable lifecycle state of one execution attempt."""

    attempt: ExecutionAttempt
    run_id: RunId
    status: AttemptStatus
    cancellation_requested: bool = False
    plan_digest: Sha256Hex
    failure_code: Identifier | None = None
    created_at: datetime
    updated_at: datetime

    @field_validator("created_at", "updated_at")
    @classmethod
    def validate_timestamps(cls, value: datetime) -> datetime:
        return require_utc(value)

    @property
    def attempt_id(self) -> str:
        return self.attempt.attempt_id

    @property
    def is_terminal(self) -> bool:
        return self.status in {"completed", "cancelled", "infrastructure_error", "interrupted"}


class ChangeProvenanceRecord(ContractModel):
    """Opaque, digest-bound behavior change provenance body stored beside a run."""

    provenance_id: Identifier
    run_id: RunId
    comparison_id: Identifier
    digest: Sha256Hex
    body_json: str = Field(min_length=2)


class PolicyActivationRecord(ContractModel):
    """Global audit row recording which protected resource version was active."""

    kind: ProtectedResourceKind
    resource_id: Identifier
    version: int = Field(ge=1, strict=True)
    digest: Sha256Hex
    actor: Identifier
    activated_at: datetime

    @field_validator("activated_at")
    @classmethod
    def validate_activated_at(cls, value: datetime) -> datetime:
        return require_utc(value)


class GateSelectionRecord(ContractModel):
    request_id: Identifier
    scope_key: str = Field(min_length=1, max_length=256)
    decision_id: Identifier
    run_id: RunId
    selected_at: datetime

    @field_validator("selected_at")
    @classmethod
    def validate_selected_at(cls, value: datetime) -> datetime:
        return require_utc(value)


@runtime_checkable
class VerificationStore(Protocol):
    """Insert-once verification persistence with transactional gate selection."""

    def save_request(self, run_id: str, request: VerificationRequest) -> None: ...

    def load_request(self, request_id: str) -> VerificationRequest | None: ...

    def list_requests(self, run_id: str) -> tuple[VerificationRequest, ...]: ...

    def create_attempt(
        self, run_id: str, attempt: ExecutionAttempt, *, plan_digest: str
    ) -> AttemptRecord: ...

    def load_attempt(self, attempt_id: str) -> AttemptRecord | None: ...

    def list_attempts(self, request_id: str) -> tuple[AttemptRecord, ...]: ...

    def mark_attempt_running(self, attempt_id: str) -> AttemptRecord: ...

    def request_attempt_cancellation(self, attempt_id: str) -> AttemptRecord:
        """Persist cancellation intent; callers signal the executor only afterwards."""
        ...

    def mark_attempt_terminal(
        self,
        attempt_id: str,
        status: TerminalAttemptStatus,
        *,
        failure_code: str | None = None,
    ) -> AttemptRecord: ...

    def reconcile_interrupted_attempts(self) -> tuple[str, ...]:
        """Flip every queued/running attempt to ``interrupted`` and return their IDs."""
        ...

    def save_evidence(self, run_id: str, evidence: NormalizedEvidence) -> None: ...

    def list_evidence(
        self, request_id: str, *, attempt_id: str | None = None
    ) -> tuple[NormalizedEvidence, ...]: ...

    def save_assessment(
        self, run_id: str, assessment: ClaimSupportAssessment, *, attempt_id: str
    ) -> None: ...

    def list_assessments(
        self, request_id: str, *, attempt_id: str | None = None
    ) -> tuple[ClaimSupportAssessment, ...]: ...

    def save_gate_decision(
        self, run_id: str, decision: CheckGateDecision, *, attempt_id: str
    ) -> None: ...

    def list_gate_decisions(
        self, request_id: str, *, attempt_id: str | None = None
    ) -> tuple[CheckGateDecision, ...]: ...

    def select_gate_decision(
        self, request_id: str, scope_key: str, decision_id: str
    ) -> SelectionOutcome: ...

    def selected_gate_decisions(self, request_id: str) -> tuple[CheckGateDecision, ...]: ...

    def list_gate_selections(self, request_id: str) -> tuple[GateSelectionRecord, ...]: ...

    def save_change_provenance(self, record: ChangeProvenanceRecord) -> None: ...

    def list_change_provenance(self, run_id: str) -> tuple[ChangeProvenanceRecord, ...]: ...

    def record_policy_activation(self, record: PolicyActivationRecord) -> None: ...

    def list_policy_activations(self) -> tuple[PolicyActivationRecord, ...]: ...

    def close(self) -> None: ...


@runtime_checkable
class VerificationArtifactRoot(ArtifactStore, Protocol):
    """Per-run content-addressed artifact storage that can drop a whole run."""

    @property
    def run_id(self) -> str: ...

    def delete_run(self, run_id: str) -> int: ...


__all__ = [
    "AttemptRecord",
    "AttemptStatus",
    "ChangeProvenanceRecord",
    "GateSelectionConflict",
    "GateSelectionRecord",
    "GateSelectionRejected",
    "PolicyActivationRecord",
    "ProtectedResourceKind",
    "SelectionOutcome",
    "TerminalAttemptStatus",
    "VerificationArtifactRoot",
    "VerificationStore",
]
