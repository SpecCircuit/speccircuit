"""Strict immutable schemas for the product-owned behavior AST.

Canonical text is Unicode NFC with surrounding whitespace removed. Collections are
stored as tuples so frozen Pydantic models are deeply immutable. Confidence is the
normative enum, never a numeric probability conversion. Evidence revisions accept only
complete lowercase SHA-1 or SHA-256 object IDs; mutable refs and abbreviated SHAs fail.
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import PurePosixPath
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel

SCHEMA_VERSION = 1
MAX_BEHAVIOR_DEPTH = 20
MAX_BEHAVIOR_STEPS = 1_000

Label = Annotated[str, StringConstraints(min_length=1, max_length=500)]
Text = Annotated[str, StringConstraints(min_length=1, max_length=4_000)]
Identifier = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"),
]
GitObjectId = Annotated[
    str,
    StringConstraints(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$"),
]
Confidence = Literal["high", "medium", "low"]
SourceRole = Literal["implementation", "caller", "test", "config", "other"]
OutcomeKind = Literal["success", "failure", "return", "cancelled", "other"]


def _normalize_input(value: Any) -> Any:
    if isinstance(value, str):
        return unicodedata.normalize("NFC", value).strip()
    if isinstance(value, dict):
        return {key: _normalize_input(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_normalize_input(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_normalize_input(item) for item in value)
    return value


class StrictModel(BaseModel):
    """Frozen, extra-forbidding base with deterministic Unicode normalization."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        allow_inf_nan=False,
        frozen=True,
        extra="forbid",
        populate_by_name=True,
        revalidate_instances="always",
    )

    @model_validator(mode="before")
    @classmethod
    def normalize_input(cls, value: Any) -> Any:
        return _normalize_input(value)


class SourceRef(StrictModel):
    """Revision-qualified evidence location using a repository-relative POSIX path."""

    repo_relative_path: Annotated[str, StringConstraints(min_length=1, max_length=1_024)]
    revision: GitObjectId
    start_line: int | None = Field(default=None, ge=1, strict=True)
    end_line: int | None = Field(default=None, ge=1, strict=True)
    symbol: Label | None = None
    role: SourceRole
    note: Text | None = None

    @field_validator("repo_relative_path")
    @classmethod
    def validate_repo_relative_path(cls, value: str) -> str:
        if "\\" in value or value.startswith("/") or re.match(r"^[A-Za-z]:", value):
            raise ValueError("source path must be a repository-relative POSIX path")
        path = PurePosixPath(value)
        if value in {".", ".."} or any(part in {"", ".", ".."} for part in path.parts):
            raise ValueError("source path must not contain empty, dot, or parent segments")
        normalized = str(path)
        if normalized != value:
            raise ValueError("source path must already be normalized")
        return value

    @model_validator(mode="after")
    def validate_line_range(self) -> SourceRef:
        if self.end_line is not None and self.start_line is None:
            raise ValueError("end_line requires start_line")
        if self.end_line is not None and self.end_line < self.start_line:
            raise ValueError("end_line must be greater than or equal to start_line")
        return self


class BaseStep(StrictModel):
    id: Identifier
    source_refs: tuple[SourceRef, ...] = Field(default_factory=tuple)
    confidence: Confidence | None = None
    acceptance_criteria: tuple[Text, ...] = Field(default_factory=tuple)


class ActionStep(BaseStep):
    type: Literal["action"] = "action"
    title: Label
    intent: Text | None = None
    invariants: tuple[Text, ...] = Field(default_factory=tuple)


class DecisionStep(BaseStep):
    type: Literal["decision"] = "decision"
    question: Label
    yes: tuple[BehaviorStep, ...]
    no: tuple[BehaviorStep, ...]


class LoopStep(BaseStep):
    type: Literal["loop"] = "loop"
    title: Label
    condition: Text | None = None
    body: tuple[BehaviorStep, ...] = Field(min_length=1)
    max_iterations: int | None = Field(default=None, ge=1, strict=True)


class CallStep(BaseStep):
    type: Literal["call"] = "call"
    title: Label
    behavior_ref: Identifier | None = None


class OutcomeStep(BaseStep):
    type: Literal["outcome"] = "outcome"
    title: Label
    outcome_kind: OutcomeKind | None = None


BehaviorStep = Annotated[
    ActionStep | DecisionStep | LoopStep | CallStep | OutcomeStep,
    Field(discriminator="type"),
]


class DraftBaseStep(StrictModel):
    key: Identifier | None = None
    source_refs: tuple[SourceRef, ...] = Field(default_factory=tuple)
    confidence: Confidence | None = None
    acceptance_criteria: tuple[Text, ...] = Field(default_factory=tuple)


class ActionDraftStep(DraftBaseStep):
    type: Literal["action"] = "action"
    title: Label
    intent: Text | None = None
    invariants: tuple[Text, ...] = Field(default_factory=tuple)


class DecisionDraftStep(DraftBaseStep):
    type: Literal["decision"] = "decision"
    question: Label
    yes: tuple[BehaviorDraftStep, ...]
    no: tuple[BehaviorDraftStep, ...]


class LoopDraftStep(DraftBaseStep):
    type: Literal["loop"] = "loop"
    title: Label
    condition: Text | None = None
    body: tuple[BehaviorDraftStep, ...] = Field(min_length=1)
    max_iterations: int | None = Field(default=None, ge=1, strict=True)


class CallDraftStep(DraftBaseStep):
    type: Literal["call"] = "call"
    title: Label
    behavior_ref: Identifier | None = None


class OutcomeDraftStep(DraftBaseStep):
    type: Literal["outcome"] = "outcome"
    title: Label
    outcome_kind: OutcomeKind | None = None


BehaviorDraftStep = Annotated[
    ActionDraftStep
    | DecisionDraftStep
    | LoopDraftStep
    | CallDraftStep
    | OutcomeDraftStep,
    Field(discriminator="type"),
]


class BehaviorDraft(StrictModel):
    """Analyzer-authored behavior without authoritative IDs or revision."""

    title: Label
    description: Text | None = None
    abstraction_level: Label | None = None
    body: tuple[BehaviorDraftStep, ...] = Field(min_length=1)
    assumptions: tuple[Text, ...] = Field(default_factory=tuple)
    unresolved_questions: tuple[Text, ...] = Field(default_factory=tuple)

    @model_validator(mode="after")
    def validate_structure(self) -> BehaviorDraft:
        _validate_draft_structure(self.body)
        keys = [step.key for step in _walk_draft_steps(self.body) if step.key is not None]
        if len(keys) != len(set(keys)):
            raise ValueError("draft step keys must be unique within a behavior")
        return self


class BehaviorModel(StrictModel):
    """Canonical immutable behavior; missing revisions are product-computed on validation."""

    schema_version: Literal[SCHEMA_VERSION] = SCHEMA_VERSION
    id: Identifier
    title: Label
    description: Text | None = None
    abstraction_level: Label | None = None
    revision: str = Field(default="", pattern=r"^(?:|[0-9a-f]{64})$")
    body: tuple[BehaviorStep, ...] = Field(min_length=1)
    assumptions: tuple[Text, ...] = Field(default_factory=tuple)
    unresolved_questions: tuple[Text, ...] = Field(default_factory=tuple)

    @model_validator(mode="after")
    def validate_structure_and_revision(self) -> BehaviorModel:
        _validate_model_structure(self.body)
        from .canonical import compute_behavior_revision

        expected = compute_behavior_revision(self)
        if self.revision and self.revision != expected:
            raise ValueError("revision does not match canonical semantic content")
        object.__setattr__(self, "revision", expected)
        return self


def _walk_steps(steps: tuple[BehaviorStep, ...]):
    for step in steps:
        yield step
        if isinstance(step, DecisionStep):
            yield from _walk_steps(step.yes)
            yield from _walk_steps(step.no)
        elif isinstance(step, LoopStep):
            yield from _walk_steps(step.body)


def _walk_draft_steps(steps: tuple[BehaviorDraftStep, ...]):
    for step in steps:
        yield step
        if isinstance(step, DecisionDraftStep):
            yield from _walk_draft_steps(step.yes)
            yield from _walk_draft_steps(step.no)
        elif isinstance(step, LoopDraftStep):
            yield from _walk_draft_steps(step.body)


def _validate_bounds(steps: tuple[Any, ...], *, depth: int = 1) -> int:
    if steps and depth > MAX_BEHAVIOR_DEPTH:
        raise ValueError(f"behavior nesting exceeds maximum depth {MAX_BEHAVIOR_DEPTH}")
    count = 0
    for step in steps:
        count += 1
        if isinstance(step, (DecisionStep, DecisionDraftStep)):
            count += _validate_bounds(step.yes, depth=depth + 1)
            count += _validate_bounds(step.no, depth=depth + 1)
        elif isinstance(step, (LoopStep, LoopDraftStep)):
            count += _validate_bounds(step.body, depth=depth + 1)
        if count > MAX_BEHAVIOR_STEPS:
            raise ValueError(f"behavior exceeds maximum step count {MAX_BEHAVIOR_STEPS}")
    return count


def _validate_draft_structure(steps: tuple[BehaviorDraftStep, ...]) -> None:
    _validate_bounds(steps)


def _validate_model_structure(steps: tuple[BehaviorStep, ...]) -> None:
    _validate_bounds(steps)
    ids = [step.id for step in _walk_steps(steps)]
    if len(ids) != len(set(ids)):
        raise ValueError("step IDs must be unique within a behavior")


DecisionStep.model_rebuild(_types_namespace={"BehaviorStep": BehaviorStep})
LoopStep.model_rebuild(_types_namespace={"BehaviorStep": BehaviorStep})
DecisionDraftStep.model_rebuild(_types_namespace={"BehaviorDraftStep": BehaviorDraftStep})
LoopDraftStep.model_rebuild(_types_namespace={"BehaviorDraftStep": BehaviorDraftStep})
BehaviorDraft.model_rebuild(_types_namespace={"BehaviorDraftStep": BehaviorDraftStep})
BehaviorModel.model_rebuild(_types_namespace={"BehaviorStep": BehaviorStep})
