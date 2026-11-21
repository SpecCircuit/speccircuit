"""Corrective command transactions are atomic, idempotent, and pointer-safe."""

from __future__ import annotations

import threading

import pytest
from pydantic import TypeAdapter, ValidationError

from speccircuit_core.behavior import (
    MAX_BEHAVIOR_DEPTH,
    MAX_BEHAVIOR_STEPS,
    ActionDraftStep,
    ActionStep,
    BehaviorCommand,
    BehaviorDraft,
    BehaviorModel,
    DecisionStep,
    OutcomeDraftStep,
    ReplaceBehaviorCommand,
    render_drakon,
)
from speccircuit_core.program import (
    BehaviorCommandTransaction,
    program_digest,
)
from speccircuit_program.transactions import TransactionService
from support.program_fixtures import (
    BEHAVIOR_ID,
    PROJECT_ID,
    actor,
    payment_behavior,
    seed_behavior,
)
from support.program_stores import STORE_FACTORIES


@pytest.fixture(params=sorted(STORE_FACTORIES))
def store(request, tmp_path):
    return STORE_FACTORIES[request.param](tmp_path)


def _tx(
    base: str,
    commands: list[dict],
    *,
    transaction_id: str = "tx_1",
    pointer: str = "desired",
    origin: str = "api",
    **fields,
) -> BehaviorCommandTransaction:
    return BehaviorCommandTransaction.model_validate(
        {
            "transactionId": transaction_id,
            "projectId": PROJECT_ID,
            "projectBehaviorId": BEHAVIOR_ID,
            "baseRevision": base,
            "targetPointer": pointer,
            "origin": origin,
            "actor": actor("cli" if origin == "cli" else "api").model_dump(by_alias=True),
            "commands": commands,
            **fields,
        }
    )


RENAME = {
    "type": "update_step",
    "commandId": "c-rename",
    "stepId": "step_validate",
    "patch": {"stepType": "action", "title": "Validate card payment"},
}
INSERT = {
    "type": "insert_step",
    "commandId": "c-insert",
    "sequence": {"kind": "decision_no", "decisionId": "decision_authorized"},
    "index": 0,
    "step": {"type": "action", "title": "Record decline reason"},
}
MOVE = {
    "type": "move_step",
    "commandId": "c-move",
    "stepId": "step_done",
    "targetSequence": {"kind": "decision_yes", "decisionId": "decision_authorized"},
    "targetIndex": 1,
}
RETITLE_BEHAVIOR = {
    "type": "update_behavior",
    "commandId": "c-behavior",
    "patch": {"title": "Process card payment", "description": None},
}


def _snapshot(store) -> tuple:
    return (
        tuple(r.model_dump_json() for r in store.list_revisions(PROJECT_ID, BEHAVIOR_ID)),
        tuple(m.model_dump_json() for m in store.pointer_history(PROJECT_ID, BEHAVIOR_ID)),
        tuple(e.model_dump_json() for e in store.list_events(PROJECT_ID)),
        store.get_transaction(PROJECT_ID, "tx_1"),
    )


def test_validate_returns_revision_and_diff_and_persists_nothing(store) -> None:
    base = seed_behavior(store)
    before = _snapshot(store)
    outcome = TransactionService(store).validate(_tx(base.revision, [RENAME, INSERT]))
    assert outcome.status == "valid"
    assert outcome.resulting_revision and outcome.resulting_revision != base.revision
    assert {change.type for change in outcome.diff.changes} == {"step_changed", "step_added"}
    assert _snapshot(store) == before


def test_apply_to_desired_creates_one_new_revision_and_keeps_history_byte_identical(store) -> None:
    base = seed_behavior(store)
    revisions_before = [r.model_dump_json() for r in store.list_revisions(PROJECT_ID, BEHAVIOR_ID)]
    history_before = [m.model_dump_json() for m in store.pointer_history(PROJECT_ID, BEHAVIOR_ID)]

    outcome = TransactionService(store).apply(
        _tx(base.revision, [RENAME, INSERT, MOVE, RETITLE_BEHAVIOR])
    )

    assert outcome.status == "applied", outcome
    desired = store.get_pointer(PROJECT_ID, BEHAVIOR_ID, "desired")
    current = store.get_pointer(PROJECT_ID, BEHAVIOR_ID, "current")
    assert desired.revision == outcome.resulting_revision and desired.version == 1
    assert current.revision == base.revision
    revisions = store.list_revisions(PROJECT_ID, BEHAVIOR_ID)
    assert [r.model_dump_json() for r in revisions[:1]] == revisions_before
    assert len(revisions) == 2
    new = revisions[1]
    assert new.origin == "correction"
    assert new.parent_revisions == (base.revision,)
    assert new.transaction_id == "tx_1"
    assert new.actor.operator_id == "operator.alice"
    assert new.body.title == "Process card payment"
    history = store.pointer_history(PROJECT_ID, BEHAVIOR_ID)
    assert [m.model_dump_json() for m in history[:1]] == history_before
    assert history[-1].reason == "transaction" and history[-1].kind == "desired"
    types = [event.event_type for event in store.list_events(PROJECT_ID)]
    assert types == ["transaction_applied", "pointer_moved"]


def test_identical_base_and_transaction_give_identical_revision_and_diff_digests(tmp_path) -> None:
    digests = set()
    for index in range(2):
        store = STORE_FACTORIES["memory"](tmp_path / str(index))
        base = seed_behavior(store)
        outcome = TransactionService(store).apply(_tx(base.revision, [RENAME, INSERT, MOVE]))
        revision = store.get_revision(PROJECT_ID, BEHAVIOR_ID, outcome.resulting_revision)
        digests.add(
            (outcome.resulting_revision, program_digest(outcome.diff), revision.body_digest)
        )
    assert len(digests) == 1


def test_stale_base_is_rejected_and_applies_nothing(store) -> None:
    base = seed_behavior(store)
    service = TransactionService(store)
    assert service.apply(_tx(base.revision, [RENAME])).status == "applied"
    revisions = len(store.list_revisions(PROJECT_ID, BEHAVIOR_ID))
    stale = service.apply(_tx(base.revision, [INSERT], transaction_id="tx_2"))
    assert stale.status == "rejected" and stale.rejection_code == "stale_base"
    assert len(store.list_revisions(PROJECT_ID, BEHAVIOR_ID)) == revisions
    assert store.list_events(PROJECT_ID)[-1].event_type == "transaction_rejected"


@pytest.mark.parametrize(
    "point", ["command:0", "command:1", "revision_inserted", "pointer_moved", "events_appended"]
)
def test_fault_injection_anywhere_leaves_no_partial_state(store, point) -> None:
    base = seed_behavior(store)
    before = _snapshot(store)

    def fault(where: str) -> None:
        if where == point:
            raise RuntimeError(f"injected at {where}")

    with pytest.raises(RuntimeError, match="injected"):
        TransactionService(store, fault_injector=fault).apply(_tx(base.revision, [RENAME, INSERT]))
    assert _snapshot(store) == before
    assert store.get_pointer(PROJECT_ID, BEHAVIOR_ID, "desired") is None


def test_resubmission_is_idempotent_and_a_changed_body_is_rejected(store) -> None:
    base = seed_behavior(store)
    service = TransactionService(store)
    first = service.apply(_tx(base.revision, [RENAME]))
    events = len(store.list_events(PROJECT_ID))
    again = service.apply(_tx(base.revision, [RENAME]))
    assert again == first
    assert len(store.list_events(PROJECT_ID)) == events
    assert len(store.list_revisions(PROJECT_ID, BEHAVIOR_ID)) == 2
    conflict = service.apply(_tx(base.revision, [INSERT]))
    assert conflict.rejection_code == "transaction_id_conflict"
    assert store.get_transaction(PROJECT_ID, "tx_1").outcome == first


def test_reviewer_replacement_is_forbidden_unless_exceptional_and_then_visible(store) -> None:
    base = seed_behavior(store)
    replace = ReplaceBehaviorCommand(
        command_id="c-replace",
        replacement=BehaviorDraft(
            title="Process payment",
            body=(ActionDraftStep(title="Charge"), OutcomeDraftStep(title="Done")),
        ),
    ).model_dump(by_alias=True)
    service = TransactionService(store)
    refused = service.apply(_tx(base.revision, [replace]))
    assert refused.rejection_code == "replacement_forbidden"
    allowed = service.apply(
        _tx(
            base.revision,
            [replace],
            transaction_id="tx_2",
            exceptional=True,
            rationale="Behavior rewritten after module split",
        )
    )
    assert allowed.status == "applied" and allowed.exceptional
    record = store.get_revision(PROJECT_ID, BEHAVIOR_ID, allowed.resulting_revision)
    assert record.exceptional is True


def test_typed_rejection_codes(store) -> None:
    base = seed_behavior(store)
    service = TransactionService(store)
    unknown = service.validate(_tx(base.revision, [{**RENAME, "stepId": "step_missing"}]))
    assert unknown.rejection_code == "unknown_target"
    out_of_range = service.validate(_tx(base.revision, [{**INSERT, "index": 9}]))
    assert out_of_range.rejection_code == "invalid_command"
    mismatch = service.validate(
        _tx(base.revision, [{**RENAME, "patch": {"stepType": "loop", "title": "x"}}])
    )
    assert mismatch.rejection_code == "invalid_command"


def _deep_model(depth: int) -> BehaviorModel:
    step: ActionStep | DecisionStep = ActionStep(id=f"leaf_{depth}", title="Leaf")
    for level in range(depth - 1, 0, -1):
        step = DecisionStep(id=f"d_{level}", question=f"Level {level}?", yes=(step,), no=())
    return BehaviorModel(id=BEHAVIOR_ID, title="Deep", body=(step,))


def test_depth_and_step_limits_have_their_own_codes(tmp_path) -> None:
    deep_store = STORE_FACTORIES["memory"](tmp_path / "deep")
    deep = seed_behavior(deep_store, _deep_model(MAX_BEHAVIOR_DEPTH))
    deeper = {
        "type": "insert_step",
        "commandId": "c-deeper",
        "sequence": {"kind": "decision_yes", "decisionId": f"d_{MAX_BEHAVIOR_DEPTH - 1}"},
        "index": 0,
        "step": {
            "type": "decision",
            "question": "Too deep?",
            "yes": [{"type": "action", "title": "x"}],
            "no": [],
        },
    }
    outcome = TransactionService(deep_store).validate(_tx(deep.revision, [deeper]))
    assert outcome.rejection_code == "depth_limit"

    wide_store = STORE_FACTORIES["memory"](tmp_path / "wide")
    wide = seed_behavior(
        wide_store,
        BehaviorModel(
            id=BEHAVIOR_ID,
            title="Wide",
            body=tuple(
                ActionStep(id=f"s_{i}", title=f"Step {i}") for i in range(MAX_BEHAVIOR_STEPS)
            ),
        ),
    )
    one_more = {**INSERT, "sequence": {"kind": "behavior_body"}}
    outcome = TransactionService(wide_store).validate(_tx(wide.revision, [one_more]))
    assert outcome.rejection_code == "step_limit"


def test_concurrent_transactions_on_one_base_cannot_both_succeed(store) -> None:
    base = seed_behavior(store)
    service = TransactionService(store)
    results = []
    barrier = threading.Barrier(2)

    def run(tx_id: str, command: dict) -> None:
        barrier.wait()
        results.append(service.apply(_tx(base.revision, [command], transaction_id=tx_id)))

    threads = [
        threading.Thread(target=run, args=("tx_a", RENAME)),
        threading.Thread(target=run, args=("tx_b", INSERT)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    statuses = sorted(result.status for result in results)
    assert statuses == ["applied", "rejected"]
    rejected = next(result for result in results if result.status == "rejected")
    assert rejected.rejection_code in {"stale_base", "pointer_conflict"}
    assert store.get_pointer(PROJECT_ID, BEHAVIOR_ID, "desired").version == 1


def test_writes_disabled_and_access_lost_refuse_without_persisting(store) -> None:
    base = seed_behavior(store)
    disabled = TransactionService(store, writes_enabled=False).apply(_tx(base.revision, [RENAME]))
    assert disabled.rejection_code == "writes_disabled"
    assert store.get_transaction(PROJECT_ID, "tx_1") is None
    store.set_attachment_access("att_payments", "access_lost")
    lost = TransactionService(store).apply(_tx(base.revision, [RENAME]))
    assert lost.rejection_code == "access_lost"
    assert store.get_transaction(PROJECT_ID, "tx_1") is None


def test_update_behavior_belongs_only_to_the_corrective_union() -> None:
    with pytest.raises(ValidationError):
        TypeAdapter(BehaviorCommand).validate_python(RETITLE_BEHAVIOR)
    tx = _tx(payment_behavior().revision, [RETITLE_BEHAVIOR])
    with pytest.raises(ValueError, match="analyzer command union"):
        tx.as_command_transaction()


def test_exact_undo_is_an_inverse_transaction_back_to_the_base_revision(store) -> None:
    base = seed_behavior(store)
    service = TransactionService(store)
    applied = service.apply(_tx(base.revision, [RENAME, MOVE, RETITLE_BEHAVIOR]))
    inverse, exact = service.build_undo(
        PROJECT_ID, BEHAVIOR_ID, "tx_1", new_transaction_id="tx_undo", actor=actor()
    )
    assert exact
    assert inverse.base_revision == applied.resulting_revision
    undone = service.apply(inverse)
    assert undone.status == "applied"
    assert undone.resulting_revision == base.revision
    desired = store.get_pointer(PROJECT_ID, BEHAVIOR_ID, "desired")
    assert desired.revision == base.revision and desired.version == 2
    assert len(store.list_revisions(PROJECT_ID, BEHAVIOR_ID)) == 2


def test_undo_of_a_removal_restores_content_under_new_step_ids(store) -> None:
    base = seed_behavior(store)
    service = TransactionService(store)
    remove = {"type": "remove_step", "commandId": "c-remove", "stepId": "step_validate"}
    service.apply(_tx(base.revision, [remove]))
    inverse, exact = service.build_undo(
        PROJECT_ID, BEHAVIOR_ID, "tx_1", new_transaction_id="tx_undo", actor=actor()
    )
    assert not exact
    undone = service.apply(inverse)
    restored = store.get_revision(PROJECT_ID, BEHAVIOR_ID, undone.resulting_revision).body
    def semantic_text(model: BehaviorModel, step_id: str) -> list[str]:
        lines = render_drakon(model).replace(step_id, "X").splitlines()
        return [line for line in lines if not line.startswith("revision=")]

    assert semantic_text(restored, restored.body[0].id) == semantic_text(base, "step_validate")
