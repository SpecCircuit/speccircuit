"""The PR-review vertical's view of the persistent semantic program.

Review flows use the program for three things only: identity seeds for behavior analysis,
recording reconciliation of the finished comparison, and optional publication. They never
promote, resolve ambiguity, or move a pointer: promotion stays a separate human action.
Failures in reconciliation or publication are recorded as stage output and never fail the
analysis; an unconfigured program or an unattached repository is an explicit skip.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, Protocol, runtime_checkable

from pydantic import JsonValue

from speccircuit_core.behavior import BehaviorComparison
from speccircuit_core.events import EventStore, EventType
from speccircuit_core.flow import FlowContext, StepOutcome

from .behavior_analysis import BehaviorSeed

RECONCILIATION_STEP_NAME = "Reconciliation"
PUBLICATION_STEP_NAME = "Publication"
PROGRAM_SKIPPED_REASON = "program_not_configured"


@dataclass(frozen=True, slots=True)
class StageReport:
    """Event-safe outcome of a program stage: codes, IDs, digests, and counts only."""

    status: Literal["recorded", "skipped", "failed"]
    reason: str | None = None
    details: Mapping[str, JsonValue] = field(default_factory=dict)


@runtime_checkable
class ProgramIntegration(Protocol):
    def seeds(self, run_id: str) -> tuple[BehaviorSeed, ...]: ...

    def reconcile(
        self, run_id: str, comparison: BehaviorComparison, content_sha: str
    ) -> StageReport: ...

    def publish(self, run_id: str, content_sha: str) -> StageReport: ...

    def report_access_failure(self, run_id: str, pr_url: str, category: str) -> None:
        """A repository read was refused (401/403/404): hide that repository's history."""


def safe_seeds(program: ProgramIntegration | None, run_id: str) -> tuple[BehaviorSeed, ...]:
    """Seeds for this run, or none: a seeding lookup failure must not block analysis."""

    if program is None:
        return ()
    try:
        return tuple(program.seeds(run_id))
    except Exception:  # seeding is an optimization with a safe fallback
        return ()


def report_access_loss(
    program: ProgramIntegration | None, run_id: str, pr_url: str, category: str
) -> None:
    """Access-loss hook; never masks the original provider error."""

    if program is None:
        return
    try:
        program.report_access_failure(run_id, pr_url, category)
    except Exception:  # the provider error that triggered this is re-raised by the caller
        return


def recorded_seeding(
    event_store: EventStore, run_id: str, comparison_id: str, content_sha: str
) -> dict[str, JsonValue] | None:
    """The seeding map recorded with this comparison, so a replayed step keeps it."""

    for event in event_store.read(run_id):
        if (
            str(event.type) == EventType.BEHAVIOR_COMPARISON_RECORDED
            and event.payload.get("comparison_id") == comparison_id
            and event.payload.get("content_sha") == content_sha
        ):
            seeding = event.payload.get("seeding")
            return dict(seeding) if isinstance(seeding, dict) else None
    return None


def _stage_outcome(report: StageReport) -> StepOutcome | dict[str, JsonValue]:
    if report.status == "skipped":
        return StepOutcome.skipped(report.reason or PROGRAM_SKIPPED_REASON)
    output: dict[str, JsonValue] = {"status": report.status}
    if report.reason is not None:
        output["reason"] = report.reason
    output.update(dict(report.details))
    return output


def reconciliation_stage(
    program: ProgramIntegration | None,
    context: FlowContext,
    comparison: BehaviorComparison | None,
    content_sha: str | None,
) -> StepOutcome | dict[str, JsonValue]:
    if program is None:
        return StepOutcome.skipped(PROGRAM_SKIPPED_REASON)
    if comparison is None or content_sha is None:
        return {"status": "failed", "reason": "comparison_unavailable"}
    try:
        return _stage_outcome(program.reconcile(context.run_id, comparison, content_sha))
    except Exception:  # recorded as a stage artifact; never fails the run
        return {"status": "failed", "reason": "reconciliation_failed"}


def publication_stage(
    program: ProgramIntegration | None,
    context: FlowContext,
    content_sha: str | None,
    *,
    local: bool = False,
) -> StepOutcome | dict[str, JsonValue]:
    if program is None:
        return StepOutcome.skipped(PROGRAM_SKIPPED_REASON)
    if local:
        return StepOutcome.skipped("local_review_has_no_pull_request")
    if content_sha is None:
        return {"status": "failed", "reason": "comparison_unavailable"}
    try:
        return _stage_outcome(program.publish(context.run_id, content_sha))
    except Exception:  # recorded as a stage artifact; never fails the run
        return {"status": "failed", "reason": "publication_failed"}


__all__ = [
    "PROGRAM_SKIPPED_REASON",
    "PUBLICATION_STEP_NAME",
    "RECONCILIATION_STEP_NAME",
    "ProgramIntegration",
    "StageReport",
    "publication_stage",
    "reconciliation_stage",
    "recorded_seeding",
    "report_access_loss",
    "safe_seeds",
]
