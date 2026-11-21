"""In-memory test double for the program store and event sink.

Test support only: production composition (``apps/api``) and every backend package are
barred from importing ``tests`` by the architecture tests, so this fake can never be wired
as a production store. It honours the same insert-once, compare-and-swap, and atomic
``transaction()`` semantics as the SQLite store; the shared store contract tests run
against both.
"""

from __future__ import annotations

import copy
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from speccircuit_core.program import (
    AccessStatus,
    AmbiguityResolution,
    BehaviorCommandTransaction,
    BehaviorPointer,
    BehaviorRevisionRecord,
    PointerKind,
    PointerMove,
    ProjectBehaviorRef,
    ProjectEvent,
    ProjectEventType,
    ProjectRef,
    PromotionRecord,
    PublicationAttempt,
    PublicationRecord,
    ReconciliationRun,
    RepositoryAttachment,
    SemanticComparison,
    SnapshotCoverage,
    TransactionOutcome,
    compute_coverage_digest,
    compute_transaction_digest,
    next_project_event,
)
from speccircuit_program.ports import (
    InsertConflictError,
    NotFoundError,
    PointerConflictError,
    StoredTransaction,
)

TEST_ONLY = True


class InMemoryProgramStore:
    """Dictionary-backed store; ``transaction()`` snapshots and restores on failure."""

    def __init__(self) -> None:
        self._state: dict[str, Any] = {
            "projects": {},
            "attachments": {},
            "behaviors": {},
            "revisions": {},
            "revision_order": [],
            "pointers": {},
            "pointer_history": [],
            "transactions": {},
            "transaction_order": [],
            "promotions": {},
            "withdrawn_runs": set(),
            "reconciliations": {},
            "resolutions": [],
            "comparisons": {},
            "coverage": {},
            "publications": {},
            "attempts": [],
            "events": {},
        }
        self._depth = 0

    @contextmanager
    def transaction(self) -> Iterator[None]:
        if self._depth:
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
            return
        snapshot = copy.deepcopy(self._state)
        self._depth = 1
        try:
            yield
        except BaseException:
            self._state = snapshot
            raise
        finally:
            self._depth = 0

    # Projects and attachments -------------------------------------------------------
    def create_project(self, project: ProjectRef) -> None:
        self._insert_once("projects", project.project_id, project)

    def get_project(self, project_id: str) -> ProjectRef | None:
        return self._state["projects"].get(project_id)

    def list_projects(self) -> tuple[ProjectRef, ...]:
        return tuple(self._state["projects"].values())

    def add_attachment(self, attachment: RepositoryAttachment) -> None:
        if attachment.project_id not in self._state["projects"]:
            raise NotFoundError("unknown project")
        self._insert_once("attachments", attachment.attachment_id, attachment)

    def get_attachment(self, attachment_id: str) -> RepositoryAttachment | None:
        return self._state["attachments"].get(attachment_id)

    def list_attachments(self, project_id: str) -> tuple[RepositoryAttachment, ...]:
        return tuple(a for a in self._state["attachments"].values() if a.project_id == project_id)

    def set_attachment_access(
        self, attachment_id: str, status: AccessStatus
    ) -> RepositoryAttachment:
        current = self._require("attachments", attachment_id)
        updated = current.model_copy(update={"access_status": status})
        self._state["attachments"][attachment_id] = RepositoryAttachment.model_validate(updated)
        return updated

    def set_attachment_publication(
        self, attachment_id: str, *, enabled: bool, publish_grant_ref: str | None
    ) -> RepositoryAttachment:
        current = self._require("attachments", attachment_id)
        updated = RepositoryAttachment.model_validate(
            current.model_copy(
                update={"publication_enabled": enabled, "publish_grant_ref": publish_grant_ref}
            )
        )
        self._state["attachments"][attachment_id] = updated
        return updated

    # Behaviors and revisions ---------------------------------------------------------
    def ensure_behavior(self, behavior: ProjectBehaviorRef) -> bool:
        key = (behavior.project_id, behavior.project_behavior_id)
        if key in self._state["behaviors"]:
            return False
        attachment = self._state["attachments"].get(behavior.attachment_id)
        if attachment is None or attachment.project_id != behavior.project_id:
            raise NotFoundError("unknown project or attachment")
        self._state["behaviors"][key] = behavior
        return True

    def get_behavior(self, project_id: str, behavior_id: str) -> ProjectBehaviorRef | None:
        return self._state["behaviors"].get((project_id, behavior_id))

    def list_behaviors(self, project_id: str) -> tuple[ProjectBehaviorRef, ...]:
        return tuple(b for (p, _), b in self._state["behaviors"].items() if p == project_id)

    def set_behavior_retired(self, project_id: str, behavior_id: str, retired: bool) -> None:
        current = self._require("behaviors", (project_id, behavior_id))
        self._state["behaviors"][(project_id, behavior_id)] = current.model_copy(
            update={"retired": retired}
        )

    def insert_revision(self, record: BehaviorRevisionRecord) -> bool:
        key = (record.project_id, record.project_behavior_id, record.behavior_revision)
        if (record.project_id, record.project_behavior_id) not in self._state["behaviors"]:
            raise NotFoundError("unknown project behavior")
        existing = self._state["revisions"].get(key)
        if existing is not None:
            if existing.body_digest != record.body_digest:
                raise InsertConflictError("a different body exists for this revision")
            return False
        self._state["revisions"][key] = record
        self._state["revision_order"].append(key)
        return True

    def get_revision(
        self, project_id: str, behavior_id: str, revision: str
    ) -> BehaviorRevisionRecord | None:
        record = self._state["revisions"].get((project_id, behavior_id, revision))
        return None if record is None else self._with_evidence_state(record)

    def list_revisions(
        self, project_id: str, behavior_id: str
    ) -> tuple[BehaviorRevisionRecord, ...]:
        return tuple(
            self._with_evidence_state(self._state["revisions"][key])
            for key in self._state["revision_order"]
            if key[:2] == (project_id, behavior_id)
        )

    # Pointers ------------------------------------------------------------------------
    def get_pointer(
        self, project_id: str, behavior_id: str, kind: PointerKind
    ) -> BehaviorPointer | None:
        return self._state["pointers"].get((project_id, behavior_id, kind))

    def move_pointer(self, move: PointerMove) -> BehaviorPointer:
        key = (move.project_id, move.project_behavior_id, move.kind)
        if (move.project_id, move.project_behavior_id, move.revision) not in self._state[
            "revisions"
        ]:
            raise NotFoundError("pointer target revision does not exist")
        current = self._state["pointers"].get(key)
        current_state = (None, 0) if current is None else (current.revision, current.version)
        if current_state != (move.expected_revision, move.expected_version):
            raise PointerConflictError("pointer moved since it was read")
        pointer = BehaviorPointer(
            project_id=move.project_id,
            project_behavior_id=move.project_behavior_id,
            kind=move.kind,
            revision=move.revision,
            version=move.new_version,
        )
        self._state["pointers"][key] = pointer
        self._state["pointer_history"].append(move)
        return pointer

    def pointer_history(self, project_id: str, behavior_id: str) -> tuple[PointerMove, ...]:
        return tuple(
            move
            for move in self._state["pointer_history"]
            if (move.project_id, move.project_behavior_id) == (project_id, behavior_id)
        )

    # Transactions and promotions -----------------------------------------------------
    def get_transaction(self, project_id: str, transaction_id: str) -> StoredTransaction | None:
        return self._state["transactions"].get((project_id, transaction_id))

    def record_transaction(
        self, transaction: BehaviorCommandTransaction, outcome: TransactionOutcome
    ) -> None:
        key = (transaction.project_id, transaction.transaction_id)
        digest = compute_transaction_digest(transaction)
        existing = self._state["transactions"].get(key)
        if existing is not None:
            if existing.digest != digest or existing.outcome != outcome:
                raise InsertConflictError("a different transaction exists under this ID")
            return
        self._state["transactions"][key] = StoredTransaction(transaction, digest, outcome)
        self._state["transaction_order"].append(key)

    def list_transactions(self, project_id: str, behavior_id: str) -> tuple[StoredTransaction, ...]:
        stored = (self._state["transactions"][key] for key in self._state["transaction_order"])
        return tuple(
            item
            for item in stored
            if item.transaction.project_id == project_id
            and item.transaction.project_behavior_id == behavior_id
        )

    def record_promotion(self, record: PromotionRecord) -> None:
        self._insert_once("promotions", (record.project_id, record.promotion_id), record)

    def get_promotion(self, project_id: str, promotion_id: str) -> PromotionRecord | None:
        record = self._state["promotions"].get((project_id, promotion_id))
        return None if record is None else self._promotion_with_evidence_state(record)

    def list_promotions(
        self, project_id: str, behavior_id: str | None = None
    ) -> tuple[PromotionRecord, ...]:
        return tuple(
            self._promotion_with_evidence_state(record)
            for (p, _), record in self._state["promotions"].items()
            if p == project_id
            and (behavior_id is None or record.project_behavior_id == behavior_id)
        )

    def withdraw_run_evidence(self, run_id: str) -> int:
        affected = sum(
            len(record.evidence_refs)
            for record in self._state["promotions"].values()
            if record.run_id == run_id
        )
        self._state["withdrawn_runs"].add(run_id)
        return affected

    # Reconciliation ------------------------------------------------------------------
    def record_reconciliation(self, run: ReconciliationRun) -> None:
        self._insert_once("reconciliations", (run.project_id, run.reconciliation_id), run)

    def get_reconciliation(
        self, project_id: str, reconciliation_id: str
    ) -> ReconciliationRun | None:
        return self._state["reconciliations"].get((project_id, reconciliation_id))

    def list_reconciliations(self, project_id: str) -> tuple[ReconciliationRun, ...]:
        return tuple(
            run for (p, _), run in self._state["reconciliations"].items() if p == project_id
        )

    def record_resolution(self, resolution: AmbiguityResolution) -> None:
        for existing in self._state["resolutions"]:
            if existing.resolution_id == resolution.resolution_id:
                if existing != resolution:
                    raise InsertConflictError("a different resolution exists under this ID")
                return
            if (existing.reconciliation_id, existing.candidate_id) == (
                resolution.reconciliation_id,
                resolution.candidate_id,
            ):
                raise InsertConflictError("candidate is already resolved")
        self._state["resolutions"].append(resolution)

    def list_resolutions(
        self, project_id: str, reconciliation_id: str | None = None
    ) -> tuple[AmbiguityResolution, ...]:
        runs = {rid for (p, rid) in self._state["reconciliations"] if p == project_id}
        return tuple(
            res
            for res in self._state["resolutions"]
            if res.reconciliation_id in runs
            and (reconciliation_id is None or res.reconciliation_id == reconciliation_id)
        )

    # Comparisons and coverage --------------------------------------------------------
    def put_comparison(self, comparison: SemanticComparison) -> None:
        self._insert_once(
            "comparisons", (comparison.project_id, comparison.comparison_id), comparison
        )

    def get_comparison(self, project_id: str, comparison_id: str) -> SemanticComparison | None:
        return self._state["comparisons"].get((project_id, comparison_id))

    def put_coverage(self, run_id: str, coverage: SnapshotCoverage) -> str:
        digest = compute_coverage_digest(coverage)
        self._state["coverage"].setdefault(digest, (run_id, coverage))
        return digest

    def get_coverage(self, digest: str) -> SnapshotCoverage | None:
        item = self._state["coverage"].get(digest)
        return None if item is None else item[1]

    # Publication ---------------------------------------------------------------------
    def get_publication(self, idempotency_key: str) -> PublicationRecord | None:
        return self._state["publications"].get(idempotency_key)

    def save_publication(self, record: PublicationRecord) -> None:
        self._state["publications"][record.idempotency_key] = PublicationRecord.model_validate(
            record
        )

    def list_publications(
        self, project_id: str, target_id: str | None = None
    ) -> tuple[PublicationRecord, ...]:
        return tuple(
            r
            for r in self._state["publications"].values()
            if r.project_id == project_id and (target_id is None or r.target_id == target_id)
        )

    def record_attempt(self, attempt: PublicationAttempt) -> None:
        self._state["attempts"].append(attempt)

    def list_attempts(self, idempotency_key: str) -> tuple[PublicationAttempt, ...]:
        return tuple(a for a in self._state["attempts"] if a.idempotency_key == idempotency_key)

    # Events --------------------------------------------------------------------------
    def append_event(
        self, project_id: str, event_type: ProjectEventType, payload: dict[str, Any]
    ) -> ProjectEvent:
        events = self._state["events"].setdefault(project_id, [])
        event = next_project_event(project_id, events[-1] if events else None, event_type, payload)
        events.append(event)
        return event

    def list_events(self, project_id: str) -> tuple[ProjectEvent, ...]:
        return tuple(self._state["events"].get(project_id, ()))

    # Helpers -------------------------------------------------------------------------
    def _insert_once(self, table: str, key: object, value: Any) -> None:
        existing = self._state[table].get(key)
        if existing is not None:
            if existing != value:
                raise InsertConflictError(f"a different {table} record exists under this ID")
            return
        self._state[table][key] = value

    def _require(self, table: str, key: object) -> Any:
        value = self._state[table].get(key)
        if value is None:
            raise NotFoundError(f"unknown {table} record")
        return value

    def _with_evidence_state(self, record: BehaviorRevisionRecord) -> BehaviorRevisionRecord:
        promotion = (
            None
            if record.promotion_id is None
            else self._state["promotions"].get((record.project_id, record.promotion_id))
        )
        if promotion is None or promotion.run_id not in self._state["withdrawn_runs"]:
            return record
        return record.model_copy(
            update={"evidence_refs": tuple(ref.withdrawn() for ref in record.evidence_refs)}
        )

    def _promotion_with_evidence_state(self, record: PromotionRecord) -> PromotionRecord:
        if record.run_id not in self._state["withdrawn_runs"]:
            return record
        return record.model_copy(
            update={
                "run_id": None,
                "run_withdrawn": True,
                "evidence_refs": tuple(ref.withdrawn() for ref in record.evidence_refs),
            }
        )


class StaticReviews:
    """``ReviewedComparisonSource`` over an in-memory map of reviewed comparisons."""

    def __init__(self) -> None:
        self._items: dict[tuple[str, str], Any] = {}

    def add(self, reviewed: Any) -> Any:
        self._items[(reviewed.run_id, reviewed.content_sha)] = reviewed
        return reviewed

    def load(self, run_id: str, content_sha: str) -> Any:
        return self._items.get((run_id, content_sha))


class StaticEvidence:
    """``EvidenceSource`` returning fixed references per (run, item)."""

    def __init__(self) -> None:
        self._refs: dict[tuple[str, str], tuple[Any, ...]] = {}
        self.calls = 0

    def set(self, run_id: str, item_id: str, refs: tuple[Any, ...]) -> None:
        self._refs[(run_id, item_id)] = refs

    def evidence_for_item(self, run_id: str, content_sha: str, item_id: str) -> tuple[Any, ...]:
        self.calls += 1
        return self._refs.get((run_id, item_id), ())


class FakePublicationPort:
    """Provider double that locates its own objects like the real adapters do.

    Comments are keyed by (target, marker) and reports by (head, external_id), so a retry
    after a lost acknowledgement updates the existing object instead of duplicating it.
    """

    def __init__(self, head: str | None = None) -> None:
        self.head = head
        self.comments: dict[tuple[str, str], dict[str, Any]] = {}
        self.reports: dict[tuple[str, str], dict[str, Any]] = {}
        self.creates = 0
        self.updates = 0
        self.superseded: list[tuple[str, str]] = []
        self.calls: list[str] = []
        self.fail_with: Exception | None = None
        self._next = 100

    def _object_id(self) -> str:
        self._next += 1
        return str(self._next)

    def current_head(self, target: Any) -> str:
        self.calls.append("current_head")
        return self.head if self.head is not None else target.head_revision

    def upsert_comment(self, target: Any, marker: str, payload: Any) -> Any:
        from speccircuit_core.program import ProviderObjectRef

        self.calls.append("upsert_comment")
        if self.fail_with is not None:
            raise self.fail_with
        key = (target.target_id, marker)
        existing = self.comments.get(key)
        if existing is None:
            self.creates += 1
            existing = {"id": self._object_id()}
            self.comments[key] = existing
        else:
            self.updates += 1
        existing.update(title=payload.title, body=payload.body, summary=payload.summary)
        return ProviderObjectRef(kind="comment", object_id=existing["id"])

    def upsert_report(self, target: Any, external_id: str, payload: Any) -> Any:
        from speccircuit_core.program import ProviderObjectRef

        self.calls.append("upsert_report")
        if self.fail_with is not None:
            raise self.fail_with
        key = (target.head_revision, external_id)
        existing = self.reports.get(key)
        if existing is None:
            self.creates += 1
            existing = {"id": self._object_id()}
            self.reports[key] = existing
        else:
            self.updates += 1
        existing.update(
            title=payload.title,
            body=payload.body,
            summary=payload.summary,
            conclusion=payload.conclusion,
            kind=payload.artifact_kind,
        )
        return ProviderObjectRef(kind="check_run", object_id=existing["id"])

    def list_owned_objects(self, target: Any) -> tuple[Any, ...]:
        return ()

    def mark_superseded(self, target: Any, obj: Any, successor_marker: str) -> None:
        self.calls.append("mark_superseded")
        self.superseded.append((obj.object_id, successor_marker))
        for report in self.reports.values():
            if report["id"] == obj.object_id:
                report["title"] = f"Superseded by {successor_marker}"


class StaticPublishers:
    """``PublisherResolver`` returning one port for attachments with a publish grant."""

    def __init__(self, port: Any) -> None:
        self.port = port
        self.calls = 0

    def for_attachment(self, attachment: Any) -> Any:
        self.calls += 1
        return self.port if attachment.publish_grant_ref else None


class StaticGates:
    def __init__(self, summary: Any = None) -> None:
        self.value = summary

    def summary(self, run_id: str) -> Any:
        return self.value
