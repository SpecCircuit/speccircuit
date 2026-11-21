"""SQLite implementation of the insert-once verification store.

Every body is canonical JSON with its digest in a separate column. Loads re-validate the
pydantic model (which recomputes and checks the record digest) and compare the stored
digest column, so a tampered body or column fails closed. Identical repeated writes are
idempotent; a different body under the same identity raises ``ValueError``. Gate selection
runs in one ``BEGIN IMMEDIATE`` transaction.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from speccircuit_core.execution import ExecutionAttempt, canonical_json, compute_digest
from speccircuit_core.sqlite import connect_sqlite, require_schema
from speccircuit_verification.models import (
    CheckGateDecision,
    ClaimSupportAssessment,
    NormalizedEvidence,
    VerificationRequest,
)
from speccircuit_verification.ports import (
    AttemptRecord,
    ChangeProvenanceRecord,
    GateSelectionConflict,
    GateSelectionRecord,
    GateSelectionRejected,
    PolicyActivationRecord,
    SelectionOutcome,
    TerminalAttemptStatus,
)

RUN_SCOPED_TABLES: tuple[str, ...] = (
    "verification_requests",
    "verification_attempts",
    "verification_evidence",
    "verification_claim_assessments",
    "verification_gate_decisions",
    "verification_gate_selection",
    "verification_change_provenance",
)
GLOBAL_TABLES: tuple[str, ...] = ("verification_policy_versions",)
ALL_TABLES: tuple[str, ...] = (*RUN_SCOPED_TABLES, *GLOBAL_TABLES)
# Children before parents so foreign keys hold during whole-run deletion.
DELETE_ORDER: tuple[str, ...] = (
    "verification_gate_selection",
    "verification_gate_decisions",
    "verification_claim_assessments",
    "verification_evidence",
    "verification_attempts",
    "verification_change_provenance",
    "verification_requests",
)


def _validate_id(value: str, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must not be empty")
    return value


class SQLiteVerificationStore:
    """Insert-once verification persistence over the repository-wide SQLite policy."""

    def __init__(
        self,
        database: str | Path | sqlite3.Connection,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._owns_connection = not isinstance(database, sqlite3.Connection)
        self._connection = (
            database if isinstance(database, sqlite3.Connection) else connect_sqlite(database)
        )
        self._clock = clock or (lambda: datetime.now(UTC))
        self._closed = False
        try:
            require_schema(self._connection, ALL_TABLES, store="verification store")
        except Exception:
            self.close()
            raise

    # --- helpers ---------------------------------------------------------------------

    def _now(self) -> str:
        now = self._clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("clock must return an aware datetime")
        return now.astimezone(UTC).isoformat()

    def _insert_once(
        self,
        table: str,
        key_column: str,
        key: str,
        columns: dict[str, object],
    ) -> None:
        names = ", ".join((key_column, *columns))
        placeholders = ", ".join("?" for _ in range(len(columns) + 1))
        values = (key, *columns.values())
        # Recording timestamps are audit metadata: an identical body recorded again is
        # idempotent even though its clock value differs.
        compared = {name: value for name, value in columns.items() if name != "created_at"}
        with self._connection:
            self._connection.execute(
                f"INSERT OR IGNORE INTO {table}({names}) VALUES ({placeholders})", values
            )
            row = self._connection.execute(
                f"SELECT {', '.join(compared)} FROM {table} WHERE {key_column} = ?",
                (key,),
            ).fetchone()
            if row is None or tuple(row) != tuple(compared.values()):
                raise ValueError(f"{table} row {key} already exists with different content")

    @staticmethod
    def _load_body(model, body_json: str, digest: str, label: str):
        try:
            record = model.model_validate_json(body_json)
        except (ValidationError, ValueError, TypeError):
            raise ValueError(f"invalid or tampered {label} body") from None
        if record.digest != digest:
            raise ValueError(f"{label} digest column does not match its body")
        return record

    # --- requests ----------------------------------------------------------------------

    def save_request(self, run_id: str, request: VerificationRequest) -> None:
        _validate_id(run_id, "run_id")
        request = VerificationRequest.model_validate(request)
        if request.run_id != run_id:
            raise ValueError("request run_id does not match the run being recorded")
        self._insert_once(
            "verification_requests",
            "request_id",
            request.request_id,
            {
                "run_id": run_id,
                "digest": request.digest(),
                "schema_version": request.schema_version,
                "created_at": self._now(),
                "body_json": canonical_json(request),
            },
        )

    def load_request(self, request_id: str) -> VerificationRequest | None:
        _validate_id(request_id, "request_id")
        row = self._connection.execute(
            "SELECT digest, body_json FROM verification_requests WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        if row is None:
            return None
        return self._request_from_row(row[0], row[1])

    @staticmethod
    def _request_from_row(digest: str, body_json: str) -> VerificationRequest:
        try:
            request = VerificationRequest.model_validate_json(body_json)
        except (ValidationError, ValueError, TypeError):
            raise ValueError("invalid or tampered verification request body") from None
        if request.digest() != digest:
            raise ValueError("verification request digest column does not match its body")
        return request

    def list_requests(self, run_id: str) -> tuple[VerificationRequest, ...]:
        _validate_id(run_id, "run_id")
        rows = self._connection.execute(
            "SELECT digest, body_json FROM verification_requests WHERE run_id = ?"
            " ORDER BY created_at, request_id",
            (run_id,),
        ).fetchall()
        return tuple(self._request_from_row(row[0], row[1]) for row in rows)

    # --- attempts ----------------------------------------------------------------------

    def create_attempt(
        self, run_id: str, attempt: ExecutionAttempt, *, plan_digest: str
    ) -> AttemptRecord:
        _validate_id(run_id, "run_id")
        attempt = ExecutionAttempt.model_validate(attempt)
        request_row = self._connection.execute(
            "SELECT run_id FROM verification_requests WHERE request_id = ?",
            (attempt.request_id,),
        ).fetchone()
        if request_row is None or request_row[0] != run_id:
            raise ValueError("attempt does not belong to a recorded request of this run")
        now = self._now()
        record = AttemptRecord(
            attempt=attempt,
            run_id=run_id,
            status="queued",
            plan_digest=plan_digest,
            created_at=now,
            updated_at=now,
        )
        body_json = canonical_json(attempt)
        with self._connection:
            self._connection.execute(
                """
                INSERT OR IGNORE INTO verification_attempts(
                    attempt_id, run_id, request_id, attempt_number, status,
                    cancellation_requested, plan_digest, run_spec_digest,
                    environment_digest, failure_code, created_at, updated_at, body_json
                ) VALUES (?, ?, ?, ?, 'queued', 0, ?, ?, ?, NULL, ?, ?, ?)
                """,
                (
                    attempt.attempt_id,
                    run_id,
                    attempt.request_id,
                    attempt.attempt_number,
                    plan_digest,
                    attempt.run_spec_digest,
                    attempt.environment.digest,
                    now,
                    now,
                    body_json,
                ),
            )
            row = self._connection.execute(
                "SELECT run_id, request_id, attempt_number, plan_digest, body_json"
                " FROM verification_attempts WHERE attempt_id = ?",
                (attempt.attempt_id,),
            ).fetchone()
        if tuple(row) != (
            run_id,
            attempt.request_id,
            attempt.attempt_number,
            plan_digest,
            body_json,
        ):
            raise ValueError("verification attempt already exists with different content")
        stored = self.load_attempt(attempt.attempt_id)
        assert stored is not None
        return stored if stored.created_at != record.created_at else stored

    def _attempt_from_row(self, row: tuple[object, ...]) -> AttemptRecord:
        (
            run_id,
            status,
            cancellation_requested,
            plan_digest,
            failure_code,
            created_at,
            updated_at,
            body_json,
        ) = row
        try:
            attempt = ExecutionAttempt.model_validate_json(str(body_json))
        except (ValidationError, ValueError, TypeError):
            raise ValueError("invalid or tampered verification attempt body") from None
        return AttemptRecord(
            attempt=attempt,
            run_id=str(run_id),
            status=str(status),  # type: ignore[arg-type]
            cancellation_requested=bool(cancellation_requested),
            plan_digest=str(plan_digest),
            failure_code=None if failure_code is None else str(failure_code),
            created_at=str(created_at),  # type: ignore[arg-type]
            updated_at=str(updated_at),  # type: ignore[arg-type]
        )

    _ATTEMPT_COLUMNS = (
        "run_id, status, cancellation_requested, plan_digest, failure_code,"
        " created_at, updated_at, body_json"
    )

    def load_attempt(self, attempt_id: str) -> AttemptRecord | None:
        _validate_id(attempt_id, "attempt_id")
        row = self._connection.execute(
            f"SELECT {self._ATTEMPT_COLUMNS} FROM verification_attempts WHERE attempt_id = ?",
            (attempt_id,),
        ).fetchone()
        return None if row is None else self._attempt_from_row(tuple(row))

    def list_attempts(self, request_id: str) -> tuple[AttemptRecord, ...]:
        _validate_id(request_id, "request_id")
        rows = self._connection.execute(
            f"SELECT {self._ATTEMPT_COLUMNS} FROM verification_attempts"
            " WHERE request_id = ? ORDER BY attempt_number",
            (request_id,),
        ).fetchall()
        return tuple(self._attempt_from_row(tuple(row)) for row in rows)

    def _transition(
        self,
        attempt_id: str,
        *,
        allowed_from: tuple[str, ...],
        status: str | None,
        cancellation_requested: bool | None = None,
        failure_code: str | None = None,
    ) -> AttemptRecord:
        _validate_id(attempt_id, "attempt_id")
        with self._connection:
            row = self._connection.execute(
                "SELECT status FROM verification_attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"unknown verification attempt: {attempt_id}")
            current = str(row[0])
            if current not in allowed_from:
                raise ValueError(f"attempt {attempt_id} is {current}; transition not allowed")
            assignments = ["updated_at = ?"]
            values: list[object] = [self._now()]
            if status is not None:
                assignments.append("status = ?")
                values.append(status)
            if cancellation_requested is not None:
                assignments.append("cancellation_requested = ?")
                values.append(1 if cancellation_requested else 0)
            if failure_code is not None:
                assignments.append("failure_code = ?")
                values.append(failure_code)
            values.append(attempt_id)
            self._connection.execute(
                f"UPDATE verification_attempts SET {', '.join(assignments)} WHERE attempt_id = ?",
                values,
            )
        record = self.load_attempt(attempt_id)
        assert record is not None
        return record

    def mark_attempt_running(self, attempt_id: str) -> AttemptRecord:
        return self._transition(attempt_id, allowed_from=("queued",), status="running")

    def request_attempt_cancellation(self, attempt_id: str) -> AttemptRecord:
        record = self.load_attempt(attempt_id)
        if record is None:
            raise ValueError(f"unknown verification attempt: {attempt_id}")
        if record.is_terminal:
            return record
        return self._transition(
            attempt_id,
            allowed_from=("queued", "running"),
            status=None,
            cancellation_requested=True,
        )

    def mark_attempt_terminal(
        self,
        attempt_id: str,
        status: TerminalAttemptStatus,
        *,
        failure_code: str | None = None,
    ) -> AttemptRecord:
        if status not in {"completed", "cancelled", "infrastructure_error"}:
            raise ValueError(f"not a terminal attempt status: {status}")
        if status == "infrastructure_error" and not failure_code:
            raise ValueError("infrastructure errors require a failure code")
        return self._transition(
            attempt_id,
            allowed_from=("queued", "running"),
            status=status,
            failure_code=failure_code,
        )

    def reconcile_interrupted_attempts(self) -> tuple[str, ...]:
        with self._connection:
            rows = self._connection.execute(
                "SELECT attempt_id FROM verification_attempts"
                " WHERE status IN ('queued', 'running') ORDER BY created_at, attempt_id"
            ).fetchall()
            ids = tuple(str(row[0]) for row in rows)
            if ids:
                now = self._now()
                self._connection.executemany(
                    "UPDATE verification_attempts SET status = 'interrupted', updated_at = ?"
                    " WHERE attempt_id = ? AND status IN ('queued', 'running')",
                    [(now, attempt_id) for attempt_id in ids],
                )
        return ids

    def _require_attempt(self, run_id: str, attempt_id: str, request_id: str) -> None:
        row = self._connection.execute(
            "SELECT run_id, request_id FROM verification_attempts WHERE attempt_id = ?",
            (attempt_id,),
        ).fetchone()
        if row is None or tuple(row) != (run_id, request_id):
            raise ValueError("record does not belong to a recorded attempt of this request")

    # --- evidence, assessments, decisions ----------------------------------------------

    def save_evidence(self, run_id: str, evidence: NormalizedEvidence) -> None:
        _validate_id(run_id, "run_id")
        evidence = NormalizedEvidence.model_validate(evidence)
        self._require_attempt(run_id, evidence.attempt_id, evidence.request_id)
        self._insert_once(
            "verification_evidence",
            "evidence_id",
            evidence.evidence_id,
            {
                "run_id": run_id,
                "request_id": evidence.request_id,
                "attempt_id": evidence.attempt_id,
                "check_id": evidence.check_id,
                "status": evidence.status,
                "digest": evidence.digest,
                "body_json": canonical_json(evidence),
            },
        )

    def list_evidence(
        self, request_id: str, *, attempt_id: str | None = None
    ) -> tuple[NormalizedEvidence, ...]:
        _validate_id(request_id, "request_id")
        query = "SELECT digest, body_json FROM verification_evidence WHERE request_id = ?"
        values: list[object] = [request_id]
        if attempt_id is not None:
            query += " AND attempt_id = ?"
            values.append(attempt_id)
        rows = self._connection.execute(
            f"{query} ORDER BY attempt_id, check_id, evidence_id", values
        ).fetchall()
        return tuple(
            self._load_body(NormalizedEvidence, row[1], row[0], "evidence") for row in rows
        )

    def save_assessment(
        self, run_id: str, assessment: ClaimSupportAssessment, *, attempt_id: str
    ) -> None:
        _validate_id(run_id, "run_id")
        assessment = ClaimSupportAssessment.model_validate(assessment)
        self._require_attempt(run_id, attempt_id, assessment.request_id)
        self._insert_once(
            "verification_claim_assessments",
            "assessment_id",
            assessment.assessment_id,
            {
                "run_id": run_id,
                "request_id": assessment.request_id,
                "attempt_id": attempt_id,
                "claim_id": assessment.claim_id,
                "status": assessment.status,
                "digest": assessment.digest,
                "body_json": canonical_json(assessment),
            },
        )

    def list_assessments(
        self, request_id: str, *, attempt_id: str | None = None
    ) -> tuple[ClaimSupportAssessment, ...]:
        _validate_id(request_id, "request_id")
        query = "SELECT digest, body_json FROM verification_claim_assessments WHERE request_id = ?"
        values: list[object] = [request_id]
        if attempt_id is not None:
            query += " AND attempt_id = ?"
            values.append(attempt_id)
        rows = self._connection.execute(
            f"{query} ORDER BY attempt_id, claim_id, assessment_id", values
        ).fetchall()
        return tuple(
            self._load_body(ClaimSupportAssessment, row[1], row[0], "claim assessment")
            for row in rows
        )

    def save_gate_decision(
        self, run_id: str, decision: CheckGateDecision, *, attempt_id: str
    ) -> None:
        _validate_id(run_id, "run_id")
        decision = CheckGateDecision.model_validate(decision)
        self._require_attempt(run_id, attempt_id, decision.request_id)
        self._insert_once(
            "verification_gate_decisions",
            "decision_id",
            decision.decision_id,
            {
                "run_id": run_id,
                "request_id": decision.request_id,
                "attempt_id": attempt_id,
                "scope_key": decision.scope.key,
                "status": decision.status,
                "digest": decision.digest,
                "body_json": canonical_json(decision),
            },
        )

    def list_gate_decisions(
        self, request_id: str, *, attempt_id: str | None = None
    ) -> tuple[CheckGateDecision, ...]:
        _validate_id(request_id, "request_id")
        query = "SELECT digest, body_json FROM verification_gate_decisions WHERE request_id = ?"
        values: list[object] = [request_id]
        if attempt_id is not None:
            query += " AND attempt_id = ?"
            values.append(attempt_id)
        rows = self._connection.execute(
            f"{query} ORDER BY attempt_id, scope_key, decision_id", values
        ).fetchall()
        return tuple(
            self._load_body(CheckGateDecision, row[1], row[0], "gate decision") for row in rows
        )

    def select_gate_decision(
        self, request_id: str, scope_key: str, decision_id: str
    ) -> SelectionOutcome:
        """Make one decision operationally active for a request and scope, atomically.

        Only decisions from a ``completed`` attempt qualify; interrupted, cancelled,
        infrastructure-error, and still-running attempts cannot select. Selection grants
        no semantic or human-acceptance authority.
        """

        _validate_id(request_id, "request_id")
        _validate_id(scope_key, "scope_key")
        _validate_id(decision_id, "decision_id")
        if self._connection.in_transaction:
            raise RuntimeError("gate selection requires an idle SQLite connection")
        cursor = self._connection.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            decision = cursor.execute(
                "SELECT d.request_id, d.scope_key, d.run_id, a.status"
                " FROM verification_gate_decisions AS d"
                " JOIN verification_attempts AS a ON a.attempt_id = d.attempt_id"
                " WHERE d.decision_id = ?",
                (decision_id,),
            ).fetchone()
            if decision is None:
                raise GateSelectionRejected(f"unknown gate decision: {decision_id}")
            stored_request, stored_scope, run_id, attempt_status = decision
            if stored_request != request_id or stored_scope != scope_key:
                raise GateSelectionRejected("decision does not belong to the request and scope")
            if attempt_status != "completed":
                raise GateSelectionRejected(
                    f"decision from a {attempt_status} attempt cannot be selected"
                )
            existing = cursor.execute(
                "SELECT decision_id FROM verification_gate_selection"
                " WHERE request_id = ? AND scope_key = ?",
                (request_id, scope_key),
            ).fetchone()
            if existing is not None:
                if existing[0] == decision_id:
                    cursor.execute("COMMIT")
                    return "already_selected"
                raise GateSelectionConflict(
                    f"scope {scope_key} of request {request_id} already has an active decision"
                )
            cursor.execute(
                "INSERT INTO verification_gate_selection("
                " request_id, scope_key, decision_id, run_id, selected_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (request_id, scope_key, decision_id, run_id, self._now()),
            )
            cursor.execute("COMMIT")
            return "selected"
        except Exception:
            if self._connection.in_transaction:
                cursor.execute("ROLLBACK")
            raise

    def selected_gate_decisions(self, request_id: str) -> tuple[CheckGateDecision, ...]:
        _validate_id(request_id, "request_id")
        rows = self._connection.execute(
            "SELECT d.digest, d.body_json FROM verification_gate_selection AS s"
            " JOIN verification_gate_decisions AS d ON d.decision_id = s.decision_id"
            " WHERE s.request_id = ? ORDER BY s.scope_key",
            (request_id,),
        ).fetchall()
        return tuple(
            self._load_body(CheckGateDecision, row[1], row[0], "gate decision") for row in rows
        )

    def list_gate_selections(self, request_id: str) -> tuple[GateSelectionRecord, ...]:
        _validate_id(request_id, "request_id")
        rows = self._connection.execute(
            "SELECT request_id, scope_key, decision_id, run_id, selected_at"
            " FROM verification_gate_selection WHERE request_id = ? ORDER BY scope_key",
            (request_id,),
        ).fetchall()
        return tuple(
            GateSelectionRecord(
                request_id=row[0],
                scope_key=row[1],
                decision_id=row[2],
                run_id=row[3],
                selected_at=row[4],
            )
            for row in rows
        )

    # --- change provenance and policy audit --------------------------------------------

    def save_change_provenance(self, record: ChangeProvenanceRecord) -> None:
        record = ChangeProvenanceRecord.model_validate(record)
        try:
            body = json.loads(record.body_json)
        except ValueError:
            raise ValueError("change provenance body must be JSON") from None
        canonical = canonical_json(body)
        if compute_digest(body) != record.digest:
            raise ValueError("change provenance digest does not match its body")
        self._insert_once(
            "verification_change_provenance",
            "provenance_id",
            record.provenance_id,
            {
                "run_id": record.run_id,
                "comparison_id": record.comparison_id,
                "digest": record.digest,
                "body_json": canonical,
            },
        )

    def list_change_provenance(self, run_id: str) -> tuple[ChangeProvenanceRecord, ...]:
        _validate_id(run_id, "run_id")
        rows = self._connection.execute(
            "SELECT provenance_id, run_id, comparison_id, digest, body_json"
            " FROM verification_change_provenance WHERE run_id = ?"
            " ORDER BY comparison_id, provenance_id",
            (run_id,),
        ).fetchall()
        records: list[ChangeProvenanceRecord] = []
        for row in rows:
            try:
                body = json.loads(row[4])
            except ValueError:
                raise ValueError("invalid change provenance body") from None
            if compute_digest(body) != row[3]:
                raise ValueError("change provenance digest column does not match its body")
            records.append(
                ChangeProvenanceRecord(
                    provenance_id=row[0],
                    run_id=row[1],
                    comparison_id=row[2],
                    digest=row[3],
                    body_json=row[4],
                )
            )
        return tuple(records)

    def record_policy_activation(self, record: PolicyActivationRecord) -> None:
        record = PolicyActivationRecord.model_validate(record)
        with self._connection:
            self._connection.execute(
                "INSERT INTO verification_policy_versions("
                " kind, resource_id, version, digest, actor, activated_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    record.kind,
                    record.resource_id,
                    record.version,
                    record.digest,
                    record.actor,
                    record.activated_at.isoformat(),
                ),
            )

    def list_policy_activations(self) -> tuple[PolicyActivationRecord, ...]:
        rows = self._connection.execute(
            "SELECT kind, resource_id, version, digest, actor, activated_at"
            " FROM verification_policy_versions ORDER BY id"
        ).fetchall()
        return tuple(
            PolicyActivationRecord(
                kind=row[0],
                resource_id=row[1],
                version=row[2],
                digest=row[3],
                actor=row[4],
                activated_at=row[5],
            )
            for row in rows
        )

    # --- lifecycle -----------------------------------------------------------------------

    def close(self) -> None:
        if not self._closed and self._owns_connection:
            self._connection.close()
        self._closed = True

    def __enter__(self) -> SQLiteVerificationStore:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()


__all__ = [
    "ALL_TABLES",
    "DELETE_ORDER",
    "GLOBAL_TABLES",
    "RUN_SCOPED_TABLES",
    "SQLiteVerificationStore",
]
