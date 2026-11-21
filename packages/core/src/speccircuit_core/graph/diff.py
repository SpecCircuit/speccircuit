"""Small, dependency-free unified diff parser used by runtime graph tools."""

from __future__ import annotations

import re

from pydantic import BaseModel, Field

from .blast_radius import LineRange
from .paths import normalize_source_path

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class DiffHunk(BaseModel):
    path: str
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    text: str
    changed_ranges: list[LineRange] = Field(default_factory=list)


class FileDiff(BaseModel):
    path: str
    changed_ranges: list[LineRange] = Field(default_factory=list)
    hunks: list[DiffHunk] = Field(default_factory=list)


def _diff_path(value: str) -> str | None:
    value = value.strip().split("\t", 1)[0]
    if value == "/dev/null":
        return None
    # git uses a/ and b/; Bitbucket Data Center uses src:// and dst://.
    for prefix in ("a/", "b/", "src://", "dst://"):
        if value.startswith(prefix):
            value = value[len(prefix) :]
            break
    return normalize_source_path(value)


def _merge_ranges(ranges: list[LineRange]) -> list[LineRange]:
    merged: list[LineRange] = []
    for item in sorted(ranges, key=lambda value: (value.start_line, value.end_line)):
        if merged and item.start_line <= merged[-1].end_line + 1:
            merged[-1].end_line = max(merged[-1].end_line, item.end_line)
        else:
            merged.append(item.model_copy())
    return merged


def _parse_hunk(path: str, lines: list[str]) -> DiffHunk:
    match = _HUNK.match(lines[0])
    if match is None:
        raise ValueError(f"invalid unified diff hunk header: {lines[0]}")
    old_start, old_count, new_start, new_count = (
        int(match.group(1)),
        int(match.group(2) or 1),
        int(match.group(3)),
        int(match.group(4) or 1),
    )
    new_line = new_start
    changed: list[LineRange] = []
    for line in lines[1:]:
        if line.startswith("+") and not line.startswith("+++"):
            changed.append(LineRange(start_line=max(1, new_line), end_line=max(1, new_line)))
            new_line += 1
        elif line.startswith("-") and not line.startswith("---"):
            anchor = max(1, new_line)
            changed.append(LineRange(start_line=anchor, end_line=anchor))
        elif line.startswith(" "):
            new_line += 1
        elif line.startswith("\\ No newline"):
            continue
    return DiffHunk(
        path=path,
        old_start=old_start,
        old_count=old_count,
        new_start=new_start,
        new_count=new_count,
        text="\n".join(lines),
        changed_ranges=_merge_ranges(changed),
    )


def parse_unified_diff(diff: str) -> dict[str, FileDiff]:
    """Extract target-file changed lines and complete hunk text."""
    files: dict[str, FileDiff] = {}
    current_path: str | None = None
    hunk_lines: list[str] = []

    def finish_hunk() -> None:
        nonlocal hunk_lines
        if current_path is not None and hunk_lines:
            hunk = _parse_hunk(current_path, hunk_lines)
            file_diff = files.setdefault(current_path, FileDiff(path=current_path))
            file_diff.hunks.append(hunk)
            file_diff.changed_ranges.extend(hunk.changed_ranges)
        hunk_lines = []

    for line in diff.splitlines():
        if line.startswith("diff --git "):
            finish_hunk()
            parts = line.split(" ")
            current_path = _diff_path(parts[3]) if len(parts) >= 4 else None
        elif line.startswith("+++ "):
            finish_hunk()
            target = _diff_path(line[4:])
            if target is not None:
                current_path = target
                files.setdefault(target, FileDiff(path=target))
        elif line.startswith("@@ "):
            finish_hunk()
            hunk_lines = [line]
        elif hunk_lines:
            hunk_lines.append(line)
    finish_hunk()
    for file_diff in files.values():
        file_diff.changed_ranges = _merge_ranges(file_diff.changed_ranges)
    return dict(sorted(files.items()))


def extract_changed_ranges(diff: str) -> dict[str, list[LineRange]]:
    return {path: item.changed_ranges for path, item in parse_unified_diff(diff).items()}


def extract_diff_hunks(diff: str) -> dict[str, list[str]]:
    return {
        path: [hunk.text for hunk in item.hunks]
        for path, item in parse_unified_diff(diff).items()
    }
