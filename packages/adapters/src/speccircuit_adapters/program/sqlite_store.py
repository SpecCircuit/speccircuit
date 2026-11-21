"""SQLite implementation of the persistent program store and project event sink.

Insert-once bodies (projects, revisions, transactions, promotions, reconciliations,
resolutions, comparisons, coverage) are stored as canonical JSON beside a digest and are
verified on every load; a mismatch raises ``IntegrityViolation``. Pointer moves are
compare-and-swap inside ``BEGIN IMMEDIATE`` and append a history row. Project events form a
hash chain per project that is verified whenever it is read.

Mutable state is limited to: pointer rows, attachment access/publication columns, behavior
retirement, publication record state, and the run references an explicit run deletion
turns into tombstones (``withdraw_run``).
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from speccircuit_core.behavior import BehaviorModel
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
    PublicationAttempt,
    PublicationRecord,
    ReconciliationCandidate,
    ReconciliationRun,
    RepositoryAttachment,
    RepositoryIdentity,
    SemanticComparison,
    SnapshotCoverage,
    TransactionOutcome,
    compute_body_digest,
    compute_coverage_digest,
    compute_transaction_digest,
    next_project_event,
    program_digest,
    program_json,
    verify_event_chain,
)
from speccircuit_core.sqlite import connect_sqlite, require_schema
from speccircuit_program.ports import (
    InsertConflictError,
    IntegrityViolation,
    NotFoundError,
    PointerConflictError,
    StoredTransaction,
)

PROGRAM_TABLES: tuple[str, ...] = (
    "program_projects",
    "program_repository_attachments",
    "program_behaviors",
    "program_behavior_revisions",
    "program_pointers",
    "program_pointer_history",
    "program_transactions",
    "program_promotions",
    "program_evidence_pins",
    "program_reconciliation_runs",
    "program_reconciliation_candidates",
    "program_ambiguity_resolutions",
    "program_semantic_comparisons",
    "program_snapshot_coverage",
    "program_publication_targets",
    "program_publication_records",
    "program_publication_attempts",
    "project_events",
)
# Global: survives project deletion and holds only minimal non-sensitive lineage.
PROGRAM_GLOBAL_TABLES: tuple[str, ...] = ("program_deletion_audit",)
# Delete order for one project (children before parents; foreign keys are enforced).
PROJECT_DELETE_ORDER: tuple[str, ...] = (
    "program_evidence_pins",
    "program_pointers",
    "program_pointer_history",
    "program_promotions",
    "program_behavior_revisions",
    "program_transactions",
    "program_reconciliation_candidates",
    "program_ambiguity_resolutions",
    "program_reconciliation_runs",
    "program_semantic_comparisons",
    "program_publication_attempts",
    "program_publication_records",
    "program_publication_targets",
    "program_behaviors",
    "program_repository_attachments",
    "project_events",
    "program_projects",
)

_REVISION_RECORD_EXCLUDE = {"body", "evidence_refs"}
_PROMOTION_EXCLUDE = {"run_id", "run_withdrawn", "evidence_refs"}


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _dump(model: Any, *, exclude: set[str] | None = None) -> dict[str, Any]:
    return model.model_dump(mode="json", by_alias=True, exclude=exclude)


def _canonical(value: Any) -> tuple[str, str]:
    return program_json(value), program_digest(value)


def _decode(fn: Callable[[], Any], what: str) -> Any:
    try:
        return fn()
    except (ValidationError, ValueError, TypeError, KeyError) as error:
        raise IntegrityViolation(f"invalid or tampered {what}") from error


class SQLiteProgramStore:
    """``ProgramStore`` and ``ProgramEventSink`` over the shared application database."""

    def __init__(
        self,
        database: str | Path,
        *,
        clock: Callable[[], str] = _now,
    ) -> None:
        self._connection = connect_sqlite(database, cross_thread=True, autocommit=True)
        self._clock = clock
        self._lock = threading.RLock()
        self._depth = 0
        try:
            require_schema(self._connection, PROGRAM_TABLES, store="program store")
        except Exception:
            self._connection.close()
            raise

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def __enter__(self) -> SQLiteProgramStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        with self._lock:
            if self._depth:
                self._depth += 1
                try:
                    yield
                finally:
                    self._depth -= 1
                return
            self._connection.execute("BEGIN IMMEDIATE")
            self._depth = 1
            try:
                yield
            except BaseException:
                self._connection.execute("ROLLBACK")
                raise
            else:
                self._connection.execute("COMMIT")
            finally:
                self._depth = 0

    def _query(self, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        with self._lock:
            return [tuple(row) for row in self._connection.execute(sql, params).fetchall()]

    def _one(self, sql: str, params: tuple[Any, ...] = ()) -> tuple[Any, ...] | None:
        rows = self._query(sql, params)
        return rows[0] if rows else None

    def _execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        with self.transaction():
            return int(self._connection.execute(sql, params).rowcount or 0)

    # Projects and attachments -------------------------------------------------------
    def create_project(self, project: ProjectRef) -> None:
        project = ProjectRef.model_validate(project)
        body, digest = _canonical(project)
        with self.transaction():
            existing = self._one(
                "SELECT digest FROM program_projects WHERE project_id = ?", (project.project_id,)
            )
            if existing is not None:
                if existing[0] != digest:
                    raise InsertConflictError("a different project exists under this ID")
                return
            self._connection.execute(
                "INSERT INTO program_projects(project_id, body_json, digest, created_at)"
                " VALUES (?, ?, ?, ?)",
                (project.project_id, body, digest, self._clock()),
            )

    def get_project(self, project_id: str) -> ProjectRef | None:
        row = self._one(
            "SELECT body_json, digest FROM program_projects WHERE project_id = ?", (project_id,)
        )
        return None if row is None else self._project(row)

    def list_projects(self) -> tuple[ProjectRef, ...]:
        rows = self._query(
            "SELECT body_json, digest FROM program_projects ORDER BY created_at, project_id"
        )
        return tuple(self._project(row) for row in rows)

    @staticmethod
    def _project(row: tuple[Any, ...]) -> ProjectRef:
        project = _decode(lambda: ProjectRef.model_validate_json(row[0]), "project")
        if program_digest(project) != row[1]:
            raise IntegrityViolation("project digest does not match its body")
        return project

    _ATTACHMENT_COLUMNS = (
        "attachment_id, project_id, identity_json, identity_digest, read_grant_ref,"
        " publish_grant_ref, publication_enabled, access_status"
    )

    def add_attachment(self, attachment: RepositoryAttachment) -> None:
        attachment = RepositoryAttachment.model_validate(attachment)
        identity, identity_digest = _canonical(attachment.repository)
        with self.transaction():
            if self.get_project(attachment.project_id) is None:
                raise NotFoundError("unknown project")
            existing = self.get_attachment(attachment.attachment_id)
            if existing is not None:
                if existing != attachment:
                    raise InsertConflictError("a different attachment exists under this ID")
                return
            repository = attachment.repository
            try:
                self._connection.execute(
                    f"INSERT INTO program_repository_attachments({self._ATTACHMENT_COLUMNS},"
                    " provider_kind, host, repository_key, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        attachment.attachment_id,
                        attachment.project_id,
                        identity,
                        identity_digest,
                        attachment.read_grant_ref,
                        attachment.publish_grant_ref,
                        int(attachment.publication_enabled),
                        attachment.access_status,
                        repository.provider_kind,
                        repository.host,
                        repository.repository_key,
                        self._clock(),
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise InsertConflictError(
                    "repository is already attached to this project"
                ) from error

    def get_attachment(self, attachment_id: str) -> RepositoryAttachment | None:
        row = self._one(
            f"SELECT {self._ATTACHMENT_COLUMNS} FROM program_repository_attachments"
            " WHERE attachment_id = ?",
            (attachment_id,),
        )
        return None if row is None else self._attachment(row)

    def list_attachments(self, project_id: str) -> tuple[RepositoryAttachment, ...]:
        rows = self._query(
            f"SELECT {self._ATTACHMENT_COLUMNS} FROM program_repository_attachments"
            " WHERE project_id = ? ORDER BY created_at, attachment_id",
            (project_id,),
        )
        return tuple(self._attachment(row) for row in rows)

    @staticmethod
    def _attachment(row: tuple[Any, ...]) -> RepositoryAttachment:
        identity = _decode(
            lambda: RepositoryIdentity.model_validate_json(row[2]), "attachment identity"
        )
        if program_digest(identity) != row[3]:
            raise IntegrityViolation("attachment identity digest does not match")
        return _decode(
            lambda: RepositoryAttachment(
                attachment_id=row[0],
                project_id=row[1],
                repository=identity,
                read_grant_ref=row[4],
                publish_grant_ref=row[5],
                publication_enabled=bool(row[6]),
                access_status=row[7],
            ),
            "attachment",
        )

    def set_attachment_access(
        self, attachment_id: str, status: AccessStatus
    ) -> RepositoryAttachment:
        with self.transaction():
            if (
                self._execute(
                    "UPDATE program_repository_attachments SET access_status = ?,"
                    " access_checked_at = ? WHERE attachment_id = ?",
                    (status, self._clock(), attachment_id),
                )
                != 1
            ):
                raise NotFoundError("unknown attachment")
            attachment = self.get_attachment(attachment_id)
        assert attachment is not None
        return attachment

    def set_attachment_publication(
        self, attachment_id: str, *, enabled: bool, publish_grant_ref: str | None
    ) -> RepositoryAttachment:
        with self.transaction():
            current = self.get_attachment(attachment_id)
            if current is None:
                raise NotFoundError("unknown attachment")
            RepositoryAttachment.model_validate(
                current.model_copy(
                    update={"publication_enabled": enabled, "publish_grant_ref": publish_grant_ref}
                )
            )
            self._execute(
                "UPDATE program_repository_attachments SET publication_enabled = ?,"
                " publish_grant_ref = ? WHERE attachment_id = ?",
                (int(enabled), publish_grant_ref, attachment_id),
            )
            attachment = self.get_attachment(attachment_id)
        assert attachment is not None
        return attachment

    # Behaviors and revisions ---------------------------------------------------------
    def ensure_behavior(self, behavior: ProjectBehaviorRef) -> bool:
        behavior = ProjectBehaviorRef.model_validate(behavior)
        with self.transaction():
            if self.get_behavior(behavior.project_id, behavior.project_behavior_id) is not None:
                return False
            try:
                self._connection.execute(
                    "INSERT INTO program_behaviors(project_id, project_behavior_id,"
                    " attachment_id, title, retired, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        behavior.project_id,
                        behavior.project_behavior_id,
                        behavior.attachment_id,
                        behavior.title,
                        int(behavior.retired),
                        self._clock(),
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise NotFoundError("unknown project or attachment") from error
            return True

    _BEHAVIOR_COLUMNS = "project_id, project_behavior_id, attachment_id, title, retired"

    def get_behavior(self, project_id: str, behavior_id: str) -> ProjectBehaviorRef | None:
        row = self._one(
            f"SELECT {self._BEHAVIOR_COLUMNS} FROM program_behaviors"
            " WHERE project_id = ? AND project_behavior_id = ?",
            (project_id, behavior_id),
        )
        return None if row is None else self._behavior(row)

    def list_behaviors(self, project_id: str) -> tuple[ProjectBehaviorRef, ...]:
        rows = self._query(
            f"SELECT {self._BEHAVIOR_COLUMNS} FROM program_behaviors WHERE project_id = ?"
            " ORDER BY created_at, project_behavior_id",
            (project_id,),
        )
        return tuple(self._behavior(row) for row in rows)

    @staticmethod
    def _behavior(row: tuple[Any, ...]) -> ProjectBehaviorRef:
        return _decode(
            lambda: ProjectBehaviorRef(
                project_id=row[0],
                project_behavior_id=row[1],
                attachment_id=row[2],
                title=row[3],
                retired=bool(row[4]),
            ),
            "behavior",
        )

    def set_behavior_retired(self, project_id: str, behavior_id: str, retired: bool) -> None:
        if (
            self._execute(
                "UPDATE program_behaviors SET retired = ? WHERE project_id = ?"
                " AND project_behavior_id = ?",
                (int(retired), project_id, behavior_id),
            )
            != 1
        ):
            raise NotFoundError("unknown project behavior")

    def insert_revision(self, record: BehaviorRevisionRecord) -> bool:
        record = BehaviorRevisionRecord.model_validate(record)
        if record.evidence_refs and record.promotion_id is None:
            raise ValueError("evidence references are pinned only through a promotion")
        record_json, record_digest = _canonical(_dump(record, exclude=_REVISION_RECORD_EXCLUDE))
        body_json = program_json(record.body)
        with self.transaction():
            existing = self._one(
                "SELECT body_digest FROM program_behavior_revisions WHERE project_id = ?"
                " AND project_behavior_id = ? AND behavior_revision = ?",
                (record.project_id, record.project_behavior_id, record.behavior_revision),
            )
            if existing is not None:
                if existing[0] != record.body_digest:
                    raise InsertConflictError("a different body exists for this revision")
                return False
            try:
                self._connection.execute(
                    "INSERT INTO program_behavior_revisions(project_id, project_behavior_id,"
                    " behavior_revision, origin, promotion_id, record_json, record_digest,"
                    " body_json, body_digest, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        record.project_id,
                        record.project_behavior_id,
                        record.behavior_revision,
                        record.origin,
                        record.promotion_id,
                        record_json,
                        record_digest,
                        body_json,
                        record.body_digest,
                        self._clock(),
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise NotFoundError("unknown project behavior") from error
            return True

    _REVISION_COLUMNS = (
        "project_id, record_json, record_digest, body_json, body_digest, promotion_id"
    )

    def get_revision(
        self, project_id: str, behavior_id: str, revision: str
    ) -> BehaviorRevisionRecord | None:
        row = self._one(
            f"SELECT {self._REVISION_COLUMNS} FROM program_behavior_revisions"
            " WHERE project_id = ? AND project_behavior_id = ? AND behavior_revision = ?",
            (project_id, behavior_id, revision),
        )
        return None if row is None else self._revision(row)

    def list_revisions(
        self, project_id: str, behavior_id: str
    ) -> tuple[BehaviorRevisionRecord, ...]:
        rows = self._query(
            f"SELECT {self._REVISION_COLUMNS} FROM program_behavior_revisions"
            " WHERE project_id = ? AND project_behavior_id = ? ORDER BY seq",
            (project_id, behavior_id),
        )
        return tuple(self._revision(row) for row in rows)

    def _revision(self, row: tuple[Any, ...]) -> BehaviorRevisionRecord:
        project_id, record_json, record_digest, body_json, body_digest, promotion_id = row
        record = _decode(lambda: json.loads(record_json), "revision record")
        if program_digest(record) != record_digest:
            raise IntegrityViolation("revision record digest does not match")
        body = _decode(lambda: BehaviorModel.model_validate_json(body_json), "revision body")
        if compute_body_digest(body) != body_digest:
            raise IntegrityViolation("revision body digest does not match")
        evidence = (
            ()
            if promotion_id is None
            else tuple(
                ref.model_copy(update={"run_id": None})
                for ref in self._pins(project_id, promotion_id)
            )
        )
        return _decode(
            lambda: BehaviorRevisionRecord.model_validate(
                {**record, "body": body, "evidenceRefs": evidence}
            ),
            "revision record",
        )

    # Pointers ------------------------------------------------------------------------
    def get_pointer(
        self, project_id: str, behavior_id: str, kind: PointerKind
    ) -> BehaviorPointer | None:
        row = self._one(
            "SELECT revision, version FROM program_pointers WHERE project_id = ?"
            " AND project_behavior_id = ? AND kind = ?",
            (project_id, behavior_id, kind),
        )
        if row is None:
            return None
        return BehaviorPointer(
            project_id=project_id,
            project_behavior_id=behavior_id,
            kind=kind,
            revision=row[0],
            version=row[1],
        )

    def move_pointer(self, move: PointerMove) -> BehaviorPointer:
        move = PointerMove.model_validate(move)
        move_json, move_digest = _canonical(move)
        now = self._clock()
        with self.transaction():
            if self.get_revision(move.project_id, move.project_behavior_id, move.revision) is None:
                raise NotFoundError("pointer target revision does not exist")
            current = self.get_pointer(move.project_id, move.project_behavior_id, move.kind)
            state = (None, 0) if current is None else (current.revision, current.version)
            if state != (move.expected_revision, move.expected_version):
                raise PointerConflictError("pointer moved since it was read")
            if current is None:
                self._connection.execute(
                    "INSERT INTO program_pointers(project_id, project_behavior_id, kind,"
                    " revision, version, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        move.project_id,
                        move.project_behavior_id,
                        move.kind,
                        move.revision,
                        move.new_version,
                        now,
                    ),
                )
            else:
                updated = self._connection.execute(
                    "UPDATE program_pointers SET revision = ?, version = ?, updated_at = ?"
                    " WHERE project_id = ? AND project_behavior_id = ? AND kind = ?"
                    " AND revision = ? AND version = ?",
                    (
                        move.revision,
                        move.new_version,
                        now,
                        move.project_id,
                        move.project_behavior_id,
                        move.kind,
                        move.expected_revision,
                        move.expected_version,
                    ),
                ).rowcount
                if updated != 1:
                    raise PointerConflictError("pointer moved since it was read")
            self._connection.execute(
                "INSERT INTO program_pointer_history(project_id, project_behavior_id, kind,"
                " version, move_json, move_digest, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    move.project_id,
                    move.project_behavior_id,
                    move.kind,
                    move.new_version,
                    move_json,
                    move_digest,
                    now,
                ),
            )
        return BehaviorPointer(
            project_id=move.project_id,
            project_behavior_id=move.project_behavior_id,
            kind=move.kind,
            revision=move.revision,
            version=move.new_version,
        )

    def pointer_history(self, project_id: str, behavior_id: str) -> tuple[PointerMove, ...]:
        rows = self._query(
            "SELECT move_json, move_digest FROM program_pointer_history WHERE project_id = ?"
            " AND project_behavior_id = ? ORDER BY id",
            (project_id, behavior_id),
        )
        moves = []
        for move_json, digest in rows:
            move = _decode(lambda value=move_json: PointerMove.model_validate_json(value), "move")
            if program_digest(move) != digest:
                raise IntegrityViolation("pointer history digest does not match")
            moves.append(move)
        return tuple(moves)

    # Transactions --------------------------------------------------------------------
    def get_transaction(self, project_id: str, transaction_id: str) -> StoredTransaction | None:
        row = self._one(
            "SELECT body_json, digest, outcome_json, outcome_digest FROM program_transactions"
            " WHERE project_id = ? AND transaction_id = ?",
            (project_id, transaction_id),
        )
        return None if row is None else self._transaction(row)

    @staticmethod
    def _transaction(row: tuple[Any, ...]) -> StoredTransaction:
        body_json, digest, outcome_json, outcome_digest = row
        transaction = _decode(
            lambda: BehaviorCommandTransaction.model_validate_json(body_json), "transaction"
        )
        if compute_transaction_digest(transaction) != digest:
            raise IntegrityViolation("transaction digest does not match")
        outcome = _decode(
            lambda: TransactionOutcome.model_validate_json(outcome_json), "transaction outcome"
        )
        if program_digest(outcome) != outcome_digest or outcome.transaction_digest != digest:
            raise IntegrityViolation("transaction outcome digest does not match")
        return StoredTransaction(transaction, digest, outcome)

    def record_transaction(
        self, transaction: BehaviorCommandTransaction, outcome: TransactionOutcome
    ) -> None:
        transaction = BehaviorCommandTransaction.model_validate(transaction)
        outcome = TransactionOutcome.model_validate(outcome)
        body = program_json(transaction)
        digest = compute_transaction_digest(transaction)
        outcome_json, outcome_digest = _canonical(outcome)
        with self.transaction():
            existing = self.get_transaction(transaction.project_id, transaction.transaction_id)
            if existing is not None:
                if existing.digest != digest or existing.outcome != outcome:
                    raise InsertConflictError("a different transaction exists under this ID")
                return
            self._connection.execute(
                "INSERT INTO program_transactions(project_id, transaction_id,"
                " project_behavior_id, status, body_json, digest, outcome_json,"
                " outcome_digest, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    transaction.project_id,
                    transaction.transaction_id,
                    transaction.project_behavior_id,
                    outcome.status,
                    body,
                    digest,
                    outcome_json,
                    outcome_digest,
                    self._clock(),
                ),
            )

    def list_transactions(self, project_id: str, behavior_id: str) -> tuple[StoredTransaction, ...]:
        rows = self._query(
            "SELECT body_json, digest, outcome_json, outcome_digest FROM program_transactions"
            " WHERE project_id = ? AND project_behavior_id = ? ORDER BY rowid",
            (project_id, behavior_id),
        )
        return tuple(self._transaction(row) for row in rows)

    # Promotions and evidence pins ----------------------------------------------------
    def record_promotion(self, record: PromotionRecord) -> None:
        record = PromotionRecord.model_validate(record)
        body, digest = _canonical(_dump(record, exclude=_PROMOTION_EXCLUDE))
        with self.transaction():
            existing = self.get_promotion(record.project_id, record.promotion_id)
            if existing is not None:
                if existing != record:
                    raise InsertConflictError("a different promotion exists under this ID")
                return
            self._connection.execute(
                "INSERT INTO program_promotions(project_id, promotion_id, project_behavior_id,"
                " run_id, run_withdrawn, body_json, digest, recorded_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.project_id,
                    record.promotion_id,
                    record.project_behavior_id,
                    record.run_id,
                    int(record.run_withdrawn),
                    body,
                    digest,
                    self._clock(),
                ),
            )
            for position, ref in enumerate(record.evidence_refs):
                self._connection.execute(
                    "INSERT INTO program_evidence_pins(project_id, promotion_id, position,"
                    " kind, record_id, digest, status, availability, run_id)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        record.project_id,
                        record.promotion_id,
                        position,
                        ref.kind,
                        ref.record_id,
                        ref.digest,
                        ref.status,
                        ref.availability,
                        ref.run_id if ref.run_id is not None else record.run_id,
                    ),
                )

    def _pins(self, project_id: str, promotion_id: str) -> tuple[EvidenceReference, ...]:
        rows = self._query(
            "SELECT kind, record_id, digest, status, availability, run_id"
            " FROM program_evidence_pins WHERE project_id = ? AND promotion_id = ?"
            " ORDER BY position",
            (project_id, promotion_id),
        )
        return tuple(
            _decode(
                lambda row=row: EvidenceReference(
                    kind=row[0],
                    record_id=row[1],
                    digest=row[2],
                    status=row[3],
                    availability=row[4],
                    run_id=row[5],
                ),
                "evidence pin",
            )
            for row in rows
        )

    def get_promotion(self, project_id: str, promotion_id: str) -> PromotionRecord | None:
        row = self._one(
            "SELECT project_id, promotion_id, run_id, run_withdrawn, body_json, digest"
            " FROM program_promotions WHERE project_id = ? AND promotion_id = ?",
            (project_id, promotion_id),
        )
        return None if row is None else self._promotion(row)

    def list_promotions(
        self, project_id: str, behavior_id: str | None = None
    ) -> tuple[PromotionRecord, ...]:
        sql = (
            "SELECT project_id, promotion_id, run_id, run_withdrawn, body_json, digest"
            " FROM program_promotions WHERE project_id = ?"
        )
        params: tuple[Any, ...] = (project_id,)
        if behavior_id is not None:
            sql += " AND project_behavior_id = ?"
            params += (behavior_id,)
        rows = self._query(sql + " ORDER BY recorded_at, rowid", params)
        return tuple(self._promotion(row) for row in rows)

    def _promotion(self, row: tuple[Any, ...]) -> PromotionRecord:
        project_id, promotion_id, run_id, run_withdrawn, body_json, digest = row
        body = _decode(lambda: json.loads(body_json), "promotion")
        if program_digest(body) != digest:
            raise IntegrityViolation("promotion digest does not match")
        evidence = tuple(
            ref.model_copy(update={"run_id": None}) for ref in self._pins(project_id, promotion_id)
        )
        return _decode(
            lambda: PromotionRecord.model_validate(
                {
                    **body,
                    "runId": run_id,
                    "runWithdrawn": bool(run_withdrawn),
                    "evidenceRefs": evidence,
                }
            ),
            "promotion",
        )

    def withdraw_run_evidence(self, run_id: str) -> int:
        with self.transaction():
            return withdraw_run(self._connection, run_id, clock=self._clock)

    # Reconciliation ------------------------------------------------------------------
    def record_reconciliation(self, run: ReconciliationRun) -> None:
        run = ReconciliationRun.model_validate(run)
        body, digest = _canonical(_dump(run, exclude={"run_id"}))
        with self.transaction():
            existing = self.get_reconciliation(run.project_id, run.reconciliation_id)
            if existing is not None:
                if existing.model_copy(update={"run_id": None}) != run.model_copy(
                    update={"run_id": None}
                ):
                    raise InsertConflictError("a different reconciliation exists under this ID")
                return
            self._connection.execute(
                "INSERT INTO program_reconciliation_runs(project_id, reconciliation_id,"
                " attachment_id, run_id, comparison_content_sha, body_json, digest,"
                " recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run.project_id,
                    run.reconciliation_id,
                    run.attachment_id,
                    run.run_id,
                    run.comparison_content_sha,
                    body,
                    digest,
                    self._clock(),
                ),
            )
            for candidate in run.candidates:
                candidate_json, candidate_digest = _canonical(candidate)
                self._connection.execute(
                    "INSERT INTO program_reconciliation_candidates(project_id,"
                    " reconciliation_id, candidate_id, kind, initial_status, body_json, digest)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        run.project_id,
                        run.reconciliation_id,
                        candidate.candidate_id,
                        candidate.kind,
                        candidate.status,
                        candidate_json,
                        candidate_digest,
                    ),
                )

    def get_reconciliation(
        self, project_id: str, reconciliation_id: str
    ) -> ReconciliationRun | None:
        row = self._one(
            "SELECT project_id, reconciliation_id, run_id, body_json, digest"
            " FROM program_reconciliation_runs WHERE project_id = ? AND reconciliation_id = ?",
            (project_id, reconciliation_id),
        )
        return None if row is None else self._reconciliation(row)

    def list_reconciliations(self, project_id: str) -> tuple[ReconciliationRun, ...]:
        rows = self._query(
            "SELECT project_id, reconciliation_id, run_id, body_json, digest"
            " FROM program_reconciliation_runs WHERE project_id = ? ORDER BY recorded_at, rowid",
            (project_id,),
        )
        return tuple(self._reconciliation(row) for row in rows)

    def _reconciliation(self, row: tuple[Any, ...]) -> ReconciliationRun:
        project_id, reconciliation_id, run_id, body_json, digest = row
        body = _decode(lambda: json.loads(body_json), "reconciliation")
        if program_digest(body) != digest:
            raise IntegrityViolation("reconciliation digest does not match")
        run = _decode(
            lambda: ReconciliationRun.model_validate({**body, "runId": run_id}), "reconciliation"
        )
        stored = self._query(
            "SELECT body_json, digest FROM program_reconciliation_candidates"
            " WHERE project_id = ? AND reconciliation_id = ? ORDER BY rowid",
            (project_id, reconciliation_id),
        )
        candidates = []
        for candidate_json, candidate_digest in stored:
            candidate = _decode(
                lambda value=candidate_json: ReconciliationCandidate.model_validate_json(value),
                "reconciliation candidate",
            )
            if program_digest(candidate) != candidate_digest:
                raise IntegrityViolation("reconciliation candidate digest does not match")
            candidates.append(candidate)
        if tuple(candidates) != run.candidates:
            raise IntegrityViolation("reconciliation candidates do not match their run")
        return run

    def record_resolution(self, resolution: AmbiguityResolution) -> None:
        resolution = AmbiguityResolution.model_validate(resolution)
        body, digest = _canonical(resolution)
        with self.transaction():
            run = self._one(
                "SELECT project_id FROM program_reconciliation_runs WHERE reconciliation_id = ?",
                (resolution.reconciliation_id,),
            )
            if run is None:
                raise NotFoundError("unknown reconciliation")
            existing = self._one(
                "SELECT digest FROM program_ambiguity_resolutions WHERE project_id = ?"
                " AND resolution_id = ?",
                (run[0], resolution.resolution_id),
            )
            if existing is not None:
                if existing[0] != digest:
                    raise InsertConflictError("a different resolution exists under this ID")
                return
            try:
                self._connection.execute(
                    "INSERT INTO program_ambiguity_resolutions(project_id, resolution_id,"
                    " reconciliation_id, candidate_id, body_json, digest, recorded_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        run[0],
                        resolution.resolution_id,
                        resolution.reconciliation_id,
                        resolution.candidate_id,
                        body,
                        digest,
                        self._clock(),
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise InsertConflictError("candidate is already resolved") from error

    def list_resolutions(
        self, project_id: str, reconciliation_id: str | None = None
    ) -> tuple[AmbiguityResolution, ...]:
        sql = "SELECT body_json, digest FROM program_ambiguity_resolutions WHERE project_id = ?"
        params: tuple[Any, ...] = (project_id,)
        if reconciliation_id is not None:
            sql += " AND reconciliation_id = ?"
            params += (reconciliation_id,)
        resolutions = []
        for body_json, digest in self._query(sql + " ORDER BY recorded_at, rowid", params):
            resolution = _decode(
                lambda value=body_json: AmbiguityResolution.model_validate_json(value),
                "resolution",
            )
            if program_digest(resolution) != digest:
                raise IntegrityViolation("resolution digest does not match")
            resolutions.append(resolution)
        return tuple(resolutions)

    # Comparisons and coverage --------------------------------------------------------
    def put_comparison(self, comparison: SemanticComparison) -> None:
        comparison = SemanticComparison.model_validate(comparison)
        body, digest = _canonical(comparison)
        with self.transaction():
            existing = self._one(
                "SELECT digest FROM program_semantic_comparisons WHERE project_id = ?"
                " AND comparison_id = ?",
                (comparison.project_id, comparison.comparison_id),
            )
            if existing is not None:
                if existing[0] != digest:
                    raise InsertConflictError("a different comparison exists under this ID")
                return
            self._connection.execute(
                "INSERT INTO program_semantic_comparisons(project_id, comparison_id,"
                " project_behavior_id, body_json, digest, recorded_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    comparison.project_id,
                    comparison.comparison_id,
                    comparison.project_behavior_id,
                    body,
                    digest,
                    self._clock(),
                ),
            )

    def get_comparison(self, project_id: str, comparison_id: str) -> SemanticComparison | None:
        row = self._one(
            "SELECT body_json, digest FROM program_semantic_comparisons WHERE project_id = ?"
            " AND comparison_id = ?",
            (project_id, comparison_id),
        )
        if row is None:
            return None
        comparison = _decode(
            lambda: SemanticComparison.model_validate_json(row[0]), "semantic comparison"
        )
        if program_digest(comparison) != row[1]:
            raise IntegrityViolation("semantic comparison digest does not match")
        return comparison

    def put_coverage(self, run_id: str, coverage: SnapshotCoverage) -> str:
        coverage = SnapshotCoverage.model_validate(coverage)
        digest = compute_coverage_digest(coverage)
        self._execute(
            "INSERT OR IGNORE INTO program_snapshot_coverage(run_id, digest, body_json,"
            " recorded_at) VALUES (?, ?, ?, ?)",
            (run_id, digest, program_json(coverage), self._clock()),
        )
        return digest

    def coverage_for_run(self, run_id: str) -> SnapshotCoverage | None:
        """The most recent coverage recorded for one run (the analyzed head snapshot)."""

        row = self._one(
            "SELECT digest FROM program_snapshot_coverage WHERE run_id = ?"
            " ORDER BY recorded_at DESC, rowid DESC LIMIT 1",
            (run_id,),
        )
        return None if row is None else self.get_coverage(row[0])

    def get_coverage(self, digest: str) -> SnapshotCoverage | None:
        row = self._one(
            "SELECT body_json FROM program_snapshot_coverage WHERE digest = ? LIMIT 1", (digest,)
        )
        if row is None:
            return None
        coverage = _decode(lambda: SnapshotCoverage.model_validate_json(row[0]), "coverage")
        if compute_coverage_digest(coverage) != digest:
            raise IntegrityViolation("coverage digest does not match")
        return coverage

    # Publication ---------------------------------------------------------------------
    def get_publication(self, idempotency_key: str) -> PublicationRecord | None:
        row = self._one(
            "SELECT body_json, state FROM program_publication_records WHERE idempotency_key = ?",
            (idempotency_key,),
        )
        return None if row is None else self._publication(row)

    @staticmethod
    def _publication(row: tuple[Any, ...]) -> PublicationRecord:
        record = _decode(
            lambda: PublicationRecord.model_validate_json(row[0]), "publication record"
        )
        if record.state != row[1]:
            raise IntegrityViolation("publication record state column does not match")
        return record

    def save_publication(self, record: PublicationRecord) -> None:
        record = PublicationRecord.model_validate(record)
        body = program_json(record)
        target_json, target_digest = _canonical(record.target)
        now = self._clock()
        with self.transaction():
            self._connection.execute(
                "INSERT OR IGNORE INTO program_publication_targets(project_id, target_id,"
                " attachment_id, body_json, digest, recorded_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    record.project_id,
                    record.target_id,
                    record.target.attachment_id,
                    target_json,
                    target_digest,
                    now,
                ),
            )
            existing = self.get_publication(record.idempotency_key)
            if existing is None:
                self._connection.execute(
                    "INSERT INTO program_publication_records(idempotency_key, project_id,"
                    " target_id, semantic_comparison_id, behavior_revision, artifact_kind,"
                    " state, body_json, recorded_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        record.idempotency_key,
                        record.project_id,
                        record.target_id,
                        record.semantic_comparison_id,
                        record.behavior_revision,
                        record.artifact_kind,
                        record.state,
                        body,
                        now,
                        now,
                    ),
                )
                return
            identity = (
                "project_id",
                "target_id",
                "semantic_comparison_id",
                "behavior_revision",
                "artifact_kind",
            )
            if any(getattr(existing, name) != getattr(record, name) for name in identity):
                raise InsertConflictError("publication identity cannot change")
            self._connection.execute(
                "UPDATE program_publication_records SET state = ?, body_json = ?,"
                " updated_at = ? WHERE idempotency_key = ?",
                (record.state, body, now, record.idempotency_key),
            )

    def list_publications(
        self, project_id: str, target_id: str | None = None
    ) -> tuple[PublicationRecord, ...]:
        sql = "SELECT body_json, state FROM program_publication_records WHERE project_id = ?"
        params: tuple[Any, ...] = (project_id,)
        if target_id is not None:
            sql += " AND target_id = ?"
            params += (target_id,)
        rows = self._query(sql + " ORDER BY recorded_at, rowid", params)
        return tuple(self._publication(row) for row in rows)

    def record_attempt(self, attempt: PublicationAttempt) -> None:
        attempt = PublicationAttempt.model_validate(attempt)
        with self.transaction():
            row = self._one(
                "SELECT project_id FROM program_publication_records WHERE idempotency_key = ?",
                (attempt.idempotency_key,),
            )
            if row is None:
                raise NotFoundError("unknown publication record")
            self._connection.execute(
                "INSERT OR REPLACE INTO program_publication_attempts(attempt_id,"
                " idempotency_key, project_id, body_json, recorded_at) VALUES (?, ?, ?, ?, ?)",
                (
                    attempt.attempt_id,
                    attempt.idempotency_key,
                    row[0],
                    program_json(attempt),
                    self._clock(),
                ),
            )

    def list_attempts(self, idempotency_key: str) -> tuple[PublicationAttempt, ...]:
        rows = self._query(
            "SELECT body_json FROM program_publication_attempts WHERE idempotency_key = ?"
            " ORDER BY recorded_at, rowid",
            (idempotency_key,),
        )
        return tuple(
            _decode(lambda value=row[0]: PublicationAttempt.model_validate_json(value), "attempt")
            for row in rows
        )

    # Events --------------------------------------------------------------------------
    def append_event(
        self, project_id: str, event_type: ProjectEventType, payload: dict[str, Any]
    ) -> ProjectEvent:
        with self.transaction():
            return append_project_event(
                self._connection, project_id, event_type, payload, clock=self._clock
            )

    def list_events(self, project_id: str) -> tuple[ProjectEvent, ...]:
        rows = self._query(
            "SELECT project_id, sequence, event_type, payload_json, previous_hash, event_hash"
            " FROM project_events WHERE project_id = ? ORDER BY sequence",
            (project_id,),
        )
        events = [_event_from_row(row) for row in rows]
        try:
            verify_event_chain(events)
        except ValueError as error:
            raise IntegrityViolation("project event chain is broken") from error
        return tuple(events)


# Module-level helpers shared with run and project deletion ------------------------------
def _event_from_row(row: tuple[Any, ...]) -> ProjectEvent:
    project_id, sequence, event_type, payload_json, previous_hash, event_hash = row
    return _decode(
        lambda: ProjectEvent(
            project_id=project_id,
            sequence=sequence,
            event_type=event_type,
            payload=json.loads(payload_json),
            previous_hash=previous_hash,
            event_hash=event_hash,
        ),
        "project event",
    )


def append_project_event(
    connection: sqlite3.Connection,
    project_id: str,
    event_type: ProjectEventType,
    payload: dict[str, Any],
    *,
    clock: Callable[[], str] = _now,
) -> ProjectEvent:
    """Append one chained event; the caller holds the write transaction."""

    row = connection.execute(
        "SELECT project_id, sequence, event_type, payload_json, previous_hash, event_hash"
        " FROM project_events WHERE project_id = ? ORDER BY sequence DESC LIMIT 1",
        (project_id,),
    ).fetchone()
    previous = None if row is None else _event_from_row(tuple(row))
    event = next_project_event(project_id, previous, event_type, payload)
    connection.execute(
        "INSERT INTO project_events(project_id, sequence, event_type, payload_json,"
        " previous_hash, event_hash, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            project_id,
            event.sequence,
            event.event_type,
            program_json(event.payload),
            event.previous_hash,
            event.event_hash,
            clock(),
        ),
    )
    return event


def withdraw_run(
    connection: sqlite3.Connection, run_id: str, *, clock: Callable[[], str] = _now
) -> int:
    """Tombstone one run's references inside the caller's transaction.

    Promotions keep their revision, digest, and lineage but lose the run ID; pinned evidence
    turns ``withdrawn`` (ID, digest, and status survive); reconciliation runs drop the run
    ID; the run's snapshot coverage bodies are deleted. One ``evidence_withdrawn`` event is
    appended per affected project. Returns the number of withdrawn evidence pins.
    """

    present = {
        str(row[0])
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    if "program_promotions" not in present:
        return 0
    projects = {
        str(row[0])
        for row in connection.execute(
            "SELECT project_id FROM program_promotions WHERE run_id = ?"
            " UNION SELECT project_id FROM program_reconciliation_runs WHERE run_id = ?",
            (run_id, run_id),
        )
    }
    pins = connection.execute(
        "UPDATE program_evidence_pins SET availability = 'withdrawn', run_id = NULL"
        " WHERE run_id = ?",
        (run_id,),
    ).rowcount
    promotions = connection.execute(
        "UPDATE program_promotions SET run_id = NULL, run_withdrawn = 1 WHERE run_id = ?",
        (run_id,),
    ).rowcount
    reconciliations = connection.execute(
        "UPDATE program_reconciliation_runs SET run_id = NULL WHERE run_id = ?", (run_id,)
    ).rowcount
    connection.execute("DELETE FROM program_snapshot_coverage WHERE run_id = ?", (run_id,))
    for project_id in sorted(projects):
        append_project_event(
            connection,
            project_id,
            "evidence_withdrawn",
            {
                "withdrawnPins": int(pins or 0),
                "withdrawnPromotions": int(promotions or 0),
                "withdrawnReconciliations": int(reconciliations or 0),
            },
            clock=clock,
        )
    return int(pins or 0)


__all__ = [
    "PROGRAM_GLOBAL_TABLES",
    "PROGRAM_TABLES",
    "PROJECT_DELETE_ORDER",
    "SQLiteProgramStore",
    "append_project_event",
    "withdraw_run",
]
