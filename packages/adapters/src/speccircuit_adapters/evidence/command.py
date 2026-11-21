"""Normalize the reports one approved command produced into ``ReportSummary`` records.

Every expected report on the planned check yields exactly one summary. Absent, missing,
oversized, unreadable, duplicated, tampered, and unparseable reports become explicit
non-pass summaries; nothing here raises on hostile content or interprets a result as
semantic conformance. Raw bytes stay in the protected artifact store; only bounded
counts and sanitized names leave it.
"""

from __future__ import annotations

from speccircuit_core.execution import (
    ArtifactIntegrityError,
    ArtifactRef,
    ArtifactStore,
    CommandResult,
    ReportArtifact,
)
from speccircuit_verification import PlannedCheck, ReportSummary

from ._bounds import ReportBounds
from .generic_json import parse_generic_json
from .junit import parse_junit


def _unparsed(kind: str, path: str, state: str, *, code: str | None = None) -> ReportSummary:
    return ReportSummary(
        kind=kind,
        path=path,
        state=state,
        parse_status="not_parsed" if code is None else "parse_failed",
        parse_error_code=code,
    )


def _read(artifact: ArtifactRef, artifacts: ArtifactStore) -> bytes:
    content = artifacts.read(artifact)
    if len(content) != artifact.size_bytes:
        raise ArtifactIntegrityError("artifact size mismatch")
    return content


def normalize_report(
    kind: str,
    path: str,
    report: ReportArtifact | None,
    artifacts: ArtifactStore,
    *,
    bounds: ReportBounds,
) -> ReportSummary:
    """Normalize one expected report given the artifact the command produced, if any."""

    if report is None:
        return _unparsed(kind, path, "missing")
    if report.kind != kind:
        return _unparsed(kind, path, "unreadable", code="report_kind_mismatch")
    if report.state in {"missing", "oversized", "unreadable"} or report.artifact is None:
        return _unparsed(kind, path, report.state)
    artifact = report.artifact
    if artifact.size_bytes > bounds.max_report_bytes:
        return _unparsed(kind, path, "oversized")
    try:
        content = _read(artifact, artifacts)
    except ArtifactIntegrityError:
        return _unparsed(kind, path, "unreadable", code="artifact_integrity")
    except (OSError, ValueError):
        return _unparsed(kind, path, "unreadable", code="artifact_unreadable")
    if len(content) > bounds.max_report_bytes:
        return _unparsed(kind, path, "oversized")
    state = report.state
    if kind == "junit_xml":
        return parse_junit(content, path=path, artifact=artifact, state=state, bounds=bounds)
    if kind == "json":
        return parse_generic_json(content, path=path, artifact=artifact, state=state, bounds=bounds)
    return _unparsed(kind, path, "unreadable", code="report_kind_unsupported")


def normalize_command_reports(
    check: PlannedCheck,
    command: CommandResult,
    artifacts: ArtifactStore,
    *,
    bounds: ReportBounds | None = None,
) -> tuple[ReportSummary, ...]:
    """Return one summary per expected report of ``check``, in template order."""

    selected = bounds or ReportBounds()
    if check.command is None:
        return ()
    if (command.template_id, command.template_version) != (
        check.template_id,
        check.template_version,
    ):
        raise ValueError("command result does not belong to the planned check")
    produced: dict[str, list[ReportArtifact]] = {}
    for report in command.reports:
        produced.setdefault(report.path, []).append(report)
    summaries: list[ReportSummary] = []
    for expected in check.command.expected_reports:
        candidates = produced.get(expected.path, [])
        if len(candidates) > 1:
            summaries.append(
                _unparsed(expected.kind, expected.path, "unreadable", code="duplicate_report")
            )
            continue
        report = candidates[0] if candidates else None
        summaries.append(
            normalize_report(expected.kind, expected.path, report, artifacts, bounds=selected)
        )
    return tuple(summaries)


__all__ = ["normalize_command_reports", "normalize_report"]
