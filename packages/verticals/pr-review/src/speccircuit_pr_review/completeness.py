"""Whether a review read everything it needed, decided by product code.

A review that ran out of budget, lost a unit, or could not read part of the change
still returns findings, and those findings are worth showing. What it must not do is
read as clean. ``review_gaps`` lists every recorded reason the review fell short; any
gap makes the Code review step ``partial`` and the run's summary say so.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence

from speccircuit_core.runtime import ReviewResult, RuntimeTools

_MAX_LISTED = 20


def _listed(values: Sequence[str]) -> list[str]:
    return list(values[:_MAX_LISTED])


def _diff_truncated(snapshot_output: Mapping[str, object] | None) -> bool:
    if not isinstance(snapshot_output, Mapping):
        return False
    coverage = snapshot_output.get("snapshot_coverage")
    head = coverage.get("head") if isinstance(coverage, Mapping) else None
    if not isinstance(head, Mapping):
        return False
    scope = head.get("changed_scope")
    return bool(head.get("provider_compare_truncated")) or (
        isinstance(scope, Mapping) and bool(scope.get("truncated"))
    )


def review_gaps(
    *,
    required: Sequence[str],
    result: ReviewResult,
    failed_units: Sequence[str],
    truncated_units: Sequence[str],
    tools: Iterable[RuntimeTools],
    snapshot_output: Mapping[str, object] | None,
) -> list[dict[str, object]]:
    """Every recorded way this review fell short, as ``{"code", ...}`` entries."""

    gaps: list[dict[str, object]] = []
    if _diff_truncated(snapshot_output):
        gaps.append({"code": "diff_truncated"})
    if failed_units:
        gaps.append({"code": "review_unit_failed", "units": _listed(failed_units)})
    reviewed = result.verdict_paths()
    unread = sorted(path for path in required if path not in reviewed)
    if unread:
        gaps.append({"code": "files_not_reviewed", "count": len(unread), "paths": _listed(unread)})
    if truncated_units:
        gaps.append({"code": "refutation_truncated", "units": _listed(truncated_units)})
    unchecked = sum(
        citation.status == "unchecked"
        for finding in result.findings
        for citation in finding.evidence
    )
    if unchecked:
        gaps.append({"code": "citations_unchecked", "count": unchecked})
    used = list(tools)
    searches = sum(item.truncated_searches for item in used)
    if searches:
        gaps.append({"code": "search_truncated", "count": searches})
    fetches = sum(item.refused_fetches for item in used)
    if fetches:
        gaps.append({"code": "fetch_limit_reached", "count": fetches})
    return gaps


def gap_sentence(gaps: Sequence[Mapping[str, object]]) -> str:
    """One plain clause naming the gaps, for the run summary."""

    return "review incomplete (" + ", ".join(str(gap["code"]) for gap in gaps) + ")"


__all__ = ["gap_sentence", "review_gaps"]
