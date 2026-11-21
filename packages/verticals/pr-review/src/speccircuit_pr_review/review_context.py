"""Prompt sections that carry context across review units and from behavior analysis."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from speccircuit_core.behavior import BehaviorComparison
from speccircuit_core.graph import DependencyGraph

from .partition import ReviewUnit

_MAX_BEHAVIOR_CHARS = 8_000
_MAX_LINKS = 30
_MAX_UNIT_FILES_LISTED = 12
_RELATION_ORDER = ("import", "call", "shared value")


@dataclass(frozen=True, slots=True)
class FileLink:
    """Two changed files in different units that the graph connects."""

    path: str
    other: str
    relation: str
    detail: str = ""


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else f"{text[: limit - 1]}…"


def behavior_prompt(comparison: BehaviorComparison | None) -> str:
    """The behavior-analysis leads a reviewer checks against the code, or ``""``."""

    if comparison is None or not comparison.behaviors:
        return ""
    lines = [
        "Behavior analysis of this change (step 4) found the externally observable "
        "behaviors below. It is a model's reading of the code, not verified evidence: "
        "treat each item as a lead. Check that the changed code really does it, and "
        "that every caller, reader, and user-facing surface (labels, text, ids, routes) "
        "still expects it. A behavior the change adds or modifies without saying so in "
        "its description is worth a finding or a reviewer_question."
    ]
    if comparison.status != "complete":
        lines.append(
            f"The analysis is {comparison.status}: behaviors beyond these were not "
            "analyzed, so absence here proves nothing."
        )
    used = sum(len(line) for line in lines)
    for item in comparison.behaviors:
        entry = f"- [{item.classification}] {_clip(item.title, 160)}: {_clip(item.summary, 600)}"
        if item.unresolved_questions:
            entry += f" Open question: {_clip(item.unresolved_questions[0], 300)}"
        if used + len(entry) > _MAX_BEHAVIOR_CHARS:
            lines.append("- (more behaviors omitted for length)")
            break
        lines.append(entry)
        used += len(entry)
    return "\n".join(lines) + "\n\n"


def cross_unit_links(
    graph: DependencyGraph, units: Sequence[ReviewUnit]
) -> dict[str, tuple[FileLink, ...]]:
    """Per unit label, the graph links from its files to changed files of other units.

    Imports and calls connect the two files directly; a value node connects a file that
    branches on a string literal with a file that writes it.
    """

    owner = {path: unit.label for unit in units for path in unit.files}
    found: set[tuple[str, str, str, str]] = set()

    def link(a: str, b: str, relation: str, detail: str = "") -> None:
        if a in owner and b in owner and owner[a] != owner[b]:
            found.add((a, b, relation, detail))
            found.add((b, a, relation, detail))

    readers: dict[str, set[str]] = {}
    writers: dict[str, set[str]] = {}
    for edge in graph.edges:
        source = graph.nodes.get(edge.source)
        target = graph.nodes.get(edge.target)
        if source is None or target is None:
            continue
        if edge.kind == "import":
            link(source.path, target.path, "import")
        elif edge.kind == "call":
            link(source.path, target.path, "call")
        elif edge.kind == "usage" and target.kind == "value":
            readers.setdefault(target.id, set()).add(source.path)
        elif edge.kind == "usage" and source.kind == "value":
            writers.setdefault(source.id, set()).add(target.path)
    for value_id, reading in readers.items():
        name = graph.nodes[value_id].name
        for reader in reading:
            for writer in writers.get(value_id, set()):
                link(reader, writer, "shared value", name)

    by_unit: dict[str, list[FileLink]] = {}
    for path, other, relation, detail in sorted(
        found, key=lambda item: (item[0], _RELATION_ORDER.index(item[2]), item[1], item[3])
    ):
        by_unit.setdefault(owner[path], []).append(FileLink(path, other, relation, detail))
    return {label: tuple(links) for label, links in by_unit.items()}


def cross_unit_prompt(
    unit: ReviewUnit, units: Sequence[ReviewUnit], links: Sequence[FileLink]
) -> str:
    """What the other units cover and how this unit's files connect to them."""

    others = [other for other in units if other.label != unit.label]
    if not others:
        return ""
    owner = {path: other.label for other in others for path in other.files}
    lines = ["Other review units in this pull request (their files are context for you):"]
    for other in others:
        listed = ", ".join(other.files[:_MAX_UNIT_FILES_LISTED])
        more = len(other.files) - _MAX_UNIT_FILES_LISTED
        lines.append(f"- {other.label}: {listed}{f' and {more} more' if more > 0 else ''}")
    if links:
        lines.append(
            "Your files connect to changed files in those units. A defect that only "
            "appears when the two sides meet (one writes a value the other branches on, "
            "one calls the other with changed arguments) is yours to report, anchored to "
            "your changed line, so open the other side before calling yours clean:"
        )
        for item in links[:_MAX_LINKS]:
            detail = f" '{item.detail}'" if item.detail else ""
            lines.append(
                f"- {item.path} <-> {item.other} ({owner[item.other]}): "
                f"{item.relation}{detail}"
            )
        if len(links) > _MAX_LINKS:
            lines.append(f"- and {len(links) - _MAX_LINKS} more links")
    return "\n".join(lines)
