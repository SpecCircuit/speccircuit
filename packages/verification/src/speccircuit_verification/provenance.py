"""Separate behavior-change provenance linking commands to semantic targets and evidence.

This artifact preserves what the comparison pipeline used to discard: the command IDs,
their analyzer-cited source evidence, the conservatively derived semantic target each
command touched, and whether an exceptional whole-behavior replacement was used. It never
enters ``SemanticDiff``, ``BehaviorModel``, or any behavior/comparison hash, and it does
not change the ``schemaVersion: 1`` comparison wire format.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from speccircuit_core.behavior import (
    BehaviorBodyRef,
    BehaviorCommand,
    BehaviorComparisonItem,
    BehaviorModel,
    BehaviorStep,
    CommandApplicationResult,
    CommandTransaction,
    DecisionNoRef,
    DecisionStep,
    DecisionYesRef,
    InsertStepCommand,
    LoopBodyRef,
    LoopStep,
    MoveStepCommand,
    OutcomeStep,
    RemoveStepCommand,
    ReplaceBehaviorCommand,
    ReplaceDecisionBranchCommand,
    SequenceRef,
    SourceRef,
    UpdateStepCommand,
)
from speccircuit_core.execution import ContractModel, Identifier, Sha256Hex, compute_digest

from .models import VERIFICATION_SCHEMA_VERSION, Text, VerificationTarget

CommandType = Literal[
    "insert_step",
    "remove_step",
    "move_step",
    "update_step",
    "replace_decision_branch",
    "replace_behavior",
]
Comparability = Literal["exact", "lowered"]


def _sorted_unique(values: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(sorted(set(values)))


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


def _containing_sequence(model: BehaviorModel, step_id: str) -> SequenceRef | None:
    def visit(steps: tuple[BehaviorStep, ...], sequence: SequenceRef) -> SequenceRef | None:
        for step in steps:
            if step.id == step_id:
                return sequence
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


def _behavior_target(model: BehaviorModel, kind: str = "behavior") -> VerificationTarget:
    return VerificationTarget(kind=kind, behavior_id=model.id, behavior_revision=model.revision)


def _step_target(model: BehaviorModel, step: BehaviorStep) -> VerificationTarget:
    kind = (
        "loop"
        if isinstance(step, LoopStep)
        else "outcome"
        if isinstance(step, OutcomeStep)
        else "step"
    )
    return VerificationTarget(
        kind=kind,
        behavior_id=model.id,
        behavior_revision=model.revision,
        step_id=step.id,
    )


def target_for_sequence(model: BehaviorModel, sequence: SequenceRef) -> VerificationTarget:
    """Map a sequence container to the exact target that owns it, or ``general``."""

    if isinstance(sequence, BehaviorBodyRef):
        return _behavior_target(model)
    if isinstance(sequence, (DecisionYesRef, DecisionNoRef)):
        decision = _find_step(model.body, sequence.decision_id)
        if not isinstance(decision, DecisionStep):
            return _behavior_target(model, "general")
        return VerificationTarget(
            kind="decision_branch",
            behavior_id=model.id,
            behavior_revision=model.revision,
            step_id=decision.id,
            branch="yes" if isinstance(sequence, DecisionYesRef) else "no",
        )
    loop = _find_step(model.body, sequence.loop_id)
    if not isinstance(loop, LoopStep):
        return _behavior_target(model, "general")
    return VerificationTarget(
        kind="loop", behavior_id=model.id, behavior_revision=model.revision, step_id=loop.id
    )


def conservative_target_for_command(
    model: BehaviorModel, command: BehaviorCommand, *, base: BehaviorModel | None = None
) -> VerificationTarget:
    """Return the single exact target a command is grounded to, or ``general``.

    ``model`` is the revision the target is bound to (normally the mutated head model).
    ``base`` optionally supplies the pre-mutation model so removals can be located in the
    sequence they were removed from. Anything that cannot be grounded to exactly one
    behavior, step, branch, loop, or outcome stays ``general`` bound to ``model``.
    """

    model = BehaviorModel.model_validate(model)
    if isinstance(command, ReplaceBehaviorCommand):
        return _behavior_target(model)
    if isinstance(command, InsertStepCommand):
        return target_for_sequence(model, command.sequence)
    if isinstance(command, ReplaceDecisionBranchCommand):
        sequence: SequenceRef = (
            DecisionYesRef(decision_id=command.decision_id)
            if command.branch == "yes"
            else DecisionNoRef(decision_id=command.decision_id)
        )
        target = target_for_sequence(model, sequence)
        return target if target.kind == "decision_branch" else _behavior_target(model, "general")
    if isinstance(command, (UpdateStepCommand, MoveStepCommand, RemoveStepCommand)):
        step = _find_step(model.body, command.step_id)
        if step is not None:
            return _step_target(model, step)
        if isinstance(command, RemoveStepCommand) and base is not None:
            sequence = _containing_sequence(base, command.step_id)
            if sequence is not None:
                return target_for_sequence(model, sequence)
        return _behavior_target(model, "general")
    return _behavior_target(model, "general")


class CommandProvenance(ContractModel):
    """One applied command, its analyzer evidence, and its conservative semantic target."""

    command_id: Identifier
    command_type: CommandType
    target: VerificationTarget
    evidence: tuple[SourceRef, ...] = Field(default_factory=tuple)
    reason: Text | None = None


class BehaviorChangeProvenance(ContractModel):
    """Lineage from a comparison item's commands to targets, evidence, and decisions."""

    schema_version: Literal[VERIFICATION_SCHEMA_VERSION] = VERIFICATION_SCHEMA_VERSION
    comparison_id: Identifier
    comparison_content_sha: Sha256Hex
    item_id: Identifier
    behavior_id: Identifier
    base_revision: Sha256Hex | None = None
    target_revision: Sha256Hex | None = None
    commands: tuple[CommandProvenance, ...] = Field(default_factory=tuple)
    replacement_used: bool = False
    comparability: Comparability = "exact"
    request_id: Identifier | None = None
    evidence_ids: tuple[Identifier, ...] = Field(default_factory=tuple)
    assessment_ids: tuple[Identifier, ...] = Field(default_factory=tuple)
    gate_decision_ids: tuple[Identifier, ...] = Field(default_factory=tuple)
    digest: Sha256Hex

    @field_validator("schema_version", mode="before")
    @classmethod
    def validate_schema_version_is_integer(cls, value: Any) -> Any:
        if type(value) is not int:
            raise ValueError("schemaVersion must be an integer")
        return value

    @model_validator(mode="after")
    def validate_provenance(self) -> BehaviorChangeProvenance:
        if self.comparability != ("lowered" if self.replacement_used else "exact"):
            raise ValueError("comparability must reflect replacement use")
        ids = [command.command_id for command in self.commands]
        if len(ids) != len(set(ids)):
            raise ValueError("command IDs must be unique")
        if self.commands and self.target_revision is None:
            raise ValueError("commands require a target revision")
        for command in self.commands:
            if command.target.behavior_revision != self.target_revision:
                raise ValueError("command target must be bound to the target revision")
            if command.target.behavior_id != self.behavior_id:
                raise ValueError("command target must belong to the behavior")
        if self.request_id is None and (
            self.evidence_ids or self.assessment_ids or self.gate_decision_ids
        ):
            raise ValueError("verification links require a request ID")
        object.__setattr__(self, "evidence_ids", _sorted_unique(self.evidence_ids))
        object.__setattr__(self, "assessment_ids", _sorted_unique(self.assessment_ids))
        object.__setattr__(self, "gate_decision_ids", _sorted_unique(self.gate_decision_ids))
        if self.digest != compute_provenance_digest(self):
            raise ValueError("provenance digest does not match its content")
        return self


def compute_provenance_digest(provenance: BehaviorChangeProvenance) -> str:
    return compute_digest(provenance.model_dump(mode="json", by_alias=True, exclude={"digest"}))


def _command_type(command: BehaviorCommand) -> CommandType:
    return command.type  # type: ignore[return-value]


def build_behavior_change_provenance(
    item: BehaviorComparisonItem,
    *,
    comparison_id: str,
    comparison_content_sha: str,
    commands: CommandTransaction | Sequence[BehaviorCommand] = (),
    result: CommandApplicationResult | None = None,
    request_id: str | None = None,
    evidence_ids: Sequence[str] = (),
    assessment_ids: Sequence[str] = (),
    gate_decision_ids: Sequence[str] = (),
) -> BehaviorChangeProvenance:
    """Build provenance for one comparison item from its applied command transaction.

    Every command target is bound to the item's ``after`` revision. A command that cannot
    be grounded to one target stays ``general``. ``replacement_used`` is copied from the
    application result and lowers comparability visibly.
    """

    item = BehaviorComparisonItem.model_validate(item)
    command_list: tuple[BehaviorCommand, ...] = (
        commands.commands if isinstance(commands, CommandTransaction) else tuple(commands)
    )
    replacement_used = False
    if result is not None:
        if item.after is None or result.target_revision != item.after.revision:
            raise ValueError("command result does not match the item's after revision")
        if item.before is not None and result.base_revision != item.before.revision:
            raise ValueError("command result does not match the item's before revision")
        expected_ids = tuple(command.command_id for command in command_list)
        if result.command_ids != expected_ids:
            raise ValueError("command result does not match the supplied commands")
        replacement_used = result.replacement_used
    elif command_list:
        raise ValueError("commands require their application result")
    if command_list and item.after is None:
        raise ValueError("commands require an after model")
    provenance_commands = tuple(
        CommandProvenance(
            command_id=command.command_id,
            command_type=_command_type(command),
            target=conservative_target_for_command(item.after, command, base=item.before),
            evidence=command.evidence,
            reason=command.reason,
        )
        for command in command_list
    )
    values = {
        "comparison_id": comparison_id,
        "comparison_content_sha": comparison_content_sha,
        "item_id": item.id,
        "behavior_id": item.diff.behavior_id,
        "base_revision": None if item.before is None else item.before.revision,
        "target_revision": None if item.after is None else item.after.revision,
        "commands": provenance_commands,
        "replacement_used": replacement_used,
        "comparability": "lowered" if replacement_used else "exact",
        "request_id": request_id,
        "evidence_ids": tuple(sorted(set(evidence_ids))),
        "assessment_ids": tuple(sorted(set(assessment_ids))),
        "gate_decision_ids": tuple(sorted(set(gate_decision_ids))),
        "digest": "0" * 64,
    }
    draft = BehaviorChangeProvenance.model_construct(**values)
    values["digest"] = compute_provenance_digest(draft)
    return BehaviorChangeProvenance(**values)


__all__ = [
    "BehaviorChangeProvenance",
    "CommandProvenance",
    "CommandType",
    "Comparability",
    "build_behavior_change_provenance",
    "compute_provenance_digest",
    "conservative_target_for_command",
    "target_for_sequence",
]
