"""Deterministic textual DRAKON verification projection (``drakon_verification_text_v1``).

The tree lines come verbatim from ``speccircuit_core.behavior.render_drakon``; verification
annotations are appended under each step or branch that has exact records, followed by
sorted record sections. Output is byte-stable: no timestamps, no filesystem paths, no raw
command output, and no state is ever collapsed into pass/fail.
"""

from __future__ import annotations

import json
import re

from speccircuit_core.behavior import BehaviorModel, render_drakon

from .overlay import TargetMarker, VerificationOverlay

VERIFICATION_TEXT_FORMAT_VERSION = "drakon_verification_text_v1"
_STEP_LINE = re.compile(r"^(\s*)\[.\] (action|decision|loop|call|outcome) (\S+) ")
_BRANCH_LINE = re.compile(r"^(\s*)(yes|no):$")


def _json(value) -> str:
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True
    )


def _marker_lines(marker: TargetMarker, indent: str) -> list[str]:
    lines = [f"{indent}verification: states={_json(list(marker.states))}"]
    for item in marker.evidence:
        flags = []
        if item.missing:
            flags.append("missing")
        if item.truncated:
            flags.append("truncated")
        suffix = f" flags={_json(flags)}" if flags else ""
        lines.append(
            f"{indent}  check {item.check_id} template={item.template_id} "
            f"kind={item.check_kind} status={item.status}{suffix} "
            f"evidence={item.evidence_id}"
        )
    for item in marker.assessments:
        lines.append(
            f"{indent}  claim {item.claim_id} kind={item.claim_kind} "
            f"status={item.status} assessment={item.assessment_id}"
        )
    return lines


def render_verification_text(model: BehaviorModel, overlay: VerificationOverlay) -> str:
    """Render a behavior with its verification overlay as deterministic text."""

    model = BehaviorModel.model_validate(model)
    overlay = VerificationOverlay.model_validate(overlay)
    if overlay.behavior_id != model.id or overlay.behavior_revision != model.revision:
        raise ValueError("overlay does not match the behavior revision")
    tree = render_drakon(model).splitlines()
    lines = [
        "DRAKON verification",
        f"format={VERIFICATION_TEXT_FORMAT_VERSION}",
        f"behavior_id={model.id}",
        f"revision={model.revision}",
        f"request_id={_json(overlay.request_id)}",
        "authority=evidence_only",
        "tree:",
    ]
    pending_decision: list[str] = []
    for line in tree:
        lines.append(f"  {line}")
        step_match = _STEP_LINE.match(line)
        if step_match is not None:
            indent, kind, step_id = step_match.groups()
            if kind == "decision":
                pending_decision.append(step_id)
            marker = overlay.marker_for_step(step_id)
            if marker is not None:
                lines.extend(_marker_lines(marker, f"  {indent}  "))
            continue
        branch_match = _BRANCH_LINE.match(line)
        if branch_match is not None and pending_decision:
            indent, branch = branch_match.groups()
            decision_id = pending_decision[-1]
            if branch == "no":
                pending_decision.pop()
            marker = overlay.marker_for_branch(decision_id, branch)
            if marker is not None:
                lines.extend(_marker_lines(marker, f"  {indent}  "))
    lines.append("behavior:")
    behavior_marker = overlay.behavior_marker
    if behavior_marker is None:
        lines.append("  <none>")
    else:
        lines.extend(_marker_lines(behavior_marker, "  "))
    lines.append("general:")
    general_marker = overlay.general_marker
    if general_marker is None:
        lines.append("  <none>")
    else:
        lines.extend(_marker_lines(general_marker, "  "))
    lines.append("evidence:")
    evidence = sorted(
        (item for marker in overlay.markers for item in marker.evidence),
        key=lambda item: (item.check_id, item.evidence_id),
    )
    if not evidence:
        lines.append("  <none>")
    for item in evidence:
        lines.append(f"  {_json(item.model_dump(mode='json', by_alias=True))}")
    lines.append("assessments:")
    assessments = sorted(
        (item for marker in overlay.markers for item in marker.assessments),
        key=lambda item: (item.claim_id, item.assessment_id),
    )
    if not assessments:
        lines.append("  <none>")
    for item in assessments:
        lines.append(f"  {_json(item.model_dump(mode='json', by_alias=True))}")
    lines.append("gates:")
    if not overlay.gates:
        lines.append("  <none>")
    for gate in overlay.gates:
        lines.append(f"  {_json(gate.model_dump(mode='json', by_alias=True))}")
    lines.append("human_decision:")
    if overlay.human_decision is None:
        lines.append("  <none>")
    else:
        lines.append(f"  {_json(overlay.human_decision.model_dump(mode='json', by_alias=True))}")
    lines.append(f"summary={_json(overlay.summary.model_dump(mode='json', by_alias=True))}")
    return "\n".join(lines) + "\n"


__all__ = ["VERIFICATION_TEXT_FORMAT_VERSION", "render_verification_text"]
