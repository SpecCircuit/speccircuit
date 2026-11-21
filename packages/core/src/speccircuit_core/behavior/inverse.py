"""Synthesize a corrective command list that turns one revision into another.

Undo is never a deletion: it is an ordinary transaction whose commands are derived from
the two revisions and validated like any other. Moves, field updates, behavior-level
patches, and removals reproduce the target exactly. A step that exists only in the target
is re-inserted from its content; insertion assigns command-scoped IDs, so such a subtree
comes back semantically equal but under new step IDs. ``synthesize_commands`` reports
whether the result is exact.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass

from .canonical import rebuild_behavior
from .commands import (
    ActionStepPatch,
    BehaviorBodyRef,
    BehaviorPatch,
    CallStepPatch,
    CorrectiveBehaviorCommand,
    DecisionNoRef,
    DecisionStepPatch,
    DecisionYesRef,
    InsertStepCommand,
    LoopBodyRef,
    LoopStepPatch,
    MoveStepCommand,
    OutcomeStepPatch,
    RemoveStepCommand,
    SequenceRef,
    UpdateBehaviorCommand,
    UpdateStepCommand,
    _apply_one,
    _find_location,
    _find_step,
    _walk_ids,
)
from .models import (
    ActionDraftStep,
    ActionStep,
    BehaviorDraftStep,
    BehaviorModel,
    BehaviorStep,
    CallDraftStep,
    CallStep,
    DecisionDraftStep,
    DecisionStep,
    LoopDraftStep,
    LoopStep,
    OutcomeDraftStep,
    OutcomeStep,
)

_BEHAVIOR_FIELDS = (
    "title",
    "description",
    "abstraction_level",
    "assumptions",
    "unresolved_questions",
)
_CHILD_FIELDS = frozenset({"id", "type", "yes", "no", "body"})
_PATCH_TYPES = {
    "action": ActionStepPatch,
    "decision": DecisionStepPatch,
    "loop": LoopStepPatch,
    "call": CallStepPatch,
    "outcome": OutcomeStepPatch,
}


class CommandSynthesisError(ValueError):
    """The two revisions cannot be related by corrective commands."""


@dataclass(frozen=True, slots=True)
class SynthesizedCommands:
    commands: tuple[CorrectiveBehaviorCommand, ...]
    result: BehaviorModel
    exact: bool


def step_to_draft(step: BehaviorStep) -> BehaviorDraftStep:
    """Convert a canonical step subtree back to draft form (IDs are not carried)."""

    common = {
        "source_refs": step.source_refs,
        "confidence": step.confidence,
        "acceptance_criteria": step.acceptance_criteria,
    }
    if isinstance(step, ActionStep):
        return ActionDraftStep(
            **common, title=step.title, intent=step.intent, invariants=step.invariants
        )
    if isinstance(step, DecisionStep):
        return DecisionDraftStep(
            **common,
            question=step.question,
            yes=tuple(step_to_draft(child) for child in step.yes),
            no=tuple(step_to_draft(child) for child in step.no),
        )
    if isinstance(step, LoopStep):
        return LoopDraftStep(
            **common,
            title=step.title,
            condition=step.condition,
            body=tuple(step_to_draft(child) for child in step.body),
            max_iterations=step.max_iterations,
        )
    if isinstance(step, CallStep):
        return CallDraftStep(**common, title=step.title, behavior_ref=step.behavior_ref)
    if isinstance(step, OutcomeStep):
        return OutcomeDraftStep(**common, title=step.title, outcome_kind=step.outcome_kind)
    raise TypeError(f"unsupported step: {type(step).__name__}")


def _step_patch(current: BehaviorStep, target: BehaviorStep):
    current_fields = current.model_dump(mode="python")
    target_fields = target.model_dump(mode="python")
    changed = {
        name: target_fields[name]
        for name in target_fields
        if name not in _CHILD_FIELDS and current_fields.get(name) != target_fields[name]
    }
    if not changed:
        return None
    return _PATCH_TYPES[target.type](**changed)


def synthesize_commands(
    source: BehaviorModel,
    target: BehaviorModel,
    *,
    command_prefix: str = "undo",
) -> SynthesizedCommands:
    """Return commands that turn ``source`` into ``target`` and the resulting model."""

    source = BehaviorModel.model_validate(source)
    target = BehaviorModel.model_validate(target)
    if source.id != target.id:
        raise CommandSynthesisError("revisions belong to different behaviors")

    counter = itertools.count(1)
    commands: list[CorrectiveBehaviorCommand] = []
    working = source
    created: set[str] = set()

    def next_id() -> str:
        return f"{command_prefix}-{next(counter)}"

    def emit(command: CorrectiveBehaviorCommand) -> None:
        nonlocal working
        try:
            working = _apply_one(working, command)
        except (TypeError, ValueError) as error:
            raise CommandSynthesisError("revisions cannot be related by commands") from error
        commands.append(command)

    patch = {
        name: getattr(target, name)
        for name in _BEHAVIOR_FIELDS
        if getattr(source, name) != getattr(target, name)
    }
    if patch:
        emit(UpdateBehaviorCommand(command_id=next_id(), patch=BehaviorPatch(**patch)))

    def place(steps: tuple[BehaviorStep, ...], ref: SequenceRef) -> None:
        for index, wanted in enumerate(steps):
            location = _find_location(working, wanted.id)
            if location is None:
                before = set(_walk_ids(working.body))
                emit(
                    InsertStepCommand(
                        command_id=next_id(),
                        sequence=ref,
                        index=index,
                        step=step_to_draft(wanted),
                    )
                )
                created.update(set(_walk_ids(working.body)) - before)
                continue
            if (location.sequence, location.index) != (ref, index):
                emit(
                    MoveStepCommand(
                        command_id=next_id(),
                        step_id=wanted.id,
                        target_sequence=ref,
                        target_index=index,
                    )
                )
            current = _find_step(working.body, wanted.id)
            if current is None or current.type != wanted.type:
                raise CommandSynthesisError("a step changed type under the same ID")
            step_patch = _step_patch(current, wanted)
            if step_patch is not None:
                emit(UpdateStepCommand(command_id=next_id(), step_id=wanted.id, patch=step_patch))
            if isinstance(wanted, DecisionStep):
                place(wanted.yes, DecisionYesRef(decision_id=wanted.id))
                place(wanted.no, DecisionNoRef(decision_id=wanted.id))
            elif isinstance(wanted, LoopStep):
                place(wanted.body, LoopBodyRef(loop_id=wanted.id))

    place(target.body, BehaviorBodyRef())

    wanted_ids = set(_walk_ids(target.body)) | created
    for step_id in tuple(_walk_ids(working.body)):
        if step_id in wanted_ids or _find_step(working.body, step_id) is None:
            continue
        emit(RemoveStepCommand(command_id=next_id(), step_id=step_id))

    try:
        result = rebuild_behavior(working)
    except (TypeError, ValueError) as error:
        raise CommandSynthesisError("synthesized commands do not yield a valid model") from error
    return SynthesizedCommands(
        commands=tuple(commands), result=result, exact=result.revision == target.revision
    )


__all__ = ["CommandSynthesisError", "SynthesizedCommands", "step_to_draft", "synthesize_commands"]
