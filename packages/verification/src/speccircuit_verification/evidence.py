"""Deterministic check status derivation and evidence normalization.

Process success and report semantics are kept separate. A report-based check passes only
when the process exited zero, its required report was present and parsed, at least one
test ran, and no failures or errors were recorded. Missing, oversized, truncated,
unreadable, unparseable, or empty reports are explicit non-pass evidence. Resource limits,
signals, cancellation, and infrastructure failures are never folded into pass or fail.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime

from speccircuit_core.execution import CommandResult, ExecutionAttempt, ExecutionResult

from .canonical import deterministic_id
from .models import (
    CheckPlan,
    CheckStatus,
    NormalizedEvidence,
    PlannedCheck,
    ProcessSummary,
    RationaleCode,
    ReportSummary,
    VerificationRequest,
    compute_evidence_digest,
)
from .planning import command_index_for


def derive_check_status(
    check: PlannedCheck,
    command: CommandResult | None,
    reports: tuple[ReportSummary, ...],
    *,
    execution_status: str,
    cancellation_requested: bool,
) -> tuple[CheckStatus, tuple[RationaleCode, ...]]:
    """Return the exact check status and its rationale codes."""

    codes: list[RationaleCode] = []
    if check.disposition == "denied":
        return "policy_denied", tuple(
            code for code in check.rationale_codes if code.startswith("policy_denied")
        )
    if check.disposition == "unsupported":
        return "unsupported", ("check_unsupported",)
    if command is None or command.status == "not_started":
        if execution_status == "cancelled" or cancellation_requested:
            return "cancelled", ("cancelled", "check_not_started")
        if execution_status == "infrastructure_error":
            return "infrastructure_error", ("infrastructure_error", "check_not_started")
        return "incomplete", ("check_not_started",)
    if command.stdout_truncated or command.stderr_truncated:
        codes.append("output_truncated")
    if command.status == "timed_out":
        return "incomplete", tuple(
            dict.fromkeys(("wall_time_exceeded", "check_incomplete", *codes))
        )
    if command.status == "limit_exceeded":
        return "incomplete", tuple(
            dict.fromkeys(("resource_limit_exceeded", "check_incomplete", *codes))
        )
    if command.status == "signaled":
        if cancellation_requested:
            return "cancelled", tuple(dict.fromkeys(("cancelled", "process_signaled", *codes)))
        return "incomplete", tuple(dict.fromkeys(("process_signaled", "check_incomplete", *codes)))

    exit_code = command.exit_code if command.exit_code is not None else 1
    if check.evidence_kind == "exit_code":
        if exit_code == 0:
            return "passed", tuple(dict.fromkeys(("check_passed", *codes)))
        return "failed", tuple(dict.fromkeys(("check_failed", *codes)))

    required = (
        [report for report in check.command.expected_reports if report.required]
        if check.command
        else []
    )
    primary = next((r for r in reports if r.kind == check.evidence_kind), None)
    if primary is None:
        return "incomplete", tuple(dict.fromkeys(("report_missing", "check_incomplete", *codes)))
    if primary.state == "missing":
        return "incomplete", tuple(dict.fromkeys(("report_missing", "check_incomplete", *codes)))
    if primary.state == "oversized":
        return "incomplete", tuple(dict.fromkeys(("report_oversized", "check_incomplete", *codes)))
    if primary.state == "unreadable":
        return "incomplete", tuple(dict.fromkeys(("report_unreadable", "check_incomplete", *codes)))
    if primary.state == "truncated":
        codes.append("report_truncated")
    if primary.parse_status != "parsed":
        return "incomplete", tuple(
            dict.fromkeys(("report_parse_failed", "check_incomplete", *codes))
        )
    if primary.state == "truncated":
        return "incomplete", tuple(dict.fromkeys(("check_incomplete", *codes)))
    for report in required:
        if report.kind != check.evidence_kind and not any(
            r.path == report.path and r.state in {"present"} for r in reports
        ):
            return "incomplete", tuple(
                dict.fromkeys(("report_missing", "check_incomplete", *codes))
            )
    if primary.tests == 0:
        return "incomplete", tuple(dict.fromkeys(("report_empty", "check_incomplete", *codes)))
    if primary.failures + primary.errors > 0:
        return "failed", tuple(dict.fromkeys(("check_failed", *codes)))
    if exit_code != 0:
        return "incomplete", tuple(
            dict.fromkeys(("process_failed_without_report_failures", "check_incomplete", *codes))
        )
    return "passed", tuple(dict.fromkeys(("check_passed", *codes)))


def _process_summary(command: CommandResult) -> ProcessSummary:
    return ProcessSummary(
        status=command.status,
        exit_code=command.exit_code,
        signal=command.signal,
        duration_ms=command.duration_ms,
        limit_exceeded=command.limit_exceeded,
    )


def evidence_id_for(attempt_id: str, check_id: str) -> str:
    return deterministic_id("evd", attempt_id, check_id)


def normalize_evidence(
    request: VerificationRequest,
    plan: CheckPlan,
    attempt: ExecutionAttempt,
    execution: ExecutionResult | None,
    reports: Mapping[str, tuple[ReportSummary, ...]],
    *,
    recorded_at: datetime,
) -> tuple[NormalizedEvidence, ...]:
    """Produce one ``NormalizedEvidence`` per planned check for one attempt.

    ``reports`` maps check IDs to already-normalized report summaries produced by the
    evidence adapters from the retained report artifacts. ``execution`` is ``None`` when
    the executor never returned, which is recorded as an infrastructure error.
    """

    if plan.request_id != request.request_id or plan.request_digest != request.digest():
        raise ValueError("plan does not belong to the request")
    if attempt.request_id != request.request_id:
        raise ValueError("attempt does not belong to the request")
    by_index = command_index_for(plan)
    command_by_check: dict[str, CommandResult] = {}
    execution_status = "infrastructure_error"
    cancellation_requested = False
    if execution is not None:
        if execution.attempt_id != attempt.attempt_id:
            raise ValueError("execution result does not belong to the attempt")
        execution_status = execution.status
        cancellation_requested = execution.cancellation_requested
        for result in execution.commands:
            check_id = by_index.get(result.command_index)
            if check_id is not None:
                command_by_check[check_id] = result
    evidence: list[NormalizedEvidence] = []
    for check in plan.checks:
        command = command_by_check.get(check.check_id)
        check_reports = tuple(reports.get(check.check_id, ()))
        status, codes = derive_check_status(
            check,
            command,
            check_reports,
            execution_status=execution_status,
            cancellation_requested=cancellation_requested,
        )
        missing = status in {"incomplete", "infrastructure_error", "cancelled"} and (
            command is None or "report_missing" in codes
        )
        truncated = any(code in codes for code in ("output_truncated", "report_truncated"))
        values = {
            "evidence_id": evidence_id_for(attempt.attempt_id, check.check_id),
            "request_id": request.request_id,
            "request_digest": request.digest(),
            "check_id": check.check_id,
            "template_id": check.template_id,
            "template_version": check.template_version,
            "check_kind": check.kind,
            "evidence_kind": check.evidence_kind,
            "attempt_id": attempt.attempt_id,
            "attempt_number": attempt.attempt_number,
            "source": request.source,
            "environment": attempt.environment,
            "profile_digest": plan.profile_digest,
            "policy_digest": plan.policy_digest,
            "status": status,
            "rationale_codes": codes,
            "process": None
            if command is None or command.status == "not_started"
            else _process_summary(command),
            "reports": check_reports,
            "stdout": None if command is None else command.stdout,
            "stderr": None if command is None else command.stderr,
            "stdout_truncated": False if command is None else command.stdout_truncated,
            "stderr_truncated": False if command is None else command.stderr_truncated,
            "missing": missing,
            "truncated": truncated,
            "claim_ids": check.claim_ids,
            "requirement_ids": check.requirement_ids,
            "target": check.target,
            "digest": "0" * 64,
            "recorded_at": recorded_at,
        }
        if status in {"policy_denied", "unsupported"}:
            values["process"] = None
        draft = NormalizedEvidence.model_construct(**values)
        values["digest"] = compute_evidence_digest(draft)
        evidence.append(NormalizedEvidence(**values))
    return tuple(evidence)


__all__ = ["derive_check_status", "evidence_id_for", "normalize_evidence"]
