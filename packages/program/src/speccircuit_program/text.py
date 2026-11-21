"""Deterministic, byte-stable text projections of persistent program state.

Every projection is the CLI output for its operation and is golden-tested. They render
identifiers, digests, statuses, codes, and counts; behavior titles appear JSON-quoted so
hostile text cannot break the line format. Timestamps never appear.
"""

from __future__ import annotations

import json
from collections.abc import Sequence

from speccircuit_core.behavior import (
    BehaviorBodyRef,
    BehaviorModel,
    DecisionNoRef,
    DecisionYesRef,
    InsertStepCommand,
    LoopBodyRef,
    MoveStepCommand,
    RemoveStepCommand,
    ReplaceBehaviorCommand,
    ReplaceDecisionBranchCommand,
    UpdateBehaviorCommand,
    UpdateStepCommand,
    render_drakon_diff,
)
from speccircuit_core.program import (
    AmbiguityResolution,
    BehaviorCommandTransaction,
    BehaviorPointer,
    BehaviorRevisionRecord,
    PointerMove,
    ProjectBehaviorRef,
    ReconciliationCandidate,
    ReconciliationRun,
    SemanticComparison,
    TransactionOutcome,
)

from .ports import StoredTransaction

HISTORY_TEXT_FORMAT = "behavior_history_text_v1"
RECONCILIATION_TEXT_FORMAT = "reconciliation_text_v1"
COMPARISON_TEXT_FORMAT = "semantic_comparison_text_v1"
TRANSACTION_TEXT_FORMAT = "behavior_transaction_text_v1"


def _q(value: str) -> str:
    return json.dumps(value, ensure_ascii=True)


def _actor(actor) -> str:
    return "-" if actor is None else f"{actor.operator_id}/{actor.surface}"


def _or_dash(value: object) -> str:
    return "-" if value is None or value == "" else str(value)


def _sequence(ref) -> str:
    if isinstance(ref, BehaviorBodyRef):
        return "body"
    if isinstance(ref, DecisionYesRef):
        return f"decision_yes({ref.decision_id})"
    if isinstance(ref, DecisionNoRef):
        return f"decision_no({ref.decision_id})"
    if isinstance(ref, LoopBodyRef):
        return f"loop_body({ref.loop_id})"
    return "unknown"


def render_history(
    behavior: ProjectBehaviorRef,
    pointers: Sequence[BehaviorPointer | None],
    revisions: Sequence[BehaviorRevisionRecord],
    moves: Sequence[PointerMove],
    transactions: Sequence[StoredTransaction],
) -> str:
    lines = [
        HISTORY_TEXT_FORMAT,
        f"project={behavior.project_id} behavior={behavior.project_behavior_id} "
        f"attachment={behavior.attachment_id} retired={str(behavior.retired).lower()}",
        f"title={_q(behavior.title)}",
    ]
    by_kind = {p.kind: p for p in pointers if p is not None}
    for kind in ("current", "desired"):
        pointer = by_kind.get(kind)
        if pointer is None:
            lines.append(f"pointer {kind} <unset>")
        else:
            lines.append(f"pointer {kind} revision={pointer.revision} version={pointer.version}")
    lines.append("revisions:")
    for index, record in enumerate(revisions, start=1):
        available = sum(ref.availability == "available" for ref in record.evidence_refs)
        withdrawn = len(record.evidence_refs) - available
        lines.append(
            f"  [{index}] {record.behavior_revision} origin={record.origin} "
            f"parents={','.join(record.parent_revisions) or '-'} actor={_actor(record.actor)} "
            f"promotion={_or_dash(record.promotion_id)} "
            f"transaction={_or_dash(record.transaction_id)} "
            f"exceptional={str(record.exceptional).lower()} "
            f"evidence={len(record.evidence_refs)}(available={available},withdrawn={withdrawn})"
        )
    lines.append("pointer_moves:")
    for move in moves:
        cause = move.promotion_id or move.transaction_id or move.resolution_id or "-"
        lines.append(
            f"  {move.kind} v{move.new_version} -> {move.revision} reason={move.reason} "
            f"actor={_actor(move.actor)} cause={cause}"
        )
    lines.append("transactions:")
    for stored in transactions:
        tx, outcome = stored.transaction, stored.outcome
        lines.append(
            f"  {tx.transaction_id} status={outcome.status} pointer={tx.target_pointer} "
            f"base={tx.base_revision} result={_or_dash(outcome.resulting_revision)} "
            f"origin={tx.origin} actor={_actor(tx.actor)} commands={len(tx.commands)} "
            f"code={_or_dash(outcome.rejection_code)}"
        )
    return "\n".join(lines) + "\n"


def _candidate_lines(
    candidate: ReconciliationCandidate, resolution: AmbiguityResolution | None
) -> list[str]:
    status = candidate.status
    if resolution is not None:
        status = "dismissed" if resolution.decision == "dismiss" else "resolved"
    lines = [
        f"  {candidate.candidate_id} kind={candidate.kind} status={status} "
        f"confidence={candidate.confidence} advisory={str(candidate.advisory).lower()}",
        "    persistent="
        + (
            ",".join(f"{p.project_behavior_id}@{p.revision[:12]}" for p in candidate.persistent)
            or "-"
        ),
        "    analyzed="
        + (
            ",".join(
                f"{a.comparison_item_id}:{a.behavior_id}@{a.revision[:12]}"
                for a in candidate.analyzed
            )
            or "-"
        ),
        f"    rationale={','.join(candidate.rationale_codes)}",
        f"    step_matches={len(candidate.step_matches)}",
    ]
    if resolution is not None:
        lines.append(
            f"    resolution={resolution.decision} actor={_actor(resolution.actor)} "
            f"promotion={_or_dash(resolution.promotion_id)}"
        )
    return lines


def render_reconciliation(
    run: ReconciliationRun, resolutions: Sequence[AmbiguityResolution] = ()
) -> str:
    by_candidate = {res.candidate_id: res for res in resolutions}
    lines = [
        RECONCILIATION_TEXT_FORMAT,
        f"reconciliation={run.reconciliation_id} project={run.project_id} "
        f"attachment={run.attachment_id} run={_or_dash(run.run_id)}",
        f"comparison={run.comparison_content_sha} coverage={_or_dash(run.coverage_digest)}",
        f"candidate_set_digest={run.candidate_set_digest}",
    ]
    effective_open = sum(
        c.status == "ambiguous" and c.candidate_id not in by_candidate for c in run.candidates
    )
    lines.append(
        f"counts reconciled={sum(c.status == 'reconciled' for c in run.candidates)} "
        f"open_ambiguity={effective_open} resolved={len(by_candidate)}"
    )
    lines.append("candidates:")
    for candidate in run.candidates:
        lines.extend(_candidate_lines(candidate, by_candidate.get(candidate.candidate_id)))
    return "\n".join(lines) + "\n"


def render_comparison(
    comparison: SemanticComparison, left: BehaviorModel | None, right: BehaviorModel | None
) -> str:
    lines = [
        COMPARISON_TEXT_FORMAT,
        f"comparison={comparison.comparison_id} kind={comparison.kind} "
        f"project={comparison.project_id} behavior={comparison.project_behavior_id}",
        f"left={comparison.left_revision or '<absent>'}",
        f"right={comparison.right_revision or '<absent>'}",
        f"algorithm={comparison.diff_algorithm_version} status={comparison.diff.status} "
        f"changes={len(comparison.diff.changes)}",
        f"coverage={_or_dash(comparison.coverage_digest)} "
        f"ambiguity={len(comparison.ambiguity_candidate_ids)} "
        f"evidence={len(comparison.evidence_refs)}",
        "---",
    ]
    return "\n".join(lines) + "\n" + render_drakon_diff(left, right, diff=comparison.diff)


def _command_line(position: int, command) -> str:
    head = f"  {position} {command.type} {command.command_id}"
    if isinstance(command, InsertStepCommand):
        return (
            f"{head} sequence={_sequence(command.sequence)} index={command.index} "
            f"step={command.step.type}"
        )
    if isinstance(command, RemoveStepCommand):
        return f"{head} step={command.step_id}"
    if isinstance(command, MoveStepCommand):
        return (
            f"{head} step={command.step_id} to={_sequence(command.target_sequence)} "
            f"index={command.target_index}"
        )
    if isinstance(command, UpdateStepCommand):
        fields = sorted(command.patch.model_fields_set - {"step_type"})
        return f"{head} step={command.step_id} fields={','.join(fields)}"
    if isinstance(command, ReplaceDecisionBranchCommand):
        return (
            f"{head} decision={command.decision_id} branch={command.branch} "
            f"steps={len(command.steps)}"
        )
    if isinstance(command, UpdateBehaviorCommand):
        return f"{head} fields={','.join(sorted(command.patch.model_fields_set))}"
    if isinstance(command, ReplaceBehaviorCommand):
        return f"{head} steps={len(command.replacement.body)}"
    return head


def render_transaction(transaction: BehaviorCommandTransaction, outcome: TransactionOutcome) -> str:
    lines = [
        TRANSACTION_TEXT_FORMAT,
        f"transaction={transaction.transaction_id} project={transaction.project_id} "
        f"behavior={transaction.project_behavior_id} pointer={transaction.target_pointer}",
        f"origin={transaction.origin} actor={_actor(transaction.actor)} "
        f"exceptional={str(transaction.exceptional).lower()}",
        f"base={transaction.base_revision}",
        "commands:",
    ]
    for position, command in enumerate(transaction.commands, start=1):
        lines.append(_command_line(position, command))
    lines.append(
        f"outcome={outcome.status} result={_or_dash(outcome.resulting_revision)} "
        f"pointer_version={_or_dash(outcome.pointer_version)} "
        f"code={_or_dash(outcome.rejection_code)} detail={_or_dash(outcome.rejection_detail)}"
    )
    lines.append("changes:")
    if outcome.diff is not None:
        for change in outcome.diff.changes:
            step = getattr(change, "step_id", None)
            lines.append(f"  {change.type} {step or '-'} {_q(change.summary)}")
    return "\n".join(lines) + "\n"


__all__ = [
    "COMPARISON_TEXT_FORMAT",
    "HISTORY_TEXT_FORMAT",
    "RECONCILIATION_TEXT_FORMAT",
    "TRANSACTION_TEXT_FORMAT",
    "render_comparison",
    "render_history",
    "render_reconciliation",
    "render_transaction",
]
