"""Registry of stored-body digest verifiers run before and after every upgrade.

Each verifier re-derives the digest a store recorded beside a body and reports how many
rows it checked and the *keys* (never the content) of rows that fail. A later migration
that adds a hash-carrying table registers its verifier with ``register_digest_verifier``
in the module that owns that table's load path, or appends to ``DEFAULT_VERIFIERS``.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from pydantic import ValidationError

from speccircuit_core.behavior import (
    BehaviorComparison,
    BehaviorModel,
    compute_comparison_content_sha,
)
from speccircuit_core.events.models import NewEvent, compute_content_hash
from speccircuit_core.execution import ExecutionAttempt, compute_digest
from speccircuit_core.program import (
    BehaviorCommandTransaction,
    TransactionOutcome,
    compute_body_digest,
    compute_event_hash,
    compute_transaction_digest,
)
from speccircuit_verification.models import (
    CheckGateDecision,
    ClaimSupportAssessment,
    NormalizedEvidence,
    VerificationRequest,
)

_FAILURE_SAMPLE_LIMIT = 20
_DECODE_ERRORS = (ValidationError, ValueError, TypeError, KeyError)

RowCheck = Callable[[sqlite3.Row], bool]


@dataclass(frozen=True, slots=True)
class DigestVerifier:
    """Checks every row of one table; ``check`` returns True when the row verifies."""

    name: str
    table: str
    key_columns: tuple[str, ...]
    columns: tuple[str, ...]
    check: RowCheck


@dataclass(frozen=True, slots=True)
class DigestCheckResult:
    name: str
    table: str
    rows_checked: int
    failures: int
    failing_keys: tuple[str, ...] = field(default_factory=tuple)

    @property
    def ok(self) -> bool:
        return self.failures == 0


def _safe(check: RowCheck) -> RowCheck:
    def wrapped(row: sqlite3.Row) -> bool:
        try:
            return bool(check(row))
        except _DECODE_ERRORS:
            return False

    return wrapped


def _event_ok(row: sqlite3.Row) -> bool:
    event = NewEvent(
        run_id=row["run_id"],
        timestamp=row["timestamp"],
        type=row["type"],
        actor=row["actor"],
        payload=json.loads(row["payload"]),
        parent_id=row["parent_id"],
        tokens_in=row["tokens_in"],
        tokens_out=row["tokens_out"],
        cost=row["cost"],
        schema_version=row["schema_version"],
    )
    return compute_content_hash(event, seq=int(row["seq"])) == row["content_hash"]


def _comparison_ok(row: sqlite3.Row) -> bool:
    comparison = BehaviorComparison.model_validate_json(row["value_json"])
    return compute_comparison_content_sha(comparison) == row["content_sha"]


def _request_ok(row: sqlite3.Row) -> bool:
    request = VerificationRequest.model_validate_json(row["body_json"])
    return request.digest() == row["digest"]


def _body_digest_ok(model: type) -> RowCheck:
    def check(row: sqlite3.Row) -> bool:
        record = model.model_validate_json(row["body_json"])
        return record.digest == row["digest"]

    return check


def _attempt_ok(row: sqlite3.Row) -> bool:
    attempt = ExecutionAttempt.model_validate_json(row["body_json"])
    return (
        attempt.attempt_id == row["attempt_id"]
        and attempt.run_spec_digest == row["run_spec_digest"]
        and attempt.environment.digest == row["environment_digest"]
    )


def _provenance_ok(row: sqlite3.Row) -> bool:
    return compute_digest(json.loads(row["body_json"])) == row["digest"]


DEFAULT_VERIFIERS: tuple[DigestVerifier, ...] = (
    DigestVerifier(
        "events.content_hash",
        "events",
        ("id",),
        (
            "id", "run_id", "seq", "timestamp", "type", "actor", "payload", "parent_id",
            "tokens_in", "tokens_out", "cost", "schema_version", "content_hash",
        ),
        _event_ok,
    ),
    DigestVerifier(
        "pr_review_behavior_comparisons.content_sha",
        "pr_review_behavior_comparisons",
        ("run_id",),
        ("run_id", "content_sha", "value_json"),
        _comparison_ok,
    ),
    DigestVerifier(
        "verification_requests.digest",
        "verification_requests",
        ("request_id",),
        ("request_id", "digest", "body_json"),
        _request_ok,
    ),
    DigestVerifier(
        "verification_attempts.digests",
        "verification_attempts",
        ("attempt_id",),
        ("attempt_id", "run_spec_digest", "environment_digest", "body_json"),
        _attempt_ok,
    ),
    DigestVerifier(
        "verification_evidence.digest",
        "verification_evidence",
        ("evidence_id",),
        ("evidence_id", "digest", "body_json"),
        _body_digest_ok(NormalizedEvidence),
    ),
    DigestVerifier(
        "verification_claim_assessments.digest",
        "verification_claim_assessments",
        ("assessment_id",),
        ("assessment_id", "digest", "body_json"),
        _body_digest_ok(ClaimSupportAssessment),
    ),
    DigestVerifier(
        "verification_gate_decisions.digest",
        "verification_gate_decisions",
        ("decision_id",),
        ("decision_id", "digest", "body_json"),
        _body_digest_ok(CheckGateDecision),
    ),
    DigestVerifier(
        "verification_change_provenance.digest",
        "verification_change_provenance",
        ("provenance_id",),
        ("provenance_id", "digest", "body_json"),
        _provenance_ok,
    ),
)



# Persistent program (revision 0002) ---------------------------------------------
def _json_digest_ok(column: str = "body_json", digest_column: str = "digest") -> RowCheck:
    def check(row: sqlite3.Row) -> bool:
        return compute_digest(json.loads(row[column])) == row[digest_column]

    return check


def _revision_ok(row: sqlite3.Row) -> bool:
    body = BehaviorModel.model_validate_json(row["body_json"])
    return (
        compute_body_digest(body) == row["body_digest"]
        and body.revision == row["behavior_revision"]
        and compute_digest(json.loads(row["record_json"])) == row["record_digest"]
    )


def _program_transaction_ok(row: sqlite3.Row) -> bool:
    transaction = BehaviorCommandTransaction.model_validate_json(row["body_json"])
    outcome = TransactionOutcome.model_validate_json(row["outcome_json"])
    return (
        compute_transaction_digest(transaction) == row["digest"]
        and compute_digest(outcome) == row["outcome_digest"]
    )


def _project_event_ok(row: sqlite3.Row) -> bool:
    payload = json.loads(row["payload_json"])
    return (
        compute_event_hash(
            row["project_id"],
            int(row["sequence"]),
            row["event_type"],
            payload,
            row["previous_hash"],
        )
        == row["event_hash"]
    )


PROGRAM_VERIFIERS: tuple[DigestVerifier, ...] = (
    DigestVerifier(
        "program_projects.digest",
        "program_projects",
        ("project_id",),
        ("project_id", "body_json", "digest"),
        _json_digest_ok(),
    ),
    DigestVerifier(
        "program_behavior_revisions.digests",
        "program_behavior_revisions",
        ("project_id", "project_behavior_id", "behavior_revision"),
        (
            "project_id", "project_behavior_id", "behavior_revision", "record_json",
            "record_digest", "body_json", "body_digest",
        ),
        _revision_ok,
    ),
    DigestVerifier(
        "program_transactions.digests",
        "program_transactions",
        ("project_id", "transaction_id"),
        ("project_id", "transaction_id", "body_json", "digest", "outcome_json", "outcome_digest"),
        _program_transaction_ok,
    ),
    DigestVerifier(
        "program_promotions.digest",
        "program_promotions",
        ("project_id", "promotion_id"),
        ("project_id", "promotion_id", "body_json", "digest"),
        _json_digest_ok(),
    ),
    DigestVerifier(
        "program_reconciliation_runs.digest",
        "program_reconciliation_runs",
        ("project_id", "reconciliation_id"),
        ("project_id", "reconciliation_id", "body_json", "digest"),
        _json_digest_ok(),
    ),
    DigestVerifier(
        "program_ambiguity_resolutions.digest",
        "program_ambiguity_resolutions",
        ("project_id", "resolution_id"),
        ("project_id", "resolution_id", "body_json", "digest"),
        _json_digest_ok(),
    ),
    DigestVerifier(
        "program_semantic_comparisons.digest",
        "program_semantic_comparisons",
        ("project_id", "comparison_id"),
        ("project_id", "comparison_id", "body_json", "digest"),
        _json_digest_ok(),
    ),
    DigestVerifier(
        "project_events.event_hash",
        "project_events",
        ("project_id", "sequence"),
        ("project_id", "sequence", "event_type", "payload_json", "previous_hash", "event_hash"),
        _project_event_ok,
    ),
)

_REGISTRY: dict[str, DigestVerifier] = {
    item.name: item for item in (*DEFAULT_VERIFIERS, *PROGRAM_VERIFIERS)
}


def register_digest_verifier(verifier: DigestVerifier) -> None:
    """Add a verifier; re-registering the same name with a different check fails."""

    existing = _REGISTRY.get(verifier.name)
    if existing is not None and existing != verifier:
        raise ValueError(f"digest verifier already registered: {verifier.name}")
    _REGISTRY[verifier.name] = verifier


def registered_verifiers() -> tuple[DigestVerifier, ...]:
    return tuple(_REGISTRY[name] for name in sorted(_REGISTRY))


def run_digest_verifiers(
    connection: sqlite3.Connection,
    verifiers: Iterable[DigestVerifier] | None = None,
) -> tuple[DigestCheckResult, ...]:
    """Run each verifier whose table exists; absent tables are skipped, not failed."""

    present = {
        str(row[0])
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    previous_factory = connection.row_factory
    connection.row_factory = sqlite3.Row
    results: list[DigestCheckResult] = []
    try:
        for verifier in verifiers if verifiers is not None else registered_verifiers():
            if verifier.table not in present:
                continue
            check = _safe(verifier.check)
            columns = ", ".join(f'"{name}"' for name in verifier.columns)
            order = ", ".join(f'"{name}"' for name in verifier.key_columns)
            checked = 0
            failing: list[str] = []
            failures = 0
            for row in connection.execute(
                f'SELECT {columns} FROM "{verifier.table}" ORDER BY {order}'
            ):
                checked += 1
                if not check(row):
                    failures += 1
                    if len(failing) < _FAILURE_SAMPLE_LIMIT:
                        failing.append(
                            "/".join(str(row[name]) for name in verifier.key_columns)
                        )
            results.append(
                DigestCheckResult(
                    name=verifier.name,
                    table=verifier.table,
                    rows_checked=checked,
                    failures=failures,
                    failing_keys=tuple(failing),
                )
            )
    finally:
        connection.row_factory = previous_factory
    return tuple(results)


__all__ = [
    "DEFAULT_VERIFIERS",
    "DigestCheckResult",
    "DigestVerifier",
    "register_digest_verifier",
    "registered_verifiers",
    "run_digest_verifiers",
]
