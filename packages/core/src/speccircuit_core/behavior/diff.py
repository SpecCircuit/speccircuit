"""Pure deterministic semantic diff for canonical behavior revisions."""

from __future__ import annotations

from bisect import bisect_left
from typing import Annotated, Any, Literal

from pydantic import Field, model_validator

from .commands import BehaviorBodyRef, DecisionNoRef, DecisionYesRef, LoopBodyRef, SequenceRef
from .models import (
    BehaviorModel,
    BehaviorStep,
    DecisionStep,
    Identifier,
    LoopStep,
    StrictModel,
    Text,
)

FieldScalar = str | int | float | bool | None
FieldValue = FieldScalar | tuple[FieldScalar, ...]


class FieldChange(StrictModel):
    field: str = Field(min_length=1, max_length=128)
    before: FieldValue
    after: FieldValue


class StepAddedChange(StrictModel):
    type: Literal["step_added"] = "step_added"
    step_id: Identifier
    location: SequenceRef
    index: int = Field(ge=0, strict=True)
    summary: Text


class StepRemovedChange(StrictModel):
    type: Literal["step_removed"] = "step_removed"
    step_id: Identifier
    location: SequenceRef
    index: int = Field(ge=0, strict=True)
    summary: Text


class StepMovedChange(StrictModel):
    type: Literal["step_moved"] = "step_moved"
    step_id: Identifier
    from_sequence: SequenceRef = Field(alias="from")
    to_sequence: SequenceRef = Field(alias="to")
    from_index: int = Field(alias="fromIndex", ge=0, strict=True)
    to_index: int = Field(alias="toIndex", ge=0, strict=True)
    summary: Text


class StepChangedChange(StrictModel):
    type: Literal["step_changed"] = "step_changed"
    step_id: Identifier
    fields: tuple[FieldChange, ...] = Field(min_length=1)
    summary: Text


class BehaviorChangedChange(StrictModel):
    type: Literal["behavior_changed"] = "behavior_changed"
    fields: tuple[FieldChange, ...] = Field(min_length=1)
    summary: Text


class BehaviorPresenceChange(StrictModel):
    type: Literal["behavior_added", "behavior_removed"]
    summary: Text


SemanticChange = Annotated[
    StepAddedChange
    | StepRemovedChange
    | StepMovedChange
    | StepChangedChange
    | BehaviorChangedChange
    | BehaviorPresenceChange,
    Field(discriminator="type"),
]


class SemanticDiff(StrictModel):
    behavior_id: Identifier
    base_revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    target_revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    status: Literal["no_changes", "modified", "added", "removed"]
    changes: tuple[SemanticChange, ...] = Field(default_factory=tuple)

    @model_validator(mode="after")
    def validate_shape(self) -> SemanticDiff:
        presence_types = [
            change.type
            for change in self.changes
            if isinstance(change, BehaviorPresenceChange)
        ]
        if self.status in {"no_changes", "modified"}:
            if self.base_revision is None or self.target_revision is None:
                raise ValueError(f"{self.status} diff requires both revisions")
            if self.status == "no_changes":
                if self.changes:
                    raise ValueError("no_changes diff must have no changes")
                if self.base_revision != self.target_revision:
                    raise ValueError("no_changes diff requires equal revisions")
            if self.status == "modified":
                if not self.changes:
                    raise ValueError("modified diff must contain at least one change")
                if self.base_revision == self.target_revision:
                    raise ValueError("modified diff requires different revisions")
            if presence_types:
                raise ValueError(f"{self.status} diff cannot contain presence changes")
        elif self.status == "added":
            if self.base_revision is not None or self.target_revision is None:
                raise ValueError("added behavior requires target revision only")
            if presence_types != ["behavior_added"] or len(self.changes) != 1:
                raise ValueError("added diff must contain exactly behavior_added")
        elif self.status == "removed":
            if self.base_revision is None or self.target_revision is not None:
                raise ValueError("removed behavior requires base revision only")
            if presence_types != ["behavior_removed"] or len(self.changes) != 1:
                raise ValueError("removed diff must contain exactly behavior_removed")
        return self


class _StepLocation(StrictModel):
    sequence: SequenceRef
    index: int
    step: BehaviorStep


def _locations(model: BehaviorModel) -> dict[str, _StepLocation]:
    result: dict[str, _StepLocation] = {}

    def visit(steps: tuple[BehaviorStep, ...], sequence: SequenceRef) -> None:
        for index, step in enumerate(steps):
            result[step.id] = _StepLocation(sequence=sequence, index=index, step=step)
            if isinstance(step, DecisionStep):
                visit(step.yes, DecisionYesRef(decision_id=step.id))
                visit(step.no, DecisionNoRef(decision_id=step.id))
            elif isinstance(step, LoopStep):
                visit(step.body, LoopBodyRef(loop_id=step.id))

    visit(model.body, BehaviorBodyRef())
    return result


def _field_changes(before: dict[str, Any], after: dict[str, Any]) -> tuple[FieldChange, ...]:
    changes = []
    for field in sorted(before.keys() | after.keys()):
        old = before.get(field)
        new = after.get(field)
        if old != new:
            changes.append(FieldChange(field=field, before=old, after=new))
    return tuple(changes)


def _behavior_fields(model: BehaviorModel) -> dict[str, Any]:
    return {
        "abstractionLevel": model.abstraction_level,
        "assumptions": list(model.assumptions),
        "description": model.description,
        "title": model.title,
        "unresolvedQuestions": list(model.unresolved_questions),
    }


def _step_fields(step: BehaviorStep) -> dict[str, Any]:
    fields = step.model_dump(
        mode="json",
        by_alias=True,
        exclude={"id", "source_refs", "confidence", "yes", "no", "body"},
    )
    return fields


def _step_label(step: BehaviorStep) -> str:
    if isinstance(step, DecisionStep):
        return step.question
    return step.title


def _sequence_name(sequence: SequenceRef) -> str:
    if isinstance(sequence, BehaviorBodyRef):
        return "behavior body"
    if isinstance(sequence, DecisionYesRef):
        return f"decision {sequence.decision_id} yes branch"
    if isinstance(sequence, DecisionNoRef):
        return f"decision {sequence.decision_id} no branch"
    return f"loop {sequence.loop_id} body"


def _lis_ids(
    step_ids: list[str],
    target_locations: dict[str, _StepLocation],
) -> set[str]:
    """Return one deterministic longest order-preserving subset of ``step_ids``."""

    if not step_ids:
        return set()
    tails: list[int] = []
    tail_indices: list[int] = []
    predecessors = [-1] * len(step_ids)
    for index, step_id in enumerate(step_ids):
        target_index = target_locations[step_id].index
        position = bisect_left(tails, target_index)
        if position:
            predecessors[index] = tail_indices[position - 1]
        if position == len(tails):
            tails.append(target_index)
            tail_indices.append(index)
        else:
            tails[position] = target_index
            tail_indices[position] = index

    stable: set[str] = set()
    cursor = tail_indices[-1]
    while cursor >= 0:
        stable.add(step_ids[cursor])
        cursor = predecessors[cursor]
    return stable


def _stable_same_sequence_ids(
    old: dict[str, _StepLocation],
    new: dict[str, _StepLocation],
    common_ids: set[str],
) -> set[str]:
    """Exclude cross-sequence migrants, then retain a deterministic LIS per sequence."""

    sequences: list[SequenceRef] = []
    for step_id, location in old.items():
        if (
            step_id in common_ids
            and new[step_id].sequence == location.sequence
            and location.sequence not in sequences
        ):
            sequences.append(location.sequence)

    stable: set[str] = set()
    for sequence in sequences:
        peers = [
            step_id
            for step_id, location in old.items()
            if step_id in common_ids
            and location.sequence == sequence
            and new[step_id].sequence == sequence
        ]
        stable.update(_lis_ids(peers, new))
    return stable


def diff_behavior(
    before: BehaviorModel | None,
    after: BehaviorModel | None,
) -> SemanticDiff:
    """Derive semantic changes without command provenance, evidence, or layout state.

    Added/removed siblings do not make unchanged siblings appear moved: movement compares
    relative order among IDs common to both revisions, as well as owning sequence.
    """

    if before is None and after is None:
        raise ValueError("at least one behavior revision is required")
    if before is not None:
        before = BehaviorModel.model_validate(before)
    if after is not None:
        after = BehaviorModel.model_validate(after)
    if before is None:
        assert after is not None
        return SemanticDiff(
            behavior_id=after.id,
            target_revision=after.revision,
            status="added",
            changes=(
                BehaviorPresenceChange(
                    type="behavior_added",
                    summary=f"Behavior '{after.title}' was added.",
                ),
            ),
        )
    if after is None:
        return SemanticDiff(
            behavior_id=before.id,
            base_revision=before.revision,
            status="removed",
            changes=(
                BehaviorPresenceChange(
                    type="behavior_removed",
                    summary=f"Behavior '{before.title}' was removed.",
                ),
            ),
        )
    if before.id != after.id:
        raise ValueError("cannot diff two different behavior identities")
    if before.revision == after.revision:
        return SemanticDiff(
            behavior_id=before.id,
            base_revision=before.revision,
            target_revision=after.revision,
            status="no_changes",
        )

    changes: list[SemanticChange] = []
    metadata = _field_changes(_behavior_fields(before), _behavior_fields(after))
    if metadata:
        fields = ", ".join(change.field for change in metadata)
        changes.append(
            BehaviorChangedChange(
                fields=metadata,
                summary=f"Changed behavior fields: {fields}.",
            )
        )

    old = _locations(before)
    new = _locations(after)
    old_ids = set(old)
    new_ids = set(new)
    common_ids = old_ids & new_ids
    stable_same_sequence_ids = _stable_same_sequence_ids(old, new, common_ids)

    for step_id, location in old.items():
        if step_id not in new_ids:
            changes.append(
                StepRemovedChange(
                    step_id=step_id,
                    location=location.sequence,
                    index=location.index,
                    summary=f"Removed {_step_label(location.step)!r} from "
                    f"{_sequence_name(location.sequence)}.",
                )
            )
    for step_id, location in new.items():
        if step_id not in old_ids:
            changes.append(
                StepAddedChange(
                    step_id=step_id,
                    location=location.sequence,
                    index=location.index,
                    summary=f"Added {_step_label(location.step)!r} to "
                    f"{_sequence_name(location.sequence)}.",
                )
            )
    for step_id, location in old.items():
        if step_id not in common_ids:
            continue
        target = new[step_id]
        moved = (
            location.sequence != target.sequence
            or step_id not in stable_same_sequence_ids
        )
        if moved:
            changes.append(
                StepMovedChange(
                    step_id=step_id,
                    from_sequence=location.sequence,
                    from_index=location.index,
                    to_sequence=target.sequence,
                    to_index=target.index,
                    summary=(
                        f"Moved {_step_label(location.step)!r} from "
                        f"{_sequence_name(location.sequence)} to "
                        f"{_sequence_name(target.sequence)}."
                    ),
                )
            )
        fields = _field_changes(_step_fields(location.step), _step_fields(target.step))
        if fields:
            names = ", ".join(change.field for change in fields)
            changes.append(
                StepChangedChange(
                    step_id=step_id,
                    fields=fields,
                    summary=f"Changed step {step_id} fields: {names}.",
                )
            )

    return SemanticDiff(
        behavior_id=before.id,
        base_revision=before.revision,
        target_revision=after.revision,
        status="modified",
        changes=tuple(changes),
    )
