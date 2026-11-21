"""Typed behavior mutation protocol and atomic command application."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Annotated, Any, Literal, get_args

from pydantic import (
    Field,
    SerializationInfo,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from .canonical import materialize_draft_step, rebuild_behavior
from .models import (
    BehaviorDraft,
    BehaviorDraftStep,
    BehaviorModel,
    BehaviorStep,
    Confidence,
    DecisionStep,
    Identifier,
    Label,
    LoopStep,
    OutcomeKind,
    SourceRef,
    StrictModel,
    Text,
)


class BehaviorBodyRef(StrictModel):
    kind: Literal["behavior_body"] = "behavior_body"


class DecisionYesRef(StrictModel):
    kind: Literal["decision_yes"] = "decision_yes"
    decision_id: Identifier


class DecisionNoRef(StrictModel):
    kind: Literal["decision_no"] = "decision_no"
    decision_id: Identifier


class LoopBodyRef(StrictModel):
    kind: Literal["loop_body"] = "loop_body"
    loop_id: Identifier


SequenceRef = Annotated[
    BehaviorBodyRef | DecisionYesRef | DecisionNoRef | LoopBodyRef,
    Field(discriminator="kind"),
]


class _SparsePatch(StrictModel):
    """A patch serializes only the fields it sets.

    In a patch, an unset field means "leave unchanged" while an explicit ``null`` clears a
    nullable field. Serializing unset fields as ``null`` would turn one into the other, so a
    stored transaction would no longer validate or mean the same thing.
    """

    @model_serializer(mode="wrap")
    def serialize_set_fields(
        self, handler: SerializerFunctionWrapHandler, info: SerializationInfo
    ) -> dict[str, Any]:
        data = handler(self)
        keep = set(self.model_fields_set) | {"step_type"}
        names = {
            (field.alias if info.by_alias and field.alias else name): name
            for name, field in type(self).model_fields.items()
        }
        return {key: value for key, value in data.items() if names.get(key, key) in keep}


class CommonStepPatch(_SparsePatch):
    source_refs: tuple[SourceRef, ...] | None = None
    confidence: Confidence | None = None
    acceptance_criteria: tuple[Text, ...] | None = None

    @model_validator(mode="after")
    def require_valid_change(self):
        changed_fields = self.model_fields_set - {"step_type"}
        if not changed_fields:
            raise ValueError("update patch must contain at least one field")
        required_by_type = {
            "action": {"title", "invariants"},
            "decision": {"question"},
            "loop": {"title"},
            "call": {"title"},
            "outcome": {"title"},
        }
        non_nullable = {"source_refs", "acceptance_criteria"} | required_by_type.get(
            self.step_type, set()
        )
        invalid = sorted(
            field
            for field in changed_fields & non_nullable
            if getattr(self, field) is None
        )
        if invalid:
            raise ValueError(f"patch fields cannot be null: {', '.join(invalid)}")
        return self


class ActionStepPatch(CommonStepPatch):
    step_type: Literal["action"] = "action"
    title: Label | None = None
    intent: Text | None = None
    invariants: tuple[Text, ...] | None = None


class DecisionStepPatch(CommonStepPatch):
    step_type: Literal["decision"] = "decision"
    question: Label | None = None


class LoopStepPatch(CommonStepPatch):
    step_type: Literal["loop"] = "loop"
    title: Label | None = None
    condition: Text | None = None
    max_iterations: int | None = Field(default=None, ge=1, strict=True)


class CallStepPatch(CommonStepPatch):
    step_type: Literal["call"] = "call"
    title: Label | None = None
    behavior_ref: Identifier | None = None


class OutcomeStepPatch(CommonStepPatch):
    step_type: Literal["outcome"] = "outcome"
    title: Label | None = None
    outcome_kind: OutcomeKind | None = None


StepPatch = Annotated[
    ActionStepPatch
    | DecisionStepPatch
    | LoopStepPatch
    | CallStepPatch
    | OutcomeStepPatch,
    Field(discriminator="step_type"),
]


class CommandEnvelope(StrictModel):
    command_id: Identifier
    reason: Text | None = None
    evidence: tuple[SourceRef, ...] = Field(default_factory=tuple)
    confidence: Confidence | None = None


class InsertStepCommand(CommandEnvelope):
    type: Literal["insert_step"] = "insert_step"
    sequence: SequenceRef
    index: int = Field(ge=0, strict=True)
    step: BehaviorDraftStep


class RemoveStepCommand(CommandEnvelope):
    type: Literal["remove_step"] = "remove_step"
    step_id: Identifier


class MoveStepCommand(CommandEnvelope):
    type: Literal["move_step"] = "move_step"
    step_id: Identifier
    target_sequence: SequenceRef
    target_index: int = Field(ge=0, strict=True)


class UpdateStepCommand(CommandEnvelope):
    type: Literal["update_step"] = "update_step"
    step_id: Identifier
    patch: StepPatch


class ReplaceDecisionBranchCommand(CommandEnvelope):
    type: Literal["replace_decision_branch"] = "replace_decision_branch"
    decision_id: Identifier
    branch: Literal["yes", "no"]
    steps: tuple[BehaviorDraftStep, ...]


class ReplaceBehaviorCommand(CommandEnvelope):
    type: Literal["replace_behavior"] = "replace_behavior"
    replacement: BehaviorDraft


class BehaviorPatch(_SparsePatch):
    """Behavior-level fields a reviewer may correct without replacing the behavior."""

    title: Label | None = None
    description: Text | None = None
    abstraction_level: Label | None = None
    assumptions: tuple[Text, ...] | None = None
    unresolved_questions: tuple[Text, ...] | None = None

    @model_validator(mode="after")
    def require_valid_change(self) -> BehaviorPatch:
        if not self.model_fields_set:
            raise ValueError("behavior patch must contain at least one field")
        invalid = sorted(
            field
            for field in self.model_fields_set & {"title", "assumptions", "unresolved_questions"}
            if getattr(self, field) is None
        )
        if invalid:
            raise ValueError(f"patch fields cannot be null: {', '.join(invalid)}")
        return self


class UpdateBehaviorCommand(CommandEnvelope):
    type: Literal["update_behavior"] = "update_behavior"
    patch: BehaviorPatch


# The analyzer command union is frozen at version 1: its JSON schema is part of every
# analyzer prompt, so widening it would change prompts, cache keys, and stored digests.
ANALYZER_COMMAND_UNION_VERSION = 1
BehaviorCommand = Annotated[
    InsertStepCommand
    | RemoveStepCommand
    | MoveStepCommand
    | UpdateStepCommand
    | ReplaceDecisionBranchCommand
    | ReplaceBehaviorCommand,
    Field(discriminator="type"),
]

# Reviewer corrections (DRAKON, API, CLI, text) use version 2, which adds exactly one
# command so behavior-level fields can be corrected without a whole-behavior replacement.
CORRECTIVE_COMMAND_UNION_VERSION = 2
CorrectiveBehaviorCommand = Annotated[
    InsertStepCommand
    | RemoveStepCommand
    | MoveStepCommand
    | UpdateStepCommand
    | ReplaceDecisionBranchCommand
    | ReplaceBehaviorCommand
    | UpdateBehaviorCommand,
    Field(discriminator="type"),
]


class CommandTransaction(StrictModel):
    """Revision-qualified command list; command IDs are unique transaction seeds."""

    base_revision: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    commands: tuple[BehaviorCommand, ...]

    @model_validator(mode="after")
    def validate_command_ids(self) -> CommandTransaction:
        ids = [command.command_id for command in self.commands]
        if len(ids) != len(set(ids)):
            raise ValueError("command IDs must be unique within a transaction")
        return self


class CorrectiveCommandTransaction(StrictModel):
    """Revision-qualified corrective command list over the version-2 command union."""

    base_revision: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    commands: tuple[CorrectiveBehaviorCommand, ...]

    @model_validator(mode="after")
    def validate_command_ids(self) -> CorrectiveCommandTransaction:
        ids = [command.command_id for command in self.commands]
        if len(ids) != len(set(ids)):
            raise ValueError("command IDs must be unique within a transaction")
        return self


class CommandApplicationResult(StrictModel):
    model: BehaviorModel
    base_revision: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    target_revision: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    command_ids: tuple[Identifier, ...]
    replacement_used: bool = False

    @model_validator(mode="after")
    def validate_result(self) -> CommandApplicationResult:
        if self.target_revision != self.model.revision:
            raise ValueError("target revision must match the result model")
        if len(self.command_ids) != len(set(self.command_ids)):
            raise ValueError("command IDs must be unique within an application result")
        return self


CommandRejectionPhase = Literal[
    "base_model", "commands", "precondition", "apply", "canonicalize"
]
COMMAND_REJECTION_PHASES: tuple[CommandRejectionPhase, ...] = get_args(
    CommandRejectionPhase
)

CommandRejectionReason = Literal[
    "unclassified",
    "unknown_step",
    "unknown_decision",
    "unknown_loop",
    "index_out_of_range",
    "step_type_mismatch",
]
COMMAND_REJECTION_REASONS: tuple[CommandRejectionReason, ...] = get_args(
    CommandRejectionReason
)


class BehaviorCommandError(ValueError):
    """A command transaction failed without producing a partial model.

    ``phase`` names which stage of the transaction rejected it, drawn from
    ``COMMAND_REJECTION_PHASES``. The message interpolates the underlying cause,
    which can quote a model's own content, so a caller reporting the failure to a
    reviewer reads the phase instead of the text.

    ``reason`` narrows that further for the apply phase, whose failures are otherwise
    indistinguishable: a step ID the base never had reads exactly like a patch aimed at
    the wrong step type. Anything the layer does not classify stays ``"unclassified"``,
    and a caller falls back to the phase.
    """

    def __init__(
        self,
        message: str,
        *,
        phase: str = "apply",
        reason: str = "unclassified",
    ) -> None:
        super().__init__(message)
        self.phase = phase
        self.reason = reason


class _Rejection(ValueError):
    """An apply-phase failure that knows which curated reason it is."""

    def __init__(self, reason: CommandRejectionReason, message: str) -> None:
        super().__init__(message)
        self.reason: CommandRejectionReason = reason


@dataclass(frozen=True, slots=True)
class _Location:
    sequence: SequenceRef
    index: int
    step: BehaviorStep


def _find_step(steps: tuple[BehaviorStep, ...], step_id: str) -> BehaviorStep | None:
    for step in steps:
        if step.id == step_id:
            return step
        nested = None
        if isinstance(step, DecisionStep):
            nested = _find_step(step.yes, step_id) or _find_step(step.no, step_id)
        elif isinstance(step, LoopStep):
            nested = _find_step(step.body, step_id)
        if nested is not None:
            return nested
    return None


def _walk_ids(steps: tuple[BehaviorStep, ...]) -> Iterator[str]:
    """Step IDs in pre-order (a container before its children)."""

    for step in steps:
        yield step.id
        if isinstance(step, DecisionStep):
            yield from _walk_ids(step.yes)
            yield from _walk_ids(step.no)
        elif isinstance(step, LoopStep):
            yield from _walk_ids(step.body)


def _find_location(model: BehaviorModel, step_id: str) -> _Location | None:
    def visit(steps: tuple[BehaviorStep, ...], sequence: SequenceRef) -> _Location | None:
        for index, step in enumerate(steps):
            if step.id == step_id:
                return _Location(sequence, index, step)
            if isinstance(step, DecisionStep):
                found = visit(step.yes, DecisionYesRef(decision_id=step.id))
                if found is None:
                    found = visit(step.no, DecisionNoRef(decision_id=step.id))
                if found is not None:
                    return found
            elif isinstance(step, LoopStep):
                found = visit(step.body, LoopBodyRef(loop_id=step.id))
                if found is not None:
                    return found
        return None

    return visit(model.body, BehaviorBodyRef())


def _resolve_sequence(model: BehaviorModel, ref: SequenceRef) -> tuple[BehaviorStep, ...]:
    if isinstance(ref, BehaviorBodyRef):
        return model.body
    if isinstance(ref, (DecisionYesRef, DecisionNoRef)):
        step = _find_step(model.body, ref.decision_id)
        if not isinstance(step, DecisionStep):
            raise _Rejection(
                "unknown_decision",
                f"sequence references unknown decision: {ref.decision_id}",
            )
        return step.yes if isinstance(ref, DecisionYesRef) else step.no
    step = _find_step(model.body, ref.loop_id)
    if not isinstance(step, LoopStep):
        raise _Rejection(
            "unknown_loop", f"sequence references unknown loop: {ref.loop_id}"
        )
    return step.body


def _replace_step_in_tree(
    steps: tuple[BehaviorStep, ...],
    step_id: str,
    replacement: BehaviorStep,
) -> tuple[BehaviorStep, ...]:
    changed = False
    output: list[BehaviorStep] = []
    for step in steps:
        current = step
        if step.id == step_id:
            current = replacement
            changed = True
        elif isinstance(step, DecisionStep):
            yes = _replace_step_in_tree(step.yes, step_id, replacement)
            no = _replace_step_in_tree(step.no, step_id, replacement)
            if yes != step.yes or no != step.no:
                current = step.model_copy(update={"yes": yes, "no": no})
                changed = True
        elif isinstance(step, LoopStep):
            body = _replace_step_in_tree(step.body, step_id, replacement)
            if body != step.body:
                current = step.model_copy(update={"body": body})
                changed = True
        output.append(current)
    if not changed:
        return steps
    return tuple(output)


def _replace_sequence_unchecked(
    model: BehaviorModel,
    ref: SequenceRef,
    replacement: tuple[BehaviorStep, ...],
) -> BehaviorModel:
    if isinstance(ref, BehaviorBodyRef):
        return model.model_copy(update={"body": replacement})
    if isinstance(ref, (DecisionYesRef, DecisionNoRef)):
        parent = _find_step(model.body, ref.decision_id)
        if not isinstance(parent, DecisionStep):
            raise _Rejection(
                "unknown_decision",
                f"sequence references unknown decision: {ref.decision_id}",
            )
        field = "yes" if isinstance(ref, DecisionYesRef) else "no"
    else:
        parent = _find_step(model.body, ref.loop_id)
        if not isinstance(parent, LoopStep):
            raise _Rejection(
                "unknown_loop", f"sequence references unknown loop: {ref.loop_id}"
            )
        field = "body"
    changed_parent = parent.model_copy(update={field: replacement})
    body = _replace_step_in_tree(model.body, parent.id, changed_parent)
    return model.model_copy(update={"body": body})


def _materialize_steps(
    drafts: Sequence[BehaviorDraftStep],
    *,
    model: BehaviorModel,
    command_id: str,
    path: str,
    seed: str | None = None,
) -> tuple[BehaviorStep, ...]:
    return tuple(
        materialize_draft_step(
            step,
            behavior_id=model.id,
            seed=seed or f"command:{model.revision}:{command_id}",
            path=f"{path}/{index}",
        )
        for index, step in enumerate(drafts)
    )


def _apply_insert(model: BehaviorModel, command: InsertStepCommand) -> BehaviorModel:
    sequence = _resolve_sequence(model, command.sequence)
    if command.index > len(sequence):
        raise _Rejection(
            "index_out_of_range", "insert index is outside the target sequence"
        )
    inserted = _materialize_steps(
        (command.step,),
        model=model,
        command_id=command.command_id,
        path="insert",
    )[0]
    changed = sequence[: command.index] + (inserted,) + sequence[command.index :]
    return _replace_sequence_unchecked(model, command.sequence, changed)


def _apply_remove(model: BehaviorModel, command: RemoveStepCommand) -> BehaviorModel:
    location = _find_location(model, command.step_id)
    if location is None:
        raise _Rejection("unknown_step", f"unknown step: {command.step_id}")
    sequence = _resolve_sequence(model, location.sequence)
    changed = sequence[: location.index] + sequence[location.index + 1 :]
    return _replace_sequence_unchecked(model, location.sequence, changed)


def _apply_move(model: BehaviorModel, command: MoveStepCommand) -> BehaviorModel:
    location = _find_location(model, command.step_id)
    if location is None:
        raise _Rejection("unknown_step", f"unknown step: {command.step_id}")
    source = _resolve_sequence(model, location.sequence)
    without = source[: location.index] + source[location.index + 1 :]
    working = _replace_sequence_unchecked(model, location.sequence, without)
    target = _resolve_sequence(working, command.target_sequence)
    if command.target_index > len(target):
        raise _Rejection(
            "index_out_of_range",
            "move index is outside the post-removal target sequence",
        )
    changed = (
        target[: command.target_index]
        + (location.step,)
        + target[command.target_index :]
    )
    return _replace_sequence_unchecked(working, command.target_sequence, changed)


def _apply_update(model: BehaviorModel, command: UpdateStepCommand) -> BehaviorModel:
    location = _find_location(model, command.step_id)
    if location is None:
        raise _Rejection("unknown_step", f"unknown step: {command.step_id}")
    step = location.step
    if step.type != command.patch.step_type:
        raise _Rejection(
            "step_type_mismatch", "update patch type does not match target step type"
        )
    updates = command.patch.model_dump(
        mode="python",
        exclude={"step_type"},
        exclude_unset=True,
    )
    data = step.model_dump(mode="python")
    data.update(updates)
    replacement = type(step).model_validate(data)
    body = _replace_step_in_tree(model.body, step.id, replacement)
    return model.model_copy(update={"body": body})


def _apply_replace_branch(
    model: BehaviorModel,
    command: ReplaceDecisionBranchCommand,
) -> BehaviorModel:
    parent = _find_step(model.body, command.decision_id)
    if not isinstance(parent, DecisionStep):
        raise _Rejection(
            "unknown_decision", f"unknown decision: {command.decision_id}"
        )
    ref: SequenceRef = (
        DecisionYesRef(decision_id=command.decision_id)
        if command.branch == "yes"
        else DecisionNoRef(decision_id=command.decision_id)
    )
    steps = _materialize_steps(
        command.steps,
        model=model,
        command_id=command.command_id,
        path=f"decision/{command.decision_id}/{command.branch}",
    )
    return _replace_sequence_unchecked(model, ref, steps)


def _apply_replace_behavior(
    model: BehaviorModel,
    command: ReplaceBehaviorCommand,
) -> BehaviorModel:
    replacement = command.replacement
    # Seed and path match canonicalize_behavior_draft so a step whose semantics survive the
    # replacement keeps its ID; a command-scoped seed would rename every step of an
    # otherwise-unchanged body and report it as removed plus added.
    body = _materialize_steps(
        replacement.body,
        model=model,
        command_id=command.command_id,
        path="body",
        seed="draft",
    )
    return rebuild_behavior(
        model,
        title=replacement.title,
        description=replacement.description,
        abstraction_level=replacement.abstraction_level,
        body=body,
        assumptions=replacement.assumptions,
        unresolved_questions=replacement.unresolved_questions,
    )


def _apply_update_behavior(
    model: BehaviorModel,
    command: UpdateBehaviorCommand,
) -> BehaviorModel:
    updates = command.patch.model_dump(mode="python", exclude_unset=True)
    return model.model_copy(update=updates)


def _apply_one(
    model: BehaviorModel, command: BehaviorCommand | CorrectiveBehaviorCommand
) -> BehaviorModel:
    if isinstance(command, InsertStepCommand):
        return _apply_insert(model, command)
    if isinstance(command, RemoveStepCommand):
        return _apply_remove(model, command)
    if isinstance(command, MoveStepCommand):
        return _apply_move(model, command)
    if isinstance(command, UpdateStepCommand):
        return _apply_update(model, command)
    if isinstance(command, ReplaceDecisionBranchCommand):
        return _apply_replace_branch(model, command)
    if isinstance(command, ReplaceBehaviorCommand):
        return _apply_replace_behavior(model, command)
    if isinstance(command, UpdateBehaviorCommand):
        return _apply_update_behavior(model, command)
    raise TypeError(f"unsupported command: {type(command).__name__}")


@contextmanager
def _rejects_as(phase: CommandRejectionPhase) -> Iterator[None]:
    try:
        yield
    except BehaviorCommandError:
        raise
    except (TypeError, ValueError) as error:
        reason = error.reason if isinstance(error, _Rejection) else "unclassified"
        raise BehaviorCommandError(
            f"command transaction rejected during {phase}: {error}",
            phase=phase,
            reason=reason,
        ) from error


def apply_behavior_commands(
    base: BehaviorModel,
    commands: Sequence[BehaviorCommand | Mapping[str, Any]],
    *,
    expected_revision: str | None = None,
) -> CommandApplicationResult:
    """Apply commands atomically and return a newly validated canonical revision.

    Commands resolve sequentially against the private working copy. A same-sequence move's
    target index is interpreted after removal. No mutation reaches ``base``; any schema,
    reference, index, collision, or final-structure failure raises ``BehaviorCommandError``.
    """

    return _apply_transaction(
        base, commands, expected_revision=expected_revision, transaction_type=CommandTransaction
    )


def apply_corrective_commands(
    base: BehaviorModel,
    commands: Sequence[CorrectiveBehaviorCommand | Mapping[str, Any]],
    *,
    expected_revision: str | None = None,
    between_commands: Callable[[int], None] | None = None,
) -> CommandApplicationResult:
    """Apply a reviewer transaction over the version-2 corrective command union.

    Semantics are identical to ``apply_behavior_commands``; the only difference is that
    ``UpdateBehaviorCommand`` is accepted. ``between_commands`` is a fault-injection seam:
    it runs after each command on the private working copy, so a failure there proves no
    partial state escapes.
    """

    return _apply_transaction(
        base,
        commands,
        expected_revision=expected_revision,
        transaction_type=CorrectiveCommandTransaction,
        between_commands=between_commands,
    )


def _apply_transaction(
    base: BehaviorModel,
    commands: Sequence[Any],
    *,
    expected_revision: str | None,
    transaction_type: type[CommandTransaction] | type[CorrectiveCommandTransaction],
    between_commands: Callable[[int], None] | None = None,
) -> CommandApplicationResult:
    with _rejects_as("base_model"):
        base = BehaviorModel.model_validate(base)
    with _rejects_as("commands"):
        transaction = transaction_type.model_validate(
            {
                "base_revision": expected_revision or base.revision,
                "commands": tuple(commands),
            }
        )
    with _rejects_as("precondition"):
        if transaction.base_revision != base.revision:
            raise ValueError("base revision precondition failed")
    with _rejects_as("apply"):
        working = base
        replacement_used = False
        for position, command in enumerate(transaction.commands):
            working = _apply_one(working, command)
            if between_commands is not None:
                between_commands(position)
            replacement_used = replacement_used or isinstance(
                command, ReplaceBehaviorCommand
            )
    with _rejects_as("canonicalize"):
        canonical = rebuild_behavior(working)

    return CommandApplicationResult(
        model=canonical,
        base_revision=base.revision,
        target_revision=canonical.revision,
        command_ids=tuple(command.command_id for command in transaction.commands),
        replacement_used=replacement_used,
    )
