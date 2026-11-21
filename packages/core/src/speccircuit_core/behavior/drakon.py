"""Deterministic read-only textual DRAKON projection.

This is deliberately a projection and test oracle, not a second editable language. It has
no parser. JSON quoting makes labels and field values unambiguous, while indentation follows
only the structured AST and never layout coordinates.
"""

from __future__ import annotations

import json
from typing import Literal

from .diff import (
    SemanticDiff,
    StepAddedChange,
    StepChangedChange,
    StepMovedChange,
    StepRemovedChange,
    diff_behavior,
)
from .models import (
    ActionStep,
    BehaviorModel,
    BehaviorStep,
    CallStep,
    DecisionStep,
    LoopStep,
    OutcomeStep,
)

DRAKON_TEXT_FORMAT_VERSION = "drakon_text_v1"


def _json(value) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _diff_state(diff: SemanticDiff | None, side: Literal["before", "after"]):
    added: set[str] = set()
    removed: set[str] = set()
    changed: dict[str, set[str]] = {}
    moved: set[str] = set()
    if diff is None:
        return added, removed, changed, moved
    for change in diff.changes:
        if isinstance(change, StepAddedChange):
            added.add(change.step_id)
        elif isinstance(change, StepRemovedChange):
            removed.add(change.step_id)
        elif isinstance(change, StepChangedChange):
            changed[change.step_id] = {field.field for field in change.fields}
        elif isinstance(change, StepMovedChange):
            moved.add(change.step_id)
    if diff.status == "added" and side == "after":
        added.add("*")
    if diff.status == "removed" and side == "before":
        removed.add("*")
    return added, removed, changed, moved


def _marker(
    step_id: str,
    *,
    overlay: bool,
    added: set[str],
    removed: set[str],
    changed: dict[str, set[str]],
    moved: set[str],
) -> str:
    if step_id in added or "*" in added:
        return "+"
    if step_id in removed or "*" in removed:
        return "-"
    if step_id in changed or step_id in moved:
        return "~"
    return "=" if overlay else " "


def _annotations(step_id: str, changed: dict[str, set[str]], moved: set[str]) -> str:
    annotations = []
    if step_id in changed:
        annotations.append(f"changed={_json(sorted(changed[step_id]))}")
    if step_id in moved:
        annotations.append("moved=true")
    return f" {{{', '.join(annotations)}}}" if annotations else ""


def _render_common(step: BehaviorStep, indent: str, lines: list[str]) -> None:
    if step.acceptance_criteria:
        lines.append(f"{indent}acceptance_criteria={_json(step.acceptance_criteria)}")


def _render_steps(
    steps: tuple[BehaviorStep, ...],
    *,
    depth: int,
    lines: list[str],
    overlay: bool,
    added: set[str],
    removed: set[str],
    changed: dict[str, set[str]],
    moved: set[str],
) -> None:
    indent = "  " * depth
    if not steps:
        lines.append(f"{indent}<empty>")
        return
    for step in steps:
        marker = _marker(
            step.id,
            overlay=overlay,
            added=added,
            removed=removed,
            changed=changed,
            moved=moved,
        )
        annotation = _annotations(step.id, changed, moved)
        if isinstance(step, ActionStep):
            lines.append(
                f"{indent}[{marker}] action {step.id} title={_json(step.title)}{annotation}"
            )
            if step.intent is not None:
                lines.append(f"{indent}  intent={_json(step.intent)}")
            if step.invariants:
                lines.append(f"{indent}  invariants={_json(step.invariants)}")
        elif isinstance(step, DecisionStep):
            lines.append(
                f"{indent}[{marker}] decision {step.id} question={_json(step.question)}"
                f"{annotation}"
            )
        elif isinstance(step, LoopStep):
            lines.append(
                f"{indent}[{marker}] loop {step.id} title={_json(step.title)}{annotation}"
            )
            if step.condition is not None:
                lines.append(f"{indent}  condition={_json(step.condition)}")
            if step.max_iterations is not None:
                lines.append(f"{indent}  max_iterations={_json(step.max_iterations)}")
        elif isinstance(step, CallStep):
            lines.append(
                f"{indent}[{marker}] call {step.id} title={_json(step.title)}{annotation}"
            )
            if step.behavior_ref is not None:
                lines.append(f"{indent}  behavior_ref={_json(step.behavior_ref)}")
        elif isinstance(step, OutcomeStep):
            lines.append(
                f"{indent}[{marker}] outcome {step.id} title={_json(step.title)}{annotation}"
            )
            if step.outcome_kind is not None:
                lines.append(f"{indent}  outcome_kind={_json(step.outcome_kind)}")
        _render_common(step, f"{indent}  ", lines)
        if isinstance(step, DecisionStep):
            lines.append(f"{indent}  yes:")
            _render_steps(
                step.yes,
                depth=depth + 2,
                lines=lines,
                overlay=overlay,
                added=added,
                removed=removed,
                changed=changed,
                moved=moved,
            )
            lines.append(f"{indent}  no:")
            _render_steps(
                step.no,
                depth=depth + 2,
                lines=lines,
                overlay=overlay,
                added=added,
                removed=removed,
                changed=changed,
                moved=moved,
            )
        elif isinstance(step, LoopStep):
            lines.append(f"{indent}  body:")
            _render_steps(
                step.body,
                depth=depth + 2,
                lines=lines,
                overlay=overlay,
                added=added,
                removed=removed,
                changed=changed,
                moved=moved,
            )


def render_drakon(
    model: BehaviorModel,
    *,
    diff: SemanticDiff | None = None,
    side: Literal["before", "after"] = "after",
) -> str:
    """Render one behavior revision, optionally with deterministic diff markers."""

    if side not in {"before", "after"}:
        raise ValueError("side must be 'before' or 'after'")
    model = BehaviorModel.model_validate(model)
    if diff is not None:
        diff = SemanticDiff.model_validate(diff)
        expected = diff.base_revision if side == "before" else diff.target_revision
        if expected != model.revision:
            raise ValueError(f"{side} model revision does not match semantic diff")
    added, removed, changed, moved = _diff_state(diff, side)
    overlay = diff is not None
    behavior_marker = "=" if overlay else " "
    if diff is not None and diff.status == "added" and side == "after":
        behavior_marker = "+"
    elif diff is not None and diff.status == "removed" and side == "before":
        behavior_marker = "-"
    elif diff is not None and diff.status == "modified":
        behavior_marker = "~"
    lines = [
        f"[{behavior_marker}] DRAKON behavior {model.id}",
        f"format={DRAKON_TEXT_FORMAT_VERSION}",
        f"revision={model.revision}",
        f"title={_json(model.title)}",
        f"description={_json(model.description)}",
        f"abstraction_level={_json(model.abstraction_level)}",
        f"assumptions={_json(model.assumptions)}",
        f"unresolved_questions={_json(model.unresolved_questions)}",
        "body:",
    ]
    _render_steps(
        model.body,
        depth=1,
        lines=lines,
        overlay=overlay,
        added=added,
        removed=removed,
        changed=changed,
        moved=moved,
    )
    return "\n".join(lines) + "\n"


def render_drakon_diff(
    before: BehaviorModel | None,
    after: BehaviorModel | None,
    *,
    diff: SemanticDiff | None = None,
) -> str:
    """Render deterministic before/after trees and the complete typed semantic change list."""

    if before is None and after is None:
        raise ValueError("at least one behavior revision is required")
    expected = diff_behavior(before, after)
    semantic_diff = diff or expected
    if semantic_diff != expected:
        raise ValueError("semantic diff does not match the supplied behavior revisions")
    lines = [
        "DRAKON semantic diff",
        f"format={DRAKON_TEXT_FORMAT_VERSION}",
        f"behavior_id={semantic_diff.behavior_id}",
        f"status={semantic_diff.status}",
        "before:",
    ]
    if before is None:
        lines.append("  <absent>")
    else:
        before_lines = render_drakon(before, diff=semantic_diff, side="before").splitlines()
        lines.extend(f"  {line}" for line in before_lines)
    lines.append("after:")
    if after is None:
        lines.append("  <absent>")
    else:
        after_lines = render_drakon(after, diff=semantic_diff, side="after").splitlines()
        lines.extend(f"  {line}" for line in after_lines)
    lines.append("changes:")
    if not semantic_diff.changes:
        lines.append("  <none>")
    else:
        for change in semantic_diff.changes:
            lines.append(
                f"  {_json(change.model_dump(mode='json', by_alias=True))}"
            )
    return "\n".join(lines) + "\n"
