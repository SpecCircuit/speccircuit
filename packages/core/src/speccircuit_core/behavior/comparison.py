"""Generic deterministic comparison artifacts for canonical behaviors."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from .diff import SemanticDiff, diff_behavior
from .drakon import DRAKON_TEXT_FORMAT_VERSION, render_drakon, render_drakon_diff
from .models import (
    BehaviorModel,
    Confidence,
    DecisionStep,
    GitObjectId,
    Identifier,
    Label,
    LoopStep,
    StrictModel,
    Text,
)

COMPARISON_SCHEMA_VERSION = 1
ABSENT_BEHAVIOR_TEXT = "<absent>\n"
BehaviorClassification = Literal[
    "behavior_added",
    "behavior_removed",
    "behavior_modified",
    "possibly_behavioral",
]


class BehaviorTextProjection(StrictModel):
    """Byte-stable textual before, diff, and after projections."""

    format: Literal["drakon_text_v1"] = DRAKON_TEXT_FORMAT_VERSION
    before: str
    changes: str
    after: str

    @model_validator(mode="before")
    @classmethod
    def normalize_input(cls, value: Any) -> Any:
        """Preserve renderer whitespace instead of applying semantic text trimming."""

        return value


class BehaviorComparisonItem(StrictModel):
    """One product-owned comparison of zero, one, or two behavior revisions."""

    id: Identifier
    title: Label
    classification: BehaviorClassification
    confidence: Confidence
    before: BehaviorModel | None = None
    after: BehaviorModel | None = None
    diff: SemanticDiff
    text_projection: BehaviorTextProjection
    summary: Text
    assumptions: tuple[Text, ...] = Field(default_factory=tuple)
    unresolved_questions: tuple[Text, ...] = Field(default_factory=tuple)
    coverage_notes: tuple[Text, ...] = Field(default_factory=tuple)

    @model_validator(mode="before")
    @classmethod
    def normalize_input(cls, value: Any) -> Any:
        """Let nested models normalize themselves while retaining projection bytes."""

        return value

    @model_validator(mode="after")
    def validate_comparison(self) -> BehaviorComparisonItem:
        expected_statuses: dict[str, set[str]] = {
            "behavior_added": {"added"},
            "behavior_removed": {"removed"},
            "behavior_modified": {"modified"},
            "possibly_behavioral": {"modified"},
        }
        expected_presence = {
            "behavior_added": (False, True),
            "behavior_removed": (True, False),
            "behavior_modified": (True, True),
            "possibly_behavioral": (True, True),
        }
        presence = (self.before is not None, self.after is not None)
        if presence != expected_presence[self.classification]:
            raise ValueError(
                f"{self.classification} has invalid before/after presence"
            )
        if self.diff.status not in expected_statuses[self.classification]:
            raise ValueError(
                f"{self.classification} cannot use {self.diff.status} diff"
            )

        for side, model, revision in (
            ("before", self.before, self.diff.base_revision),
            ("after", self.after, self.diff.target_revision),
        ):
            if model is None:
                if revision is not None:
                    raise ValueError(f"absent {side} model cannot have a diff revision")
                continue
            if model.id != self.diff.behavior_id:
                raise ValueError(f"{side} model ID does not match semantic diff")
            if model.revision != revision:
                raise ValueError(f"{side} model revision does not match semantic diff")

        expected_diff = diff_behavior(self.before, self.after)
        if self.diff != expected_diff:
            raise ValueError("semantic diff does not match behavior revisions")
        expected_projection = _project_behavior_comparison(
            self.before,
            self.after,
            expected_diff,
        )
        if self.text_projection != expected_projection:
            raise ValueError("text projection does not match behavior revisions and diff")
        return self


class BehaviorComparisonSummary(StrictModel):
    """Classification counts for a behavior comparison aggregate."""

    modified_behaviors: int = Field(ge=0, strict=True)
    added_behaviors: int = Field(ge=0, strict=True)
    removed_behaviors: int = Field(ge=0, strict=True)
    uncertain_behaviors: int = Field(ge=0, strict=True)


class BehaviorComparison(StrictModel):
    """A generic aggregate comparing behaviors at two immutable Git revisions."""

    schema_version: Literal[COMPARISON_SCHEMA_VERSION] = COMPARISON_SCHEMA_VERSION
    id: Identifier
    origin: Literal["git_revision_comparison"] = "git_revision_comparison"
    repository: Label
    base_sha: GitObjectId
    head_sha: GitObjectId
    status: Literal["complete", "partial", "failed"]
    summary: BehaviorComparisonSummary
    behaviors: tuple[BehaviorComparisonItem, ...]
    non_behavioral_summary: tuple[Text, ...] = Field(default_factory=tuple)
    coverage_notes: tuple[Text, ...] = Field(default_factory=tuple)

    @model_validator(mode="before")
    @classmethod
    def normalize_input(cls, value: Any) -> Any:
        """Preserve nested projection bytes during wire deserialization."""

        return value

    @field_validator("schema_version", mode="before")
    @classmethod
    def validate_schema_version_is_integer(cls, value: Any) -> Any:
        if type(value) is not int:
            raise ValueError("schemaVersion must be an integer")
        return value

    @model_validator(mode="after")
    def validate_aggregate(self) -> BehaviorComparison:
        if self.base_sha == self.head_sha:
            raise ValueError("baseSha and headSha must be distinct")

        item_ids = [item.id for item in self.behaviors]
        if len(item_ids) != len(set(item_ids)):
            raise ValueError("behavior comparison item IDs must be unique")
        if self.status == "failed" and self.behaviors:
            raise ValueError("failed comparison cannot contain successful behavior items")

        expected_counts = {
            "modified_behaviors": sum(
                item.classification == "behavior_modified" for item in self.behaviors
            ),
            "added_behaviors": sum(
                item.classification == "behavior_added" for item in self.behaviors
            ),
            "removed_behaviors": sum(
                item.classification == "behavior_removed" for item in self.behaviors
            ),
            "uncertain_behaviors": sum(
                item.classification == "possibly_behavioral"
                for item in self.behaviors
            ),
        }
        for field, expected in expected_counts.items():
            if getattr(self.summary, field) != expected:
                raise ValueError(f"summary {field} does not match behavior classifications")

        allowed_revisions = {self.base_sha, self.head_sha}
        for item in self.behaviors:
            for model in (item.before, item.after):
                if model is None:
                    continue
                invalid = _source_revisions(model) - allowed_revisions
                if invalid:
                    raise ValueError(
                        "behavior evidence revisions must belong to comparison base/head"
                    )
        return self


def _source_revisions(model: BehaviorModel) -> set[str]:
    revisions: set[str] = set()

    def visit(steps) -> None:
        for step in steps:
            revisions.update(source.revision for source in step.source_refs)
            if isinstance(step, DecisionStep):
                visit(step.yes)
                visit(step.no)
            elif isinstance(step, LoopStep):
                visit(step.body)

    visit(model.body)
    return revisions


def _project_behavior_comparison(
    before: BehaviorModel | None,
    after: BehaviorModel | None,
    diff: SemanticDiff,
) -> BehaviorTextProjection:
    return BehaviorTextProjection(
        before=(
            ABSENT_BEHAVIOR_TEXT
            if before is None
            else render_drakon(before, diff=diff, side="before")
        ),
        changes=render_drakon_diff(before, after, diff=diff),
        after=(
            ABSENT_BEHAVIOR_TEXT
            if after is None
            else render_drakon(after, diff=diff, side="after")
        ),
    )


def create_behavior_comparison_item(
    *,
    id: str,
    title: str,
    classification: BehaviorClassification,
    confidence: Confidence,
    before: BehaviorModel | None,
    after: BehaviorModel | None,
    summary: str,
    assumptions: tuple[str, ...] = (),
    unresolved_questions: tuple[str, ...] = (),
    coverage_notes: tuple[str, ...] = (),
) -> BehaviorComparisonItem:
    """Build an item while deriving all product-owned diff and projection data."""

    semantic_diff = diff_behavior(before, after)
    return BehaviorComparisonItem(
        id=id,
        title=title,
        classification=classification,
        confidence=confidence,
        before=before,
        after=after,
        diff=semantic_diff,
        text_projection=_project_behavior_comparison(before, after, semantic_diff),
        summary=summary,
        assumptions=assumptions,
        unresolved_questions=unresolved_questions,
        coverage_notes=coverage_notes,
    )


def canonical_comparison_json(comparison: BehaviorComparison) -> str:
    """Serialize every comparison artifact field as deterministic camelCase JSON."""

    comparison = BehaviorComparison.model_validate(comparison)
    return json.dumps(
        comparison.model_dump(mode="json", by_alias=True),
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def compute_comparison_content_sha(comparison: BehaviorComparison) -> str:
    """Return the lowercase SHA-256 of canonical comparison JSON."""

    return hashlib.sha256(canonical_comparison_json(comparison).encode("utf-8")).hexdigest()
