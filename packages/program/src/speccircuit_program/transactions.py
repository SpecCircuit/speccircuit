"""Corrective command transactions over a selected pointer revision.

One application service serves every surface (DRAKON, API, CLI, text). Validation runs the
whole transaction against an exact base revision; application yields exactly one new
revision or applies nothing. ``validate`` persists nothing. Re-submitting a
``transactionId`` with an identical body returns the recorded outcome; a different body
under the same ID is rejected. Pointer moves are compare-and-swap, so of two concurrent
transactions on the same base at most one succeeds.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from speccircuit_core.behavior import (
    MAX_BEHAVIOR_DEPTH,
    MAX_BEHAVIOR_STEPS,
    BehaviorCommandError,
    BehaviorModel,
    apply_corrective_commands,
    diff_behavior,
)
from speccircuit_core.behavior.inverse import CommandSynthesisError, synthesize_commands
from speccircuit_core.program import (
    ActorRef,
    BehaviorCommandTransaction,
    BehaviorPointer,
    PointerKind,
    PointerMove,
    TransactionOrigin,
    TransactionOutcome,
    TransactionRejectionCode,
    compute_transaction_digest,
    make_revision_record,
    replacement_policy_violation,
)

from .access import require_visible_behavior
from .errors import ProgramRefusal
from .locks import PROGRAM_WRITE_LOCK
from .ports import PointerConflictError, ProgramStore

FaultInjector = Callable[[str], None]


@dataclass(frozen=True, slots=True)
class _Prepared:
    outcome: TransactionOutcome
    pointer: BehaviorPointer | None
    base_pointer: BehaviorPointer | None
    result: BehaviorModel | None


def effective_pointer(
    store: ProgramStore, project_id: str, behavior_id: str, kind: PointerKind
) -> BehaviorPointer | None:
    """The pointer a transaction targets; ``desired`` starts from ``current`` until set."""

    pointer = store.get_pointer(project_id, behavior_id, kind)
    if pointer is None and kind == "desired":
        return store.get_pointer(project_id, behavior_id, "current")
    return pointer


def _classify(error: BehaviorCommandError) -> TransactionRejectionCode:
    if error.phase == "precondition":
        return "stale_base"
    if error.reason in {"unknown_step", "unknown_decision", "unknown_loop"}:
        return "unknown_target"
    if error.phase == "canonicalize":
        message = str(error)
        if f"maximum depth {MAX_BEHAVIOR_DEPTH}" in message:
            return "depth_limit"
        if f"maximum step count {MAX_BEHAVIOR_STEPS}" in message:
            return "step_limit"
    return "invalid_command"


class TransactionService:
    def __init__(
        self,
        store: ProgramStore,
        *,
        writes_enabled: bool = True,
        fault_injector: FaultInjector | None = None,
    ) -> None:
        self._store = store
        self._writes_enabled = writes_enabled
        self._fault = fault_injector

    # Public API ----------------------------------------------------------------------
    def validate(self, transaction: BehaviorCommandTransaction) -> TransactionOutcome:
        """Dry-run: the resulting revision digest and semantic diff, persisting nothing."""

        transaction = BehaviorCommandTransaction.model_validate(transaction)
        prepared = self._prepare(transaction)
        if prepared.outcome.status == "rejected":
            return prepared.outcome
        return prepared.outcome.model_copy(update={"status": "valid", "pointer_version": None})

    def apply(self, transaction: BehaviorCommandTransaction) -> TransactionOutcome:
        transaction = BehaviorCommandTransaction.model_validate(transaction)
        with PROGRAM_WRITE_LOCK:
            return self._apply_locked(transaction)

    def _apply_locked(self, transaction: BehaviorCommandTransaction) -> TransactionOutcome:
        digest = compute_transaction_digest(transaction)
        stored = self._store.get_transaction(transaction.project_id, transaction.transaction_id)
        if stored is not None:
            if stored.digest == digest:
                return stored.outcome
            return self._rejection(transaction, "transaction_id_conflict")
        if not self._writes_enabled:
            return self._rejection(transaction, "writes_disabled")

        prepared = self._prepare(transaction)
        if prepared.outcome.status == "rejected":
            if prepared.outcome.rejection_code in {"access_lost", "unknown_behavior"}:
                return prepared.outcome
            self._record_rejection(transaction, prepared.outcome)
            return prepared.outcome

        assert prepared.result is not None
        try:
            with self._store.transaction():
                outcome = self._commit(transaction, prepared)
        except PointerConflictError:
            outcome = self._rejection(transaction, "pointer_conflict")
            self._record_rejection(transaction, outcome)
        return outcome

    def build_undo(
        self,
        project_id: str,
        behavior_id: str,
        transaction_id: str,
        *,
        new_transaction_id: str,
        actor: ActorRef,
        origin: TransactionOrigin = "api",
    ) -> tuple[BehaviorCommandTransaction, bool]:
        """Return the inverse of an applied transaction and whether it is exact.

        The inverse is a new transaction against the revision the original produced. It is
        not applied here; callers validate and apply it like any other transaction.
        """

        require_visible_behavior(self._store, project_id, behavior_id)
        stored = self._store.get_transaction(project_id, transaction_id)
        if (
            stored is None
            or stored.transaction.project_behavior_id != behavior_id
            or stored.outcome.status != "applied"
            or stored.outcome.resulting_revision is None
        ):
            raise ProgramRefusal("unknown_transaction", "no applied transaction to undo")
        produced = self._store.get_revision(
            project_id, behavior_id, stored.outcome.resulting_revision
        )
        base = self._store.get_revision(project_id, behavior_id, stored.outcome.base_revision)
        if produced is None or base is None:
            raise ProgramRefusal("unknown_revision", "transaction revisions are missing")
        try:
            synthesized = synthesize_commands(
                produced.body, base.body, command_prefix=f"undo-{transaction_id}"[:100]
            )
        except CommandSynthesisError as error:
            raise ProgramRefusal("undo_unavailable", "transaction cannot be inverted") from error
        if not synthesized.commands:
            raise ProgramRefusal("undo_unavailable", "transaction made no semantic change")
        inverse = BehaviorCommandTransaction(
            transaction_id=new_transaction_id,
            project_id=project_id,
            project_behavior_id=behavior_id,
            base_revision=produced.behavior_revision,
            target_pointer=stored.transaction.target_pointer,
            origin=origin,
            actor=actor,
            rationale=f"Undo of transaction {transaction_id}",
            commands=synthesized.commands,
        )
        return inverse, synthesized.exact

    # Internals -----------------------------------------------------------------------
    def _prepare(self, transaction: BehaviorCommandTransaction) -> _Prepared:
        try:
            require_visible_behavior(
                self._store, transaction.project_id, transaction.project_behavior_id
            )
        except ProgramRefusal as refusal:
            code = "access_lost" if refusal.code == "access_lost" else "unknown_behavior"
            return _Prepared(self._rejection(transaction, code), None, None, None)

        pointer = self._store.get_pointer(
            transaction.project_id, transaction.project_behavior_id, transaction.target_pointer
        )
        base_pointer = effective_pointer(
            self._store,
            transaction.project_id,
            transaction.project_behavior_id,
            transaction.target_pointer,
        )
        if base_pointer is None or base_pointer.revision != transaction.base_revision:
            return _Prepared(
                self._rejection(transaction, "stale_base"), pointer, base_pointer, None
            )
        if replacement_policy_violation(transaction):
            return _Prepared(
                self._rejection(transaction, "replacement_forbidden"), pointer, base_pointer, None
            )
        base = self._store.get_revision(
            transaction.project_id, transaction.project_behavior_id, transaction.base_revision
        )
        if base is None:
            return _Prepared(
                self._rejection(transaction, "stale_base"), pointer, base_pointer, None
            )
        try:
            result = apply_corrective_commands(
                base.body,
                transaction.commands,
                expected_revision=transaction.base_revision,
                between_commands=(
                    None
                    if self._fault is None
                    else lambda position: self._fault(f"command:{position}")
                ),
            )
        except BehaviorCommandError as error:
            return _Prepared(
                self._rejection(
                    transaction, _classify(error), detail=f"{error.phase}:{error.reason}"
                ),
                pointer,
                base_pointer,
                None,
            )
        outcome = TransactionOutcome(
            transaction_id=transaction.transaction_id,
            transaction_digest=compute_transaction_digest(transaction),
            project_behavior_id=transaction.project_behavior_id,
            target_pointer=transaction.target_pointer,
            status="valid",
            base_revision=transaction.base_revision,
            resulting_revision=result.target_revision,
            diff=diff_behavior(base.body, result.model),
            exceptional=transaction.exceptional,
        )
        return _Prepared(outcome, pointer, base_pointer, result.model)

    def _commit(
        self, transaction: BehaviorCommandTransaction, prepared: _Prepared
    ) -> TransactionOutcome:
        assert prepared.result is not None and prepared.base_pointer is not None
        actor = transaction.actor
        record = make_revision_record(
            prepared.result,
            project_id=transaction.project_id,
            parent_revisions=(transaction.base_revision,),
            origin="correction",
            transaction_id=transaction.transaction_id,
            actor=actor,
            exceptional=transaction.exceptional,
        )
        changed = record.behavior_revision != transaction.base_revision
        if changed:
            self._store.insert_revision(record)
        self._inject("revision_inserted")
        pointer = prepared.pointer
        moves_pointer = pointer is None or pointer.revision != record.behavior_revision
        if moves_pointer:
            pointer = self._store.move_pointer(
                PointerMove(
                    project_id=transaction.project_id,
                    project_behavior_id=transaction.project_behavior_id,
                    kind=transaction.target_pointer,
                    expected_revision=None
                    if prepared.pointer is None
                    else prepared.pointer.revision,
                    expected_version=0 if prepared.pointer is None else prepared.pointer.version,
                    revision=record.behavior_revision,
                    reason="transaction",
                    transaction_id=transaction.transaction_id,
                    actor=actor,
                )
            )
        self._inject("pointer_moved")
        assert pointer is not None
        outcome = prepared.outcome.model_copy(
            update={"status": "applied", "pointer_version": pointer.version}
        )
        outcome = TransactionOutcome.model_validate(outcome)
        self._store.record_transaction(transaction, outcome)
        self._store.append_event(
            transaction.project_id,
            "transaction_applied",
            {
                "transactionId": transaction.transaction_id,
                "transactionDigest": outcome.transaction_digest,
                "behaviorId": transaction.project_behavior_id,
                "pointer": transaction.target_pointer,
                "baseRevision": transaction.base_revision,
                "resultingRevision": record.behavior_revision,
                "origin": transaction.origin,
                "operatorId": None if actor is None else actor.operator_id,
                "surface": None if actor is None else actor.surface,
                "exceptional": transaction.exceptional,
                "commandCount": len(transaction.commands),
            },
        )
        if moves_pointer:
            self._store.append_event(
                transaction.project_id,
                "pointer_moved",
                {
                    "behaviorId": transaction.project_behavior_id,
                    "pointer": transaction.target_pointer,
                    "revision": record.behavior_revision,
                    "version": pointer.version,
                    "reason": "transaction",
                    "transactionId": transaction.transaction_id,
                },
            )
        self._inject("events_appended")
        return outcome

    def _record_rejection(
        self, transaction: BehaviorCommandTransaction, outcome: TransactionOutcome
    ) -> None:
        with self._store.transaction():
            self._store.record_transaction(transaction, outcome)
            self._store.append_event(
                transaction.project_id,
                "transaction_rejected",
                {
                    "transactionId": transaction.transaction_id,
                    "transactionDigest": outcome.transaction_digest,
                    "behaviorId": transaction.project_behavior_id,
                    "pointer": transaction.target_pointer,
                    "baseRevision": transaction.base_revision,
                    "rejectionCode": outcome.rejection_code,
                    "origin": transaction.origin,
                },
            )

    @staticmethod
    def _rejection(
        transaction: BehaviorCommandTransaction,
        code: TransactionRejectionCode,
        *,
        detail: str | None = None,
    ) -> TransactionOutcome:
        return TransactionOutcome(
            transaction_id=transaction.transaction_id,
            transaction_digest=compute_transaction_digest(transaction),
            project_behavior_id=transaction.project_behavior_id,
            target_pointer=transaction.target_pointer,
            status="rejected",
            rejection_code=code,
            rejection_detail=detail,
            base_revision=transaction.base_revision,
            exceptional=transaction.exceptional,
        )

    def _inject(self, point: str) -> None:
        if self._fault is not None:
            self._fault(point)


__all__ = ["TransactionService", "effective_pointer"]
