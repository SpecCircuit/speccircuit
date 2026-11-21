"""Decide in product code which findings a review reports.

The reviewer is asked to anchor every finding on a changed line and to cite only code
it read. Asking is not checking: ``validate_review`` does the checking after
``check_citations`` has looked each quote up in the reviewed revision.

- A citation whose quote is in the file but on a line no tool returned to the reviewer
  becomes ``undelivered``: it matches by luck or by recall, not by reading.
- A finding whose anchor is not a line the diff shows is withheld as ``unanchored``.
- A finding that cites evidence, all of it ``not_found`` or ``undelivered``, is
  withheld as ``unsupported``.

Withheld findings stay in the result under ``withheld`` with their reason, so nothing
the reviewer said is lost; they are only kept out of the reported list.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence

from speccircuit_core.graph import normalize_source_path, parse_unified_diff
from speccircuit_core.runtime import Citation, ReviewFinding, ReviewResult, WithheldFinding

_ANCHOR = re.compile(r"^(?P<path>.+?):(?P<line>\d+)(?:\s*[-–]\s*\d+)?$")
_FAILED = frozenset({"not_found", "undelivered"})

Delivered = Mapping[str, Sequence[tuple[int, int]]]


def _diff_lines(diff_text: str) -> dict[str, list[tuple[int, int]] | None]:
    """Per changed path, the head-side line ranges its hunks show (None: deleted)."""

    shown: dict[str, list[tuple[int, int]] | None] = {}
    for path, file_diff in parse_unified_diff(diff_text).items():
        ranges = [
            (hunk.new_start, hunk.new_start + hunk.new_count - 1)
            for hunk in file_diff.hunks
            if hunk.new_count > 0
        ]
        # A file the change deletes has no head lines; any line of it is the change.
        shown[path] = ranges or None
    return shown


def finding_anchor(finding: ReviewFinding) -> tuple[str, int] | None:
    """The changed ``path:line`` a finding is about, from its anchor or its location."""

    if finding.anchor:
        match = _ANCHOR.match(finding.anchor.strip())
        if match is not None:
            return normalize_source_path(match.group("path")), int(match.group("line"))
    if finding.file and finding.lines:
        return normalize_source_path(finding.file), finding.lines[0]
    return None


def _anchored(finding: ReviewFinding, shown: Mapping[str, list[tuple[int, int]] | None]) -> bool:
    anchor = finding_anchor(finding)
    if anchor is None or anchor[0] not in shown:
        return False
    ranges = shown[anchor[0]]
    return ranges is None or any(first <= anchor[1] <= last for first, last in ranges)


def _covered(delivered: Delivered, path: str, line: int) -> bool:
    return any(first <= line <= last for first, last in delivered.get(path, ()))


def _check_delivery(citation: Citation, delivered: Delivered) -> Citation:
    if citation.status not in {"verified", "moved"}:
        return citation
    if _covered(delivered, normalize_source_path(citation.path), citation.line):
        return citation
    return citation.model_copy(update={"status": "undelivered"})


def validate_review(
    result: ReviewResult,
    *,
    diff_text: str,
    delivered: Delivered,
    withhold_unanchored: bool = True,
    withhold_unsupported: bool = True,
) -> ReviewResult:
    """``result`` with citation delivery checked and failing findings withheld.

    Whatever the model put under ``withheld`` is discarded: only this function decides.
    """

    shown = _diff_lines(diff_text)
    kept: list[ReviewFinding] = []
    withheld: list[WithheldFinding] = []
    for finding in result.findings:
        evidence = tuple(_check_delivery(item, delivered) for item in finding.evidence)
        if evidence != finding.evidence:
            finding = finding.model_copy(update={"evidence": evidence})
        if withhold_unanchored and not _anchored(finding, shown):
            withheld.append(WithheldFinding(reason="unanchored", finding=finding))
        elif (
            withhold_unsupported
            and evidence
            and all(item.status in _FAILED for item in evidence)
        ):
            withheld.append(WithheldFinding(reason="unsupported", finding=finding))
        else:
            kept.append(finding)
    return result.model_copy(update={"findings": tuple(kept), "withheld": tuple(withheld)})


def validation_summary(result: ReviewResult) -> dict[str, object]:
    """Counts of what validation withheld and how every citation came out."""

    citations = Counter(
        citation.status
        for finding in (*result.findings, *(item.finding for item in result.withheld))
        for citation in finding.evidence
    )
    return {
        "reported": len(result.findings),
        "withheld": dict(sorted(Counter(item.reason for item in result.withheld).items())),
        "citations": dict(sorted(citations.items())),
    }


__all__ = ["finding_anchor", "validate_review", "validation_summary"]
