"""Split a large pull request into bounded review units and merge their results.

One reviewer pass over a 17k-line change skims: it reads the biggest file once and
spends the rest of its budget elsewhere. Each unit here is a package-local group of
changed files small enough to read properly, and every file in a unit must come back
with an explicit verdict.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

from speccircuit_core.graph import parse_unified_diff
from speccircuit_core.runtime import FileVerdict, ReviewFinding, ReviewResult, WithheldFinding

_FOCUS_SUFFIXES = frozenset(
    {".css", ".js", ".jsx", ".less", ".mjs", ".py", ".scss", ".ts", ".tsx"}
)
_CONTEXT_ONLY = re.compile(
    r"(?:^|/)(?:__tests__|__snapshots__|__mocks__|tests?)/"
    r"|\.(?:test|spec|stories|story|cy|nodetest)\.[cm]?[jt]sx?$"
    r"|\.generated\.[cm]?[jt]sx?$"
    r"|\.d\.ts$"
    # Translated message catalogs (Widget.de.ts, Widget.zh-Hans.ts); English stays in scope.
    r"|\.(?:ar|cs|da|de|el|es|fi|fr|he|hi|hu|id|it|ja|ko|nb|nl|no|pl|pt|ro|ru|sv|th|tr|uk|vi|zh)"
    r"(?:-[A-Za-z0-9]+)?\.[cm]?[jt]s$"
)
_STYLE_SUFFIXES = frozenset({".css", ".less", ".scss"})


@dataclass(frozen=True, slots=True)
class ReviewUnit:
    """A slice of the change one reviewer pass owns.

    ``files`` each need a verdict; ``related`` are changed tests and stories in the same
    package, offered as context rather than as scope.
    """

    label: str
    files: tuple[str, ...]
    related: tuple[str, ...]
    changed_lines: int
    strong: bool = False


# Fitted to a large review where units of one to nine files used 20 to 66 tool calls,
# with little relation to changed lines; the slack covers turns that call no tool.
_BUDGET_BASE = 20
_BUDGET_PER_FILE = 4
_BUDGET_LINES_PER_CALL = 40
_TURN_SLACK = 8


def unit_tool_budget(unit: ReviewUnit, ceiling: int) -> int:
    """Tool calls a unit may spend: a small unit gets a small budget, never above ``ceiling``."""

    budget = (
        _BUDGET_BASE
        + _BUDGET_PER_FILE * len(unit.files)
        + unit.changed_lines // _BUDGET_LINES_PER_CALL
    )
    return min(ceiling, budget)


def unit_max_turns(unit: ReviewUnit, tool_ceiling: int, turn_ceiling: int) -> int:
    """Turns a unit may take: its tool budget plus slack, never above ``turn_ceiling``."""

    return min(turn_ceiling, unit_tool_budget(unit, tool_ceiling) + _TURN_SLACK)


def is_focus_path(path: str) -> bool:
    """Whether a changed file needs its own verdict (source and styles, not tests)."""

    return (
        PurePosixPath(path).suffix.lower() in _FOCUS_SUFFIXES
        and _CONTEXT_ONLY.search(path) is None
    )


def _changed_line_counts(diff_text: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for path, file_diff in parse_unified_diff(diff_text).items():
        total = 0
        for hunk in file_diff.hunks:
            total += sum(
                1
                for line in hunk.text.splitlines()[1:]
                if line[:1] in {"+", "-"} and not line.startswith(("+++", "---"))
            )
        counts[path] = total
    return counts


def _group(path: str) -> str:
    parts = PurePosixPath(path).parts
    if len(parts) >= 3:
        return "/".join(parts[:2])
    return parts[0] if len(parts) == 2 else "."


def plan_review_units(
    diff_text: str,
    changed_paths: Sequence[str],
    *,
    max_unit_lines: int,
    max_units: int,
    strong_min_lines: int | None,
) -> tuple[ReviewUnit, ...]:
    """Group changed focus files by package into at most ``max_units`` units.

    A change whose focus files total ``max_unit_lines`` or fewer is one unit. Otherwise
    files are packed in path order up to ``max_unit_lines`` changed lines per unit; a
    single file larger than that is its own unit. When there are more units than
    ``max_units``, the two smallest are merged until the bound holds. A unit at or over
    ``strong_min_lines`` changed lines is marked ``strong``.
    """

    if max_unit_lines < 1 or max_units < 1:
        raise ValueError("max_unit_lines and max_units must be positive")
    counts = _changed_line_counts(diff_text)
    focus: dict[str, list[str]] = {}
    related: dict[str, list[str]] = {}
    for path in sorted(set(changed_paths)):
        bucket = focus if is_focus_path(path) else related
        bucket.setdefault(_group(path), []).append(path)

    # Style lines count half: they read faster than code and should not crowd it out.
    sizes = {
        path: max(
            1,
            counts.get(path, 0) // 2
            if PurePosixPath(path).suffix.lower() in _STYLE_SUFFIXES
            else counts.get(path, 0),
        )
        for paths in focus.values()
        for path in paths
    }
    if not sizes:
        return ()
    if sum(sizes.values()) <= max_unit_lines:
        # A change that fits one unit is reviewed in one pass, however many packages it
        # touches; splitting only pays off once a single pass would have to skim.
        files = sorted(sizes)
        lines = sum(sizes.values())
        return (
            ReviewUnit(
                label="all changes",
                files=tuple(files),
                related=tuple(sorted(path for paths in related.values() for path in paths)),
                changed_lines=lines,
                strong=strong_min_lines is not None and lines >= strong_min_lines,
            ),
        )

    units: list[tuple[str, list[str], int]] = []
    for group, paths in sorted(focus.items()):
        current: list[str] = []
        lines = 0
        for path in paths:
            size = sizes[path]
            if current and lines + size > max_unit_lines:
                units.append((group, current, lines))
                current, lines = [], 0
            current.append(path)
            lines += size
        if current:
            units.append((group, current, lines))

    while len(units) > max_units:
        units.sort(key=lambda unit: unit[2])
        (first_group, first_files, first_lines), (second_group, second_files, second_lines) = (
            units[0],
            units[1],
        )
        groups = sorted({*first_group.split(" + "), *second_group.split(" + ")})
        units = [
            (" + ".join(groups), sorted(first_files + second_files), first_lines + second_lines),
            *units[2:],
        ]

    planned: list[ReviewUnit] = []
    group_parts: dict[str, int] = {}
    for group, _files, _lines in units:
        group_parts[group] = group_parts.get(group, 0) + 1
    seen: dict[str, int] = {}
    for group, files, lines in sorted(units, key=lambda unit: (unit[0], unit[1])):
        seen[group] = seen.get(group, 0) + 1
        label = (
            group
            if group_parts[group] == 1
            else f"{group} ({seen[group]}/{group_parts[group]})"
        )
        context = sorted(
            path for name in group.split(" + ") for path in related.get(name, [])
        )
        planned.append(
            ReviewUnit(
                label=label,
                files=tuple(files),
                related=tuple(context),
                changed_lines=lines,
                strong=strong_min_lines is not None and lines >= strong_min_lines,
            )
        )
    return tuple(planned)


def unit_scope_prompt(unit: ReviewUnit, index: int, total: int) -> str:
    """The scope paragraph appended to the review prompt for one unit."""

    lines = [
        f"Review unit {index} of {total}: {unit.label} ({unit.changed_lines} changed lines).",
        "Other reviewers cover the rest of this pull request. Your scope is exactly these "
        "changed files; read each one's hunks and the file itself:",
        *(f"- {path}" for path in unit.files),
    ]
    if unit.related:
        lines.append(
            "Changed tests and stories for this scope, to read as context (they show what "
            "is exercised, not that the code is correct). A defect in one of these tests "
            "is still a finding, anchored to that test's changed line; they need no verdict:"
        )
        lines.extend(f"- {path}" for path in unit.related)
    lines.append(
        f"Anchor every {'other ' if unit.related else ''}finding to a changed line in your "
        "scope, and return file_verdicts with one entry per scoped file: clean or findings, "
        "plus a one-line note on what you checked. You may read any other file for context."
    )
    return "\n".join(lines)


def merge_review_results(
    units: Sequence[ReviewUnit],
    results: Sequence[ReviewResult | None],
) -> ReviewResult:
    """Combine per-unit results into the one review the run records.

    Findings are concatenated with exact duplicates (same anchor, category, and
    explanation) removed. A unit that failed contributes ``not_reviewed`` verdicts for
    its files, and the merged confidence is the lowest unit confidence.
    """

    findings: list[ReviewFinding] = []
    withheld: list[WithheldFinding] = []
    seen: set[tuple[str | None, str, str]] = set()
    verdicts: dict[str, FileVerdict] = {}
    summaries: list[str] = []
    confidences: list[float] = []
    for unit, result in zip(units, results, strict=True):
        if result is None:
            summaries.append(f"[{unit.label}] review failed; its files were not reviewed.")
            for path in unit.files:
                verdicts.setdefault(
                    path,
                    FileVerdict(path=path, verdict="not_reviewed", note="review unit failed"),
                )
            continue
        confidences.append(result.confidence)
        summaries.append(f"[{unit.label}] {result.summary}")
        for finding in result.findings:
            key = (finding.anchor, finding.category, finding.explanation)
            if key not in seen:
                seen.add(key)
                findings.append(finding)
        withheld.extend(result.withheld)
        for verdict in result.file_verdicts:
            verdicts[verdict.path] = verdict
        for path in unit.files:
            verdicts.setdefault(
                path, FileVerdict(path=path, verdict="not_reviewed", note="no verdict returned")
            )
    if not confidences:
        raise RuntimeError("every review unit failed")
    return ReviewResult(
        findings=tuple(findings),
        summary="\n\n".join(summaries),
        confidence=min(confidences),
        file_verdicts=tuple(verdicts[path] for path in sorted(verdicts)),
        withheld=tuple(withheld),
    )


def coverage_output(
    required: Sequence[str], result: ReviewResult
) -> dict[str, int | list[str]]:
    """Step-output summary of per-file verdict coverage."""

    reviewed = result.verdict_paths()
    missing = sorted(path for path in required if path not in reviewed)
    return {
        "required_files": len(required),
        "reviewed_files": len(required) - len(missing),
        "not_reviewed": missing[:50],
    }


__all__ = [
    "ReviewUnit",
    "coverage_output",
    "is_focus_path",
    "merge_review_results",
    "plan_review_units",
    "unit_scope_prompt",
]
