"""Focused SC1/SC2 tests for the generic SpecCircuit semantic kernel."""

from __future__ import annotations

import json

import pytest
from pydantic import TypeAdapter, ValidationError

from speccircuit_core.behavior import (
    DRAKON_TEXT_FORMAT_VERSION,
    MAX_BEHAVIOR_DEPTH,
    ActionDraftStep,
    ActionStep,
    ActionStepPatch,
    BehaviorBodyRef,
    BehaviorCommand,
    BehaviorCommandError,
    BehaviorDraft,
    BehaviorModel,
    CallDraftStep,
    CallStep,
    CallStepPatch,
    CommandApplicationResult,
    DecisionDraftStep,
    DecisionNoRef,
    DecisionStep,
    DecisionStepPatch,
    DecisionYesRef,
    FieldChange,
    InsertStepCommand,
    LoopBodyRef,
    LoopDraftStep,
    LoopStep,
    LoopStepPatch,
    MoveStepCommand,
    OutcomeDraftStep,
    OutcomeStep,
    OutcomeStepPatch,
    RemoveStepCommand,
    ReplaceBehaviorCommand,
    ReplaceDecisionBranchCommand,
    SemanticDiff,
    SourceRef,
    StepAddedChange,
    StepMovedChange,
    StepRemovedChange,
    UpdateStepCommand,
    apply_behavior_commands,
    canonical_behavior_json,
    canonicalize_behavior_draft,
    diff_behavior,
    render_drakon,
    render_drakon_diff,
)

BASE_SHA = "a" * 40
HEAD_SHA = "b" * 40


def _source(revision: str = BASE_SHA, *, role: str = "implementation") -> SourceRef:
    return SourceRef(
        repo_relative_path="src/payment.ts",
        revision=revision,
        start_line=10,
        end_line=20,
        symbol="pay",
        role=role,
    )


def _nested_model() -> BehaviorModel:
    return BehaviorModel(
        id="behavior_payment",
        title="Process payment",
        description="Charge once and report the result",
        abstraction_level="system behavior",
        assumptions=("Gateway is reachable",),
        unresolved_questions=("Who owns cancellation?",),
        body=(
            ActionStep(
                id="step_start",
                title="Validate payment",
                intent="Reject malformed requests",
                invariants=("No charge before validation",),
                acceptance_criteria=("Invalid requests fail",),
                source_refs=(_source(),),
                confidence="high",
            ),
            DecisionStep(
                id="decision_authorized",
                question="Payment authorized?",
                yes=(
                    LoopStep(
                        id="loop_retry",
                        title="Retry transient failures",
                        condition="Gateway remains unavailable",
                        max_iterations=3,
                        body=(
                            CallStep(
                                id="step_charge",
                                title="Charge gateway",
                                behavior_ref="behavior_charge",
                            ),
                            OutcomeStep(
                                id="step_retry_success",
                                title="Continue after recovery",
                                outcome_kind="success",
                            ),
                        ),
                    ),
                ),
                no=(
                    OutcomeStep(
                        id="step_denied",
                        title="Return authorization failure",
                        outcome_kind="failure",
                    ),
                ),
            ),
            OutcomeStep(id="step_done", title="Return receipt", outcome_kind="return"),
        ),
    )


def _draft(*, revision: str = BASE_SHA, confidence: str = "high") -> BehaviorDraft:
    return BehaviorDraft(
        title="  Cafe\u0301 payment  ",
        body=(
            ActionDraftStep(
                key="validate",
                title=" Validate request ",
                source_refs=(_source(revision),),
                confidence=confidence,
            ),
            DecisionDraftStep(
                key="authorized",
                question="Authorized?",
                yes=(
                    LoopDraftStep(
                        key="retry",
                        title="Retry charge",
                        max_iterations=3,
                        body=(CallDraftStep(title="Charge", behavior_ref="behavior_charge"),),
                    ),
                ),
                no=(OutcomeDraftStep(title="Reject", outcome_kind="failure"),),
            ),
        ),
    )


def _all_steps(model: BehaviorModel):
    def walk(steps):
        for step in steps:
            yield step
            if isinstance(step, DecisionStep):
                yield from walk(step.yes)
                yield from walk(step.no)
            elif isinstance(step, LoopStep):
                yield from walk(step.body)

    return tuple(walk(model.body))


def _step(model: BehaviorModel, step_id: str):
    return next(step for step in _all_steps(model) if step.id == step_id)


def _rebuild(model: BehaviorModel, **updates) -> BehaviorModel:
    data = model.model_dump(mode="python", exclude={"revision"})
    data.update(updates)
    return BehaviorModel.model_validate(data)


def test_nested_decisions_loops_are_strict_deeply_immutable_and_bounded() -> None:
    model = _nested_model()

    assert isinstance(model.body, tuple)
    assert isinstance(_step(model, "decision_authorized").yes, tuple)
    assert len(model.revision) == 64
    with pytest.raises(ValidationError, match="frozen"):
        model.title = "Changed"
    with pytest.raises(ValidationError, match="extra"):
        BehaviorDraft.model_validate({"title": "X", "body": [], "unknown": True})
    with pytest.raises(ValidationError, match="at least 1"):
        BehaviorDraft(title="Empty", body=())
    malformed_control_flow = (
        {"type": "decision", "question": "Missing no branch", "yes": []},
        {"type": "loop", "title": "Missing body"},
    )
    for malformed in malformed_control_flow:
        with pytest.raises(ValidationError):
            BehaviorDraft.model_validate({"title": "Malformed", "body": [malformed]})
    with pytest.raises(ValidationError, match="step IDs must be unique"):
        _rebuild(
            model,
            body=model.body
            + (ActionStep(id="step_start", title="Duplicate semantic identity"),),
        )

    nested: dict = {"type": "action", "title": "Terminal"}
    for index in range(MAX_BEHAVIOR_DEPTH):
        nested = {"type": "loop", "title": f"Loop {index}", "body": [nested]}
    with pytest.raises(ValidationError, match="maximum depth"):
        BehaviorDraft.model_validate({"title": "Too deep", "body": [nested]})


def test_exact_depth_boundary_and_explicit_empty_decision_branch_are_valid() -> None:
    nested: dict = {"type": "action", "title": "Terminal"}
    for index in range(MAX_BEHAVIOR_DEPTH - 1):
        nested = {"type": "loop", "title": f"Loop {index}", "body": [nested]}
    assert BehaviorDraft.model_validate({"title": "At boundary", "body": [nested]})

    model = BehaviorModel(
        id="behavior_empty_branch",
        title="Empty branch",
        body=(
            DecisionStep(
                id="decision_optional",
                question="Do optional work?",
                yes=(),
                no=(OutcomeStep(id="step_done", title="Finish"),),
            ),
        ),
    )
    expected = f'''[ ] DRAKON behavior behavior_empty_branch
format=drakon_text_v1
revision={model.revision}
title="Empty branch"
description=null
abstraction_level=null
assumptions=[]
unresolved_questions=[]
body:
  [ ] decision decision_optional question="Do optional work?"
    yes:
      <empty>
    no:
      [ ] outcome step_done title="Finish"
'''
    assert render_drakon(model) == expected

    for invalid in (
        {
            "title": "Empty loop",
            "body": [{"type": "loop", "title": "Loop", "body": []}],
        },
        {
            "id": "behavior_empty_loop",
            "title": "Empty loop",
            "body": [{"id": "loop", "type": "loop", "title": "Loop", "body": []}],
        },
    ):
        model_type = BehaviorModel if "id" in invalid else BehaviorDraft
        with pytest.raises(ValidationError, match="at least 1"):
            model_type.model_validate(invalid)


def test_source_refs_require_immutable_sha_safe_path_and_valid_range() -> None:
    assert _source().revision == BASE_SHA
    assert SourceRef(
        repo_relative_path="src/a.ts",
        revision="c" * 64,
        role="test",
    ).revision == "c" * 64

    invalid = [
        {"repo_relative_path": "../secret", "revision": BASE_SHA, "role": "other"},
        {"repo_relative_path": "src\\a.ts", "revision": BASE_SHA, "role": "other"},
        {"repo_relative_path": "src/a.ts", "revision": "main", "role": "other"},
        {"repo_relative_path": "src/a.ts", "revision": "a" * 12, "role": "other"},
        {
            "repo_relative_path": "src/a.ts",
            "revision": BASE_SHA,
            "start_line": 4,
            "end_line": 3,
            "role": "other",
        },
    ]
    for value in invalid:
        with pytest.raises(ValidationError):
            SourceRef.model_validate(value)


def test_confidence_is_strict_enum_without_numeric_probability_conversion() -> None:
    with pytest.raises(ValidationError, match="high.*medium.*low"):
        ActionDraftStep.model_validate(
            {"type": "action", "title": "Validate", "confidence": 0.9}
        )


def test_wire_alias_schema_roundtrip_and_canonical_json_use_camel_case() -> None:
    model = _nested_model()
    wire = model.model_dump(mode="json", by_alias=True)

    assert "schema_version" in model.model_dump()
    assert wire["schemaVersion"] == 1
    assert wire["body"][0]["sourceRefs"][0]["startLine"] == 10
    assert BehaviorModel.model_validate_json(json.dumps(wire)) == model
    assert "schemaVersion" in BehaviorModel.model_json_schema(by_alias=True)["properties"]

    canonical = json.loads(canonical_behavior_json(model))
    assert canonical["schemaVersion"] == 1
    assert "schema_version" not in canonical
    assert "sourceRefs" not in canonical["body"][0]

    draft = BehaviorDraft.model_validate(
        {
            "title": "Wire draft",
            "body": [
                {
                    "type": "action",
                    "title": "Validate",
                    "acceptanceCriteria": ["Input is valid"],
                }
            ],
        }
    )
    assert draft.body[0].acceptance_criteria == ("Input is valid",)


def test_behavior_command_union_roundtrips_every_camel_case_wire_variant() -> None:
    adapter = TypeAdapter(BehaviorCommand)
    payloads = (
        {
            "type": "insert_step",
            "commandId": "insert-wire",
            "sequence": {"kind": "decision_yes", "decisionId": "decision_a"},
            "index": 0,
            "step": {"type": "action", "title": "Validate"},
        },
        {"type": "remove_step", "commandId": "remove-wire", "stepId": "step_done"},
        {
            "type": "move_step",
            "commandId": "move-wire",
            "stepId": "step_a",
            "targetSequence": {"kind": "loop_body", "loopId": "loop_a"},
            "targetIndex": 1,
        },
        {
            "type": "update_step",
            "commandId": "update-wire",
            "stepId": "step_a",
            "patch": {"stepType": "action", "acceptanceCriteria": ["Accepted"]},
        },
        {
            "type": "replace_decision_branch",
            "commandId": "branch-wire",
            "decisionId": "decision_a",
            "branch": "no",
            "steps": [],
        },
        {
            "type": "replace_behavior",
            "commandId": "replace-wire",
            "replacement": {
                "title": "Replacement",
                "body": [{"type": "outcome", "title": "Complete"}],
            },
        },
    )

    for payload in payloads:
        command = adapter.validate_python(payload)
        wire = adapter.dump_python(
            command,
            mode="json",
            by_alias=True,
            exclude_unset=True,
        )
        assert adapter.validate_python(wire) == command
        assert "commandId" in wire
        assert "command_id" not in wire

    after = apply_behavior_commands(_nested_model(), (payloads[1],)).model
    assert all(step.id != "step_done" for step in _all_steps(after))


def test_step_moved_change_has_normative_wire_aliases() -> None:
    change = StepMovedChange(
        step_id="step_a",
        from_sequence=BehaviorBodyRef(),
        to_sequence=DecisionYesRef(decision_id="decision_a"),
        from_index=0,
        to_index=1,
        summary="Moved A.",
    )
    wire = change.model_dump(mode="json", by_alias=True)

    assert set(wire) == {
        "type",
        "stepId",
        "from",
        "to",
        "fromIndex",
        "toIndex",
        "summary",
    }
    assert StepMovedChange.model_validate(wire) == change
    assert {"from", "to", "fromIndex", "toIndex"} <= set(
        StepMovedChange.model_json_schema(by_alias=True)["properties"]
    )

    semantic = SemanticDiff(
        behavior_id="behavior_a",
        base_revision="a" * 64,
        target_revision="b" * 64,
        status="modified",
        changes=(change,),
    )
    semantic_wire = semantic.model_dump_json(by_alias=True)
    assert '"behaviorId"' in semantic_wire
    assert SemanticDiff.model_validate_json(semantic_wire) == semantic


@pytest.mark.parametrize("invalid", ["1", True, 1.0])
def test_contract_integers_reject_coercion_without_rejecting_json_arrays(invalid) -> None:
    validations = (
        lambda: SourceRef.model_validate(
            {
                "repoRelativePath": "src/a.ts",
                "revision": BASE_SHA,
                "startLine": invalid,
                "role": "test",
            }
        ),
        lambda: SourceRef.model_validate(
            {
                "repoRelativePath": "src/a.ts",
                "revision": BASE_SHA,
                "startLine": 1,
                "endLine": invalid,
                "role": "test",
            }
        ),
        lambda: LoopDraftStep.model_validate(
            {
                "type": "loop",
                "title": "Retry",
                "body": [{"type": "action", "title": "A"}],
                "maxIterations": invalid,
            }
        ),
        lambda: LoopStep.model_validate(
            {
                "id": "loop_a",
                "type": "loop",
                "title": "Retry",
                "body": [{"id": "step_a", "type": "action", "title": "A"}],
                "maxIterations": invalid,
            }
        ),
        lambda: LoopStepPatch(max_iterations=invalid),
        lambda: InsertStepCommand.model_validate(
            {
                "commandId": "insert",
                "sequence": {"kind": "behavior_body"},
                "index": invalid,
                "step": {"type": "action", "title": "A"},
            }
        ),
        lambda: MoveStepCommand.model_validate(
            {
                "commandId": "move",
                "stepId": "step_a",
                "targetSequence": {"kind": "behavior_body"},
                "targetIndex": invalid,
            }
        ),
        lambda: StepAddedChange.model_validate(
            {
                "stepId": "step_a",
                "location": {"kind": "behavior_body"},
                "index": invalid,
                "summary": "Added A.",
            }
        ),
        lambda: StepRemovedChange.model_validate(
            {
                "stepId": "step_a",
                "location": {"kind": "behavior_body"},
                "index": invalid,
                "summary": "Removed A.",
            }
        ),
        lambda: StepMovedChange.model_validate(
            {
                "stepId": "step_a",
                "from": {"kind": "behavior_body"},
                "to": {"kind": "behavior_body"},
                "fromIndex": invalid,
                "toIndex": 0,
                "summary": "Moved A.",
            }
        ),
        lambda: StepMovedChange.model_validate(
            {
                "stepId": "step_a",
                "from": {"kind": "behavior_body"},
                "to": {"kind": "behavior_body"},
                "fromIndex": 0,
                "toIndex": invalid,
                "summary": "Moved A.",
            }
        ),
    )
    for validate in validations:
        with pytest.raises(ValidationError):
            validate()

    wire = BehaviorDraft.model_validate_json(
        '{"title":"Arrays","body":[{"type":"action","title":"A",'
        '"invariants":["I"]}]}'
    )
    assert wire.body[0].invariants == ("I",)
    with pytest.raises(ValidationError):
        FieldChange(field="score", before=float("nan"), after=1)


def test_canonicalization_normalizes_unicode_and_assigns_stable_ids() -> None:
    decomposed = _draft()
    composed = BehaviorDraft.model_validate(
        {
            **decomposed.model_dump(mode="python"),
            "title": "Café payment",
        }
    )

    first = canonicalize_behavior_draft(decomposed)
    second = canonicalize_behavior_draft(composed)

    assert first == second
    assert first.title == "Café payment"
    assert first.id.startswith("behavior_")
    assert all(step.id.startswith("step_") for step in _all_steps(first))
    assert canonical_behavior_json(first) == canonical_behavior_json(second)
    assert "Café" in canonical_behavior_json(first)
    assert canonicalize_behavior_draft(decomposed, behavior_id="behavior_supplied").id == (
        "behavior_supplied"
    )

    duplicate_keys = decomposed.model_dump(mode="python")
    duplicate_keys["body"] = (
        ActionDraftStep(key="duplicate", title="A"),
        ActionDraftStep(key="duplicate", title="B"),
    )
    with pytest.raises(ValidationError, match="keys must be unique"):
        BehaviorDraft.model_validate(duplicate_keys)


def test_evidence_and_confidence_are_immutable_but_do_not_change_semantic_sha() -> None:
    base = canonicalize_behavior_draft(_draft())
    recanonicalized = canonicalize_behavior_draft(
        _draft(revision=HEAD_SHA, confidence="low")
    )
    assert recanonicalized.id == base.id
    assert recanonicalized.revision == base.revision
    assert [step.id for step in _all_steps(recanonicalized)] == [
        step.id for step in _all_steps(base)
    ]

    annotated_steps = list(base.body)
    annotated_steps[0] = annotated_steps[0].model_copy(
        update={"source_refs": (_source(HEAD_SHA, role="test"),), "confidence": "low"}
    )
    annotated = _rebuild(base, body=tuple(annotated_steps))

    assert annotated != base
    assert annotated.revision == base.revision
    assert annotated.id == base.id
    assert tuple(step.id for step in _all_steps(annotated)) == tuple(
        step.id for step in _all_steps(base)
    )

    semantic = annotated_steps[0].model_copy(
        update={"acceptance_criteria": ("Invalid input is rejected",)}
    )
    changed = _rebuild(base, body=(semantic,) + base.body[1:])
    assert changed.revision != base.revision

    stale = base.model_dump(mode="python")
    stale["title"] = "Different semantics"
    with pytest.raises(ValidationError, match="revision does not match"):
        BehaviorModel.model_validate(stale)


def test_insert_ids_and_revisions_are_deterministic_and_preserve_existing_ids() -> None:
    base = _nested_model()
    command = InsertStepCommand(
        command_id="insert-audit",
        sequence=LoopBodyRef(loop_id="loop_retry"),
        index=1,
        step=ActionDraftStep(title="Record retry attempt"),
    )

    first = apply_behavior_commands(base, (command,)).model
    second = apply_behavior_commands(base, (command,)).model

    assert first == second
    assert first.revision == second.revision
    assert _step(first, "step_start") is not None
    base_ids = {step.id for step in _all_steps(base)}
    inserted = [step for step in _all_steps(first) if step.id not in base_ids]
    assert len(inserted) == 1
    assert inserted[0].id.startswith("step_")


def test_all_commands_apply_in_one_atomic_nested_transaction() -> None:
    base = _nested_model()
    commands = (
        InsertStepCommand(
            command_id="insert-log",
            sequence=BehaviorBodyRef(),
            index=1,
            step=ActionDraftStep(title="Record attempt"),
        ),
        MoveStepCommand(
            command_id="move-validation",
            step_id="step_start",
            target_sequence=DecisionYesRef(decision_id="decision_authorized"),
            target_index=1,
        ),
        UpdateStepCommand(
            command_id="update-loop",
            step_id="loop_retry",
            patch=LoopStepPatch(condition="Failure remains transient", max_iterations=5),
        ),
        ReplaceDecisionBranchCommand(
            command_id="replace-denial",
            decision_id="decision_authorized",
            branch="no",
            steps=(
                CallDraftStep(title="Notify risk service", behavior_ref="behavior_risk"),
                OutcomeDraftStep(title="Decline payment", outcome_kind="failure"),
            ),
        ),
        RemoveStepCommand(command_id="remove-receipt", step_id="step_done"),
    )

    result = apply_behavior_commands(base, commands, expected_revision=base.revision)
    after = result.model

    assert result.command_ids == tuple(command.command_id for command in commands)
    assert not result.replacement_used
    assert base == _nested_model()
    assert [step.type for step in after.body] == ["action", "decision"]
    assert _step(after, "decision_authorized") is not None
    assert _step(after, "loop_retry").max_iterations == 5
    assert _step(after, "step_start") in _step(after, "decision_authorized").yes
    assert [step.type for step in _step(after, "decision_authorized").no] == [
        "call",
        "outcome",
    ]


@pytest.mark.parametrize(
    ("step_id", "patch", "field", "expected"),
    [
        (
            "step_start",
            ActionStepPatch(title="Check payment"),
            "title",
            "Check payment",
        ),
        (
            "decision_authorized",
            DecisionStepPatch(question="Authorization granted?"),
            "question",
            "Authorization granted?",
        ),
        ("loop_retry", LoopStepPatch(max_iterations=7), "max_iterations", 7),
        (
            "step_charge",
            CallStepPatch(behavior_ref="behavior_charge_v2"),
            "behavior_ref",
            "behavior_charge_v2",
        ),
        (
            "step_done",
            OutcomeStepPatch(outcome_kind="success"),
            "outcome_kind",
            "success",
        ),
    ],
)
def test_typed_patch_for_each_step_kind(step_id, patch, field, expected) -> None:
    base = _nested_model()
    command = UpdateStepCommand(
        command_id=f"update-{step_id}",
        step_id=step_id,
        patch=patch,
    )

    after = apply_behavior_commands(base, (command,)).model

    assert getattr(_step(after, step_id), field) == expected
    assert after.revision != base.revision


def test_same_sequence_move_index_is_interpreted_after_removal() -> None:
    base = BehaviorModel(
        id="behavior_order",
        title="Order steps",
        body=tuple(
            ActionStep(id=f"step_{name}", title=name.upper()) for name in ("a", "b", "c")
        ),
    )
    command = MoveStepCommand(
        command_id="move-a-last",
        step_id="step_a",
        target_sequence=BehaviorBodyRef(),
        target_index=2,
    )

    after = apply_behavior_commands(base, (command,)).model

    assert [step.id for step in after.body] == ["step_b", "step_c", "step_a"]


def test_minimal_move_detection_marks_only_the_same_sequence_migrant() -> None:
    base = BehaviorModel(
        id="behavior_order",
        title="Order steps",
        body=tuple(
            ActionStep(id=f"step_{name}", title=name.upper()) for name in ("a", "b", "c")
        ),
    )
    after = _rebuild(base, body=(base.body[1], base.body[2], base.body[0]))

    moved_ids = {
        change.step_id
        for change in diff_behavior(base, after).changes
        if change.type == "step_moved"
    }
    assert moved_ids == {"step_a"}


def test_cross_branch_move_excludes_bystanders_from_move_detection() -> None:
    base = _nested_model()
    after = apply_behavior_commands(
        base,
        (
            MoveStepCommand(
                command_id="move-validation",
                step_id="step_start",
                target_sequence=DecisionNoRef(decision_id="decision_authorized"),
                target_index=1,
            ),
        ),
    ).model

    moved_ids = {
        change.step_id
        for change in diff_behavior(base, after).changes
        if change.type == "step_moved"
    }
    assert moved_ids == {"step_start"}


def test_insert_remove_noise_does_not_mark_surviving_siblings_moved() -> None:
    base = BehaviorModel(
        id="behavior_noise",
        title="Ignore noise",
        body=tuple(
            ActionStep(id=f"step_{name}", title=name.upper())
            for name in ("a", "b", "c", "d")
        ),
    )
    after = _rebuild(
        base,
        body=(
            ActionStep(id="step_new", title="NEW"),
            base.body[0],
            base.body[2],
            base.body[3],
        ),
    )

    assert not any(
        change.type == "step_moved" for change in diff_behavior(base, after).changes
    )


def test_branch_clear_is_valid_but_removing_sole_loop_child_is_atomic() -> None:
    base = _nested_model()
    cleared = apply_behavior_commands(
        base,
        (
            ReplaceDecisionBranchCommand(
                command_id="clear-yes",
                decision_id="decision_authorized",
                branch="yes",
                steps=(),
            ),
        ),
    ).model
    assert _step(cleared, "decision_authorized").yes == ()

    loop_only = BehaviorModel(
        id="behavior_loop",
        title="Required loop body",
        body=(
            LoopStep(
                id="loop",
                title="Loop",
                body=(ActionStep(id="only_child", title="Only child"),),
            ),
        ),
    )
    original = loop_only.model_dump(mode="python")
    with pytest.raises(BehaviorCommandError, match="at least 1"):
        apply_behavior_commands(
            loop_only,
            (RemoveStepCommand(command_id="remove-only", step_id="only_child"),),
        )
    assert loop_only.model_dump(mode="python") == original


def test_invalid_insert_and_unknown_branch_replacement_are_atomic() -> None:
    base = _nested_model()
    original = base.model_dump(mode="python")
    with pytest.raises(BehaviorCommandError, match="insert index"):
        apply_behavior_commands(
            base,
            (
                InsertStepCommand(
                    command_id="outside",
                    sequence=BehaviorBodyRef(),
                    index=len(base.body) + 1,
                    step=ActionDraftStep(title="Never inserted"),
                ),
            ),
        )
    with pytest.raises(BehaviorCommandError, match="unknown decision"):
        apply_behavior_commands(
            base,
            (
                ReplaceDecisionBranchCommand(
                    command_id="unknown-decision",
                    decision_id="missing",
                    branch="yes",
                    steps=(),
                ),
            ),
        )
    assert base.model_dump(mode="python") == original


def test_optional_step_fields_can_be_cleared_by_explicit_null_patch() -> None:
    base = _nested_model()
    after = apply_behavior_commands(
        base,
        (
            UpdateStepCommand(
                command_id="clear-intent",
                step_id="step_start",
                patch=ActionStepPatch(intent=None),
            ),
            UpdateStepCommand(
                command_id="clear-loop-options",
                step_id="loop_retry",
                patch=LoopStepPatch(condition=None, max_iterations=None),
            ),
            UpdateStepCommand(
                command_id="clear-reference",
                step_id="step_charge",
                patch=CallStepPatch(behavior_ref=None),
            ),
            UpdateStepCommand(
                command_id="clear-outcome-kind",
                step_id="step_done",
                patch=OutcomeStepPatch(outcome_kind=None),
            ),
        ),
    ).model

    assert _step(after, "step_start").intent is None
    assert _step(after, "loop_retry").condition is None
    assert _step(after, "loop_retry").max_iterations is None
    assert _step(after, "step_charge").behavior_ref is None
    assert _step(after, "step_done").outcome_kind is None


def test_transaction_rejection_is_atomic_for_late_failure_and_precondition() -> None:
    base = _nested_model()
    original = base.model_dump(mode="python")
    commands = (
        UpdateStepCommand(
            command_id="valid-first",
            step_id="step_start",
            patch=ActionStepPatch(title="Would have changed"),
        ),
        RemoveStepCommand(command_id="invalid-second", step_id="missing"),
    )

    with pytest.raises(BehaviorCommandError, match="unknown step"):
        apply_behavior_commands(base, commands)
    with pytest.raises(BehaviorCommandError, match="precondition"):
        apply_behavior_commands(base, (), expected_revision="0" * 64)
    with pytest.raises(BehaviorCommandError, match="command IDs must be unique"):
        apply_behavior_commands(
            base,
            (
                RemoveStepCommand(command_id="duplicate", step_id="step_start"),
                RemoveStepCommand(command_id="duplicate", step_id="step_done"),
            ),
        )
    with pytest.raises(BehaviorCommandError, match="patch type"):
        apply_behavior_commands(
            base,
            (
                UpdateStepCommand(
                    command_id="wrong-patch",
                    step_id="step_start",
                    patch=DecisionStepPatch(question="Wrong kind"),
                ),
            ),
        )
    with pytest.raises(ValidationError, match="cannot be null"):
        ActionStepPatch(source_refs=None)
    with pytest.raises(ValidationError, match="cannot be null"):
        ActionStepPatch(title=None)
    stale_copy = base.model_copy(update={"title": "Unvalidated mutation"})
    with pytest.raises(BehaviorCommandError, match="revision does not match"):
        apply_behavior_commands(stale_copy, ())
    assert base.model_dump(mode="python") == original


def test_apply_phase_rejections_name_which_mistake_the_command_made() -> None:
    """One ``phase="apply"`` label covered five unrelated mistakes.

    Every rejection a proposing model can provoke arrived as "did not apply", so a run
    that failed on every attempt could not say whether the model invented a step ID,
    patched the wrong step type, or counted past the end of a sequence. The message
    quotes the rejected content and is unusable for that; ``reason`` is code-authored.
    """

    base = _nested_model()
    cases: tuple[tuple[str, BehaviorCommand], ...] = (
        (
            "unknown_step",
            RemoveStepCommand(command_id="c", step_id="step_never_existed"),
        ),
        (
            "unknown_step",
            MoveStepCommand(
                command_id="c",
                step_id="step_never_existed",
                target_sequence=BehaviorBodyRef(),
                target_index=0,
            ),
        ),
        (
            "unknown_step",
            UpdateStepCommand(
                command_id="c",
                step_id="step_never_existed",
                patch=ActionStepPatch(title="Never applied"),
            ),
        ),
        (
            "step_type_mismatch",
            UpdateStepCommand(
                command_id="c",
                step_id="step_start",
                patch=DecisionStepPatch(question="Wrong kind"),
            ),
        ),
        (
            "index_out_of_range",
            InsertStepCommand(
                command_id="c",
                sequence=BehaviorBodyRef(),
                index=len(base.body) + 1,
                step=ActionDraftStep(title="Never inserted"),
            ),
        ),
        (
            "index_out_of_range",
            MoveStepCommand(
                command_id="c",
                step_id="step_start",
                target_sequence=BehaviorBodyRef(),
                target_index=len(base.body) + 1,
            ),
        ),
        (
            "unknown_decision",
            InsertStepCommand(
                command_id="c",
                sequence=DecisionYesRef(decision_id="step_start"),
                index=0,
                step=ActionDraftStep(title="Never inserted"),
            ),
        ),
        (
            "unknown_decision",
            ReplaceDecisionBranchCommand(
                command_id="c", decision_id="step_start", branch="yes", steps=()
            ),
        ),
        (
            "unknown_loop",
            InsertStepCommand(
                command_id="c",
                sequence=LoopBodyRef(loop_id="step_start"),
                index=0,
                step=ActionDraftStep(title="Never inserted"),
            ),
        ),
    )

    for expected_reason, command in cases:
        with pytest.raises(BehaviorCommandError) as raised:
            apply_behavior_commands(base, (command,))
        assert raised.value.phase == "apply"
        assert raised.value.reason == expected_reason, command


def test_rejections_outside_the_apply_phase_stay_unclassified() -> None:
    """``reason`` narrows the apply phase only; elsewhere the phase already names it."""

    base = _nested_model()
    with pytest.raises(BehaviorCommandError) as precondition:
        apply_behavior_commands(base, (), expected_revision="0" * 64)
    assert (precondition.value.phase, precondition.value.reason) == (
        "precondition",
        "unclassified",
    )

    with pytest.raises(BehaviorCommandError) as schema:
        apply_behavior_commands(base, ({"type": "not_a_command"},))
    assert (schema.value.phase, schema.value.reason) == ("commands", "unclassified")

    # A command that resolves cleanly but leaves the model structurally invalid is
    # rejected when the result is rebuilt, so the phase alone still names it.
    loop_only = BehaviorModel(
        id="behavior_loop",
        title="Required loop body",
        body=(
            LoopStep(
                id="loop",
                title="Loop",
                body=(ActionStep(id="only_child", title="Only child"),),
            ),
        ),
    )
    with pytest.raises(BehaviorCommandError) as emptied:
        apply_behavior_commands(
            loop_only, (RemoveStepCommand(command_id="c", step_id="only_child"),)
        )
    assert (emptied.value.phase, emptied.value.reason) == (
        "canonicalize",
        "unclassified",
    )


def test_exceptional_replacement_preserves_behavior_identity_but_replaces_step_identity() -> None:
    base = _nested_model()
    command = ReplaceBehaviorCommand(
        command_id="replace-entire-behavior",
        confidence="low",
        replacement=BehaviorDraft(
            title="Process payment through queue",
            body=(
                CallDraftStep(title="Queue payment", behavior_ref="behavior_queue"),
                OutcomeDraftStep(title="Return accepted", outcome_kind="success"),
            ),
        ),
    )

    first = apply_behavior_commands(base, (command,))
    second = apply_behavior_commands(base, (command,))

    assert first.replacement_used
    assert first.model == second.model
    assert first.model.id == base.id
    assert {step.id for step in _all_steps(first.model)}.isdisjoint(
        step.id for step in _all_steps(base)
    )
    assert diff_behavior(base, first.model).status == "modified"


def test_replacement_preserves_the_identity_of_steps_whose_semantics_survive() -> None:
    """A replacement that restates a step verbatim must not report it as removed and added.

    Replacement steps were seeded with the command identity, so a body the analyzer
    re-stated unchanged was renamed end to end. The ID-keyed diff then had nothing to pair,
    and every surviving step rendered as ``Removed`` beside ``Added``.
    """

    base = canonicalize_behavior_draft(
        BehaviorDraft(
            title="Assemble menu content",
            body=(
                ActionDraftStep(title="Select targets", intent="Read the selector"),
                ActionDraftStep(title="Add a container entry", intent="Append one"),
                OutcomeDraftStep(title="Return the menu", outcome_kind="success"),
            ),
        )
    )
    replacement = BehaviorDraft(
        title="Assemble menu content",
        body=(
            ActionDraftStep(title="Select targets", intent="Read the selector"),
            ActionDraftStep(title="Add a container entry", intent="Append two"),
            OutcomeDraftStep(title="Return the menu", outcome_kind="success"),
        ),
    )

    result = apply_behavior_commands(
        base,
        (
            ReplaceBehaviorCommand(
                command_id="restate-body",
                confidence="low",
                replacement=replacement,
            ),
        ),
    )

    before = _all_steps(base)
    after = _all_steps(result.model)
    assert [step.id for step in after[::2]] == [step.id for step in before[::2]]
    assert after[1].id != before[1].id

    changes = diff_behavior(base, result.model).changes
    assert [change.type for change in changes] == ["step_removed", "step_added"]


def test_semantic_diff_covers_no_change_added_removed_and_metadata() -> None:
    base = _nested_model()
    evidence_only = _rebuild(
        base,
        body=(base.body[0].model_copy(update={"confidence": "low"}),) + base.body[1:],
    )

    no_change = diff_behavior(base, evidence_only)
    added = diff_behavior(None, base)
    removed = diff_behavior(base, None)
    renamed = _rebuild(base, title="Collect payment")
    metadata = diff_behavior(base, renamed)

    assert no_change.status == "no_changes"
    assert no_change.changes == ()
    assert added.status == "added"
    assert added.base_revision is None
    assert added.target_revision == base.revision
    assert [change.type for change in added.changes] == ["behavior_added"]
    assert removed.status == "removed"
    assert removed.base_revision == base.revision
    assert removed.target_revision is None
    assert [change.type for change in removed.changes] == ["behavior_removed"]
    assert metadata.status == "modified"
    assert metadata.changes[0].type == "behavior_changed"
    assert [field.field for field in metadata.changes[0].fields] == ["title"]
    with pytest.raises(ValueError, match="at least one"):
        diff_behavior(None, None)


def test_command_application_result_rejects_inconsistent_wire_state() -> None:
    result = apply_behavior_commands(
        _nested_model(),
        (RemoveStepCommand(command_id="remove-result", step_id="step_done"),),
    )

    assert CommandApplicationResult.model_validate_json(
        result.model_dump_json(by_alias=True)
    ) == result
    with pytest.raises(ValidationError, match="target revision"):
        CommandApplicationResult(
            model=result.model,
            base_revision=result.base_revision,
            target_revision="0" * 64,
            command_ids=result.command_ids,
        )
    with pytest.raises(ValidationError, match="command IDs must be unique"):
        CommandApplicationResult(
            model=result.model,
            base_revision=result.base_revision,
            target_revision=result.target_revision,
            command_ids=("duplicate", "duplicate"),
        )


def test_semantic_diff_shape_rejects_revision_and_presence_mismatches() -> None:
    base = _nested_model()
    revision = base.revision
    invalid = (
        {
            "behaviorId": base.id,
            "targetRevision": revision,
            "status": "no_changes",
            "changes": [],
        },
        {
            "behaviorId": base.id,
            "baseRevision": revision,
            "targetRevision": "0" * 64,
            "status": "no_changes",
            "changes": [],
        },
        {
            "behaviorId": base.id,
            "baseRevision": revision,
            "targetRevision": revision,
            "status": "modified",
            "changes": [
                {
                    "type": "step_changed",
                    "stepId": "step_start",
                    "fields": [{"field": "title", "before": "A", "after": "B"}],
                    "summary": "Changed title.",
                }
            ],
        },
        {
            "behaviorId": base.id,
            "baseRevision": revision,
            "targetRevision": "0" * 64,
            "status": "modified",
            "changes": [
                {"type": "behavior_added", "summary": "Impossible presence change."}
            ],
        },
        {
            "behaviorId": base.id,
            "targetRevision": revision,
            "status": "added",
            "changes": [
                {"type": "behavior_removed", "summary": "Wrong presence change."}
            ],
        },
        {
            "behaviorId": base.id,
            "baseRevision": revision,
            "status": "removed",
            "changes": [
                {"type": "behavior_removed", "summary": "Removed."},
                {
                    "type": "step_removed",
                    "stepId": "step_start",
                    "location": {"kind": "behavior_body"},
                    "index": 0,
                    "summary": "Extra change.",
                },
            ],
        },
    )
    for value in invalid:
        with pytest.raises(ValidationError):
            SemanticDiff.model_validate(value)


def test_acceptance_criteria_diff_uses_normative_field_name() -> None:
    base = _nested_model()
    after = apply_behavior_commands(
        base,
        (
            UpdateStepCommand(
                command_id="acceptance",
                step_id="step_start",
                patch=ActionStepPatch(
                    acceptance_criteria=("Malformed and expired requests fail",)
                ),
            ),
        ),
    ).model

    changed = next(
        change
        for change in diff_behavior(base, after).changes
        if change.type == "step_changed"
    )
    assert [field.field for field in changed.fields] == ["acceptanceCriteria"]


def test_semantic_diff_reports_added_removed_moved_and_changed_without_index_noise() -> None:
    base = _nested_model()
    commands = (
        InsertStepCommand(
            command_id="insert-audit",
            sequence=BehaviorBodyRef(),
            index=1,
            step=ActionDraftStep(title="Audit payment"),
        ),
        RemoveStepCommand(command_id="remove-call", step_id="step_charge"),
        MoveStepCommand(
            command_id="move-outcome",
            step_id="step_done",
            target_sequence=DecisionNoRef(decision_id="decision_authorized"),
            target_index=1,
        ),
        UpdateStepCommand(
            command_id="update-validation",
            step_id="step_start",
            patch=ActionStepPatch(intent="Reject malformed or expired requests"),
        ),
    )
    after = apply_behavior_commands(base, commands).model

    semantic = diff_behavior(base, after)
    change_types = [change.type for change in semantic.changes]

    assert semantic.status == "modified"
    assert {"step_added", "step_removed", "step_moved", "step_changed"} <= set(change_types)
    moved_ids = {
        change.step_id for change in semantic.changes if change.type == "step_moved"
    }
    assert moved_ids == {"step_done"}
    changed = next(change for change in semantic.changes if change.type == "step_changed")
    assert changed.step_id == "step_start"
    assert [field.field for field in changed.fields] == ["intent"]


def test_ambiguous_reorder_uses_a_deterministic_minimal_move_set() -> None:
    base = BehaviorModel(
        id="behavior_tie",
        title="Tie",
        body=(
            ActionStep(id="step_a", title="A"),
            ActionStep(id="step_b", title="B"),
        ),
    )
    after = _rebuild(base, body=(base.body[1], base.body[0]))

    first = diff_behavior(base, after)
    second = diff_behavior(base, after)
    moved = [change for change in first.changes if change.type == "step_moved"]

    assert first == second
    assert len(moved) == 1


def test_nested_textual_drakon_projection_matches_golden_tree() -> None:
    model = _nested_model()
    expected = f'''[ ] DRAKON behavior behavior_payment
format=drakon_text_v1
revision={model.revision}
title="Process payment"
description="Charge once and report the result"
abstraction_level="system behavior"
assumptions=["Gateway is reachable"]
unresolved_questions=["Who owns cancellation?"]
body:
  [ ] action step_start title="Validate payment"
    intent="Reject malformed requests"
    invariants=["No charge before validation"]
    acceptance_criteria=["Invalid requests fail"]
  [ ] decision decision_authorized question="Payment authorized?"
    yes:
      [ ] loop loop_retry title="Retry transient failures"
        condition="Gateway remains unavailable"
        max_iterations=3
        body:
          [ ] call step_charge title="Charge gateway"
            behavior_ref="behavior_charge"
          [ ] outcome step_retry_success title="Continue after recovery"
            outcome_kind="success"
    no:
      [ ] outcome step_denied title="Return authorization failure"
        outcome_kind="failure"
  [ ] outcome step_done title="Return receipt"
    outcome_kind="return"
'''

    assert render_drakon(model) == expected
    assert render_drakon(model).encode() == render_drakon(model).encode()
    assert BASE_SHA not in render_drakon(model)


def _simple(title: str) -> BehaviorModel:
    return BehaviorModel(
        id="behavior_simple",
        title="Simple behavior",
        body=(ActionStep(id="step_simple", title=title),),
    )


def _simple_projection(
    model: BehaviorModel,
    *,
    behavior_marker: str,
    step_marker: str,
    annotation: str = "",
) -> str:
    return f'''[{behavior_marker}] DRAKON behavior behavior_simple
format=drakon_text_v1
revision={model.revision}
title="Simple behavior"
description=null
abstraction_level=null
assumptions=[]
unresolved_questions=[]
body:
  [{step_marker}] action step_simple title={json.dumps(model.body[0].title)}{annotation}
'''


def _indent(block: str) -> str:
    return "\n".join(f"  {line}" for line in block.splitlines())


@pytest.mark.parametrize("state", ["no_changes", "modified", "added", "removed"])
def test_textual_diff_projection_matches_golden_for_every_state(state: str) -> None:
    before = None if state == "added" else _simple("Before")
    after = (
        None
        if state == "removed"
        else _simple("After" if state == "modified" else "Before")
    )
    semantic = diff_behavior(before, after)

    before_block = "  <absent>" if before is None else _indent(
        _simple_projection(
            before,
            behavior_marker=(
                "~" if state == "modified" else "-" if state == "removed" else "="
            ),
            step_marker=(
                "~" if state == "modified" else "-" if state == "removed" else "="
            ),
            annotation=' {changed=["title"]}' if state == "modified" else "",
        )
    )
    after_block = "  <absent>" if after is None else _indent(
        _simple_projection(
            after,
            behavior_marker=(
                "~" if state == "modified" else "+" if state == "added" else "="
            ),
            step_marker=(
                "~" if state == "modified" else "+" if state == "added" else "="
            ),
            annotation=' {changed=["title"]}' if state == "modified" else "",
        )
    )
    if state == "no_changes":
        change_block = "  <none>"
    elif state == "modified":
        change_block = (
            '  {"fields":[{"after":"After","before":"Before","field":"title"}],'
            '"stepId":"step_simple","summary":"Changed step step_simple fields: title.",'
            '"type":"step_changed"}'
        )
    else:
        change_type = "behavior_added" if state == "added" else "behavior_removed"
        verb = "added" if state == "added" else "removed"
        change_block = (
            f'  {{"summary":"Behavior \'Simple behavior\' was {verb}.",'
            f'"type":"{change_type}"}}'
        )
    expected = (
        "DRAKON semantic diff\n"
        "format=drakon_text_v1\n"
        "behavior_id=behavior_simple\n"
        f"status={state}\n"
        f"before:\n{before_block}\n"
        f"after:\n{after_block}\n"
        f"changes:\n{change_block}\n"
    )

    assert semantic.status == state
    assert render_drakon_diff(before, after, diff=semantic) == expected
    assert render_drakon_diff(before, after) == expected


def test_nested_diff_overlay_is_byte_exact_for_changed_added_removed_and_moved() -> None:
    before = _nested_model()
    after = apply_behavior_commands(
        before,
        (
            UpdateStepCommand(
                command_id="change-decision",
                step_id="decision_authorized",
                patch=DecisionStepPatch(question="Authorization still valid?"),
            ),
            RemoveStepCommand(
                command_id="remove-recovery",
                step_id="step_retry_success",
            ),
            InsertStepCommand(
                command_id="insert-audit",
                sequence=LoopBodyRef(loop_id="loop_retry"),
                index=1,
                step=ActionDraftStep(title="Record retry"),
            ),
            MoveStepCommand(
                command_id="move-receipt",
                step_id="step_done",
                target_sequence=DecisionNoRef(decision_id="decision_authorized"),
                target_index=1,
            ),
        ),
    ).model
    inserted_id = next(
        step.id
        for step in _all_steps(after)
        if isinstance(step, ActionStep) and step.title == "Record retry"
    )
    before_decision = (
        '    [~] decision decision_authorized question="Payment authorized?"'
        ' {changed=["question"]}'
    )
    after_decision = (
        '    [~] decision decision_authorized question="Authorization still valid?"'
        ' {changed=["question"]}'
    )
    removed_change = (
        '  {"index":1,"location":{"kind":"loop_body","loopId":"loop_retry"},'
        '"stepId":"step_retry_success","summary":"Removed \'Continue after recovery\' '
        'from loop loop_retry body.","type":"step_removed"}'
    )
    added_change = (
        '  {"index":1,"location":{"kind":"loop_body","loopId":"loop_retry"},'
        f'"stepId":"{inserted_id}","summary":"Added \'Record retry\' to loop '
        'loop_retry body.","type":"step_added"}'
    )
    changed_change = (
        '  {"fields":[{"after":"Authorization still valid?",'
        '"before":"Payment authorized?","field":"question"}],'
        '"stepId":"decision_authorized","summary":"Changed step '
        'decision_authorized fields: question.","type":"step_changed"}'
    )
    moved_change = (
        '  {"from":{"kind":"behavior_body"},"fromIndex":2,"stepId":"step_done",'
        '"summary":"Moved \'Return receipt\' from behavior body to decision '
        'decision_authorized no branch.","to":{"decisionId":"decision_authorized",'
        '"kind":"decision_no"},"toIndex":1,"type":"step_moved"}'
    )
    expected = f'''DRAKON semantic diff
format=drakon_text_v1
behavior_id=behavior_payment
status=modified
before:
  [~] DRAKON behavior behavior_payment
  format=drakon_text_v1
  revision={before.revision}
  title="Process payment"
  description="Charge once and report the result"
  abstraction_level="system behavior"
  assumptions=["Gateway is reachable"]
  unresolved_questions=["Who owns cancellation?"]
  body:
    [=] action step_start title="Validate payment"
      intent="Reject malformed requests"
      invariants=["No charge before validation"]
      acceptance_criteria=["Invalid requests fail"]
{before_decision}
      yes:
        [=] loop loop_retry title="Retry transient failures"
          condition="Gateway remains unavailable"
          max_iterations=3
          body:
            [=] call step_charge title="Charge gateway"
              behavior_ref="behavior_charge"
            [-] outcome step_retry_success title="Continue after recovery"
              outcome_kind="success"
      no:
        [=] outcome step_denied title="Return authorization failure"
          outcome_kind="failure"
    [~] outcome step_done title="Return receipt" {{moved=true}}
      outcome_kind="return"
after:
  [~] DRAKON behavior behavior_payment
  format=drakon_text_v1
  revision={after.revision}
  title="Process payment"
  description="Charge once and report the result"
  abstraction_level="system behavior"
  assumptions=["Gateway is reachable"]
  unresolved_questions=["Who owns cancellation?"]
  body:
    [=] action step_start title="Validate payment"
      intent="Reject malformed requests"
      invariants=["No charge before validation"]
      acceptance_criteria=["Invalid requests fail"]
{after_decision}
      yes:
        [=] loop loop_retry title="Retry transient failures"
          condition="Gateway remains unavailable"
          max_iterations=3
          body:
            [=] call step_charge title="Charge gateway"
              behavior_ref="behavior_charge"
            [+] action {inserted_id} title="Record retry"
      no:
        [=] outcome step_denied title="Return authorization failure"
          outcome_kind="failure"
        [~] outcome step_done title="Return receipt" {{moved=true}}
          outcome_kind="return"
changes:
{removed_change}
{added_change}
{changed_change}
{moved_change}
'''

    rendered = render_drakon_diff(before, after)
    assert rendered == expected
    assert rendered.encode("utf-8") == expected.encode("utf-8")


def test_renderer_rejects_absent_inputs_and_mismatched_supplied_diff() -> None:
    before = _simple("Before")
    after = _simple("After")
    mismatched = diff_behavior(before, before)

    with pytest.raises(ValueError, match="at least one"):
        render_drakon_diff(None, None)
    with pytest.raises(ValueError, match="does not match"):
        render_drakon_diff(before, after, diff=mismatched)
    with pytest.raises(ValueError, match="side must"):
        render_drakon(before, side="sideways")
    assert DRAKON_TEXT_FORMAT_VERSION == "drakon_text_v1"


# --- VK3: separate behavior-change provenance ------------------------------------------------


def test_provenance_preserves_command_ids_evidence_targets_and_replacement_warning() -> None:
    from speccircuit_core.behavior import create_behavior_comparison_item
    from speccircuit_verification.provenance import (
        BehaviorChangeProvenance,
        build_behavior_change_provenance,
        conservative_target_for_command,
    )

    base = _nested_model()
    head_evidence = _source(HEAD_SHA)
    commands = (
        UpdateStepCommand(
            command_id="update-start",
            step_id="step_start",
            patch=ActionStepPatch(title="Validate payment carefully"),
            evidence=(head_evidence,),
            reason="Validation was tightened.",
        ),
        InsertStepCommand(
            command_id="insert-audit",
            sequence=DecisionNoRef(decision_id="decision_authorized"),
            index=0,
            step=ActionDraftStep(title="Record denial"),
        ),
        RemoveStepCommand(command_id="remove-done", step_id="step_done"),
        MoveStepCommand(
            command_id="move-charge",
            step_id="step_charge",
            target_sequence=LoopBodyRef(loop_id="loop_retry"),
            target_index=1,
        ),
        ReplaceDecisionBranchCommand(
            command_id="replace-yes",
            decision_id="decision_authorized",
            branch="yes",
            steps=(OutcomeDraftStep(title="Skip retries", outcome_kind="success"),),
        ),
    )
    result = apply_behavior_commands(base, commands)
    item = create_behavior_comparison_item(
        id="impact_payment",
        title="Process payment",
        classification="behavior_modified",
        confidence="high",
        before=base,
        after=result.model,
        summary="Payment flow changed.",
    )
    provenance = build_behavior_change_provenance(
        item,
        comparison_id="comparison_one",
        comparison_content_sha="1" * 64,
        commands=commands,
        result=result,
    )

    assert not provenance.replacement_used
    assert provenance.comparability == "exact"
    assert provenance.base_revision == base.revision
    assert provenance.target_revision == result.model.revision
    assert [command.command_id for command in provenance.commands] == [
        "update-start",
        "insert-audit",
        "remove-done",
        "move-charge",
        "replace-yes",
    ]
    by_id = {command.command_id: command for command in provenance.commands}
    assert by_id["update-start"].evidence == (head_evidence,)
    assert by_id["update-start"].reason == "Validation was tightened."
    assert by_id["update-start"].target.kind == "step"
    assert by_id["update-start"].target.step_id == "step_start"
    assert by_id["insert-audit"].target.kind == "decision_branch"
    assert by_id["insert-audit"].target.branch == "no"
    # The removed step no longer exists in the head revision, so the removal is grounded
    # to the sequence it left (the behavior body), not to an absent step.
    assert by_id["remove-done"].target.kind == "behavior"
    # The moved step landed in a branch that was then replaced wholesale, so it is absent
    # from the head model and the command cannot be grounded any further than general.
    assert by_id["move-charge"].target.kind == "general"
    assert by_id["replace-yes"].target.kind == "decision_branch"
    assert by_id["replace-yes"].target.branch == "yes"
    assert all(
        command.target.behavior_revision == result.model.revision
        for command in provenance.commands
    )
    # Provenance is a separate artifact: the diff, the models, and their hashes are untouched.
    assert diff_behavior(base, result.model) == item.diff
    assert item.after.revision == result.model.revision
    wire = provenance.model_dump_json(by_alias=True)
    assert BehaviorChangeProvenance.model_validate_json(wire) == provenance
    with pytest.raises(ValidationError, match="digest does not match"):
        BehaviorChangeProvenance.model_validate(
            {
                **provenance.model_dump(by_alias=True),
                "replacementUsed": True,
                "comparability": "lowered",
            }
        )

    replacement = ReplaceBehaviorCommand(
        command_id="replace-all",
        confidence="low",
        replacement=BehaviorDraft(
            title="Queue payment",
            body=(CallDraftStep(title="Queue", behavior_ref="behavior_queue"),),
        ),
    )
    replaced = apply_behavior_commands(base, (replacement,))
    replaced_item = create_behavior_comparison_item(
        id="impact_payment",
        title="Process payment",
        classification="behavior_modified",
        confidence="low",
        before=base,
        after=replaced.model,
        summary="Payment flow replaced.",
    )
    lowered = build_behavior_change_provenance(
        replaced_item,
        comparison_id="comparison_one",
        comparison_content_sha="1" * 64,
        commands=(replacement,),
        result=replaced,
    )
    assert lowered.replacement_used
    assert lowered.comparability == "lowered"
    assert lowered.commands[0].target.kind == "behavior"
    assert lowered.digest != provenance.digest

    unknown = RemoveStepCommand(command_id="remove-ghost", step_id="step_ghost")
    assert conservative_target_for_command(result.model, unknown).kind == "general"
    with pytest.raises(ValueError, match="does not match the item's after"):
        build_behavior_change_provenance(
            item,
            comparison_id="comparison_one",
            comparison_content_sha="1" * 64,
            commands=commands,
            result=replaced,
        )
    with pytest.raises(ValueError, match="verification links require a request ID"):
        build_behavior_change_provenance(
            item,
            comparison_id="comparison_one",
            comparison_content_sha="1" * 64,
            commands=commands,
            result=result,
            evidence_ids=("evd_one",),
        )
