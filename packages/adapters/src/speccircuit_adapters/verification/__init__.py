"""Verification persistence adapters: SQLite records and a local artifact root."""

from speccircuit_verification.events import (
    SAFE_PAYLOAD_KEYS,
    attempt_started_payload,
    cancellation_completed_payload,
    cancellation_requested_payload,
    claim_assessed_payload,
    evidence_recorded_payload,
    gate_decided_payload,
    gate_selected_payload,
    policy_activated_payload,
    verification_requested_payload,
    workspace_destroyed_payload,
)

from .artifact_root import (
    DEFAULT_MAX_ARTIFACT_BYTES,
    DEFAULT_MAX_RUN_ARTIFACTS,
    DEFAULT_MAX_RUN_BYTES,
    ArtifactBoundError,
    ArtifactRootError,
    LocalArtifactRoot,
)
from .sqlite_store import (
    ALL_TABLES,
    DELETE_ORDER,
    GLOBAL_TABLES,
    RUN_SCOPED_TABLES,
    SQLiteVerificationStore,
)

__all__ = [
    "ALL_TABLES",
    "DEFAULT_MAX_ARTIFACT_BYTES",
    "DEFAULT_MAX_RUN_ARTIFACTS",
    "DEFAULT_MAX_RUN_BYTES",
    "DELETE_ORDER",
    "GLOBAL_TABLES",
    "RUN_SCOPED_TABLES",
    "SAFE_PAYLOAD_KEYS",
    "ArtifactBoundError",
    "ArtifactRootError",
    "LocalArtifactRoot",
    "SQLiteVerificationStore",
    "attempt_started_payload",
    "cancellation_completed_payload",
    "cancellation_requested_payload",
    "claim_assessed_payload",
    "evidence_recorded_payload",
    "gate_decided_payload",
    "gate_selected_payload",
    "policy_activated_payload",
    "verification_requested_payload",
    "workspace_destroyed_payload",
]
