"""Static screens for what a change leaves behind in code it does not touch.

The reviewer reads the change and follows imports, so it misses readers that hold a
removed value as text: a translation key, a ``data-tid`` a test selects on, a CSS
variable, a renamed export someone still imports, a file path a deleted module was
reached by, or a line the change fixed here but copied, unfixed, elsewhere. These are
cheap to find by text over the head revision and expensive for a model to remember to
look for, so product code looks first and hands the reviewer the hits as leads.

Every screen is a pure function of the diff and the head revision's files, so the leads
a review saw are reproducible. A lead is not a finding: the reviewer must open it and
decide.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

from speccircuit_core.graph import normalize_source_path
from speccircuit_core.models import ChangedFile

MAX_HINTS = 30
MAX_LOCATIONS = 4
_MAX_NEEDLES = 80
_MIN_COPY_CHARS = 30
_MAX_TEXT = 160
_DEFAULT_TRANSLATION_CALLS = ("intl", "t")

_EXPORT = re.compile(
    r"\bexport\s+(?:default\s+)?(?:declare\s+)?(?:async\s+)?"
    r"(?:function\*?|const|let|var|class|interface|type|enum)\s+([A-Za-z_$][\w$]*)"
)
_DATA_TID = re.compile(r"""\bdata-tid\s*=\s*\{?\s*["'`]([^"'`{}$]+)["'`]""")
_CSS_VARIABLE = re.compile(r"^\s*(--[A-Za-z][\w-]*)\s*:")
_CSS_CLASS = re.compile(r"^\s*\.([A-Za-z][\w-]*)[\s,{:.>+~\[]")
_IMPORT_LINE = re.compile(r"\b(?:import|from|require|export)\b")


@dataclass(frozen=True, slots=True)
class Location:
    path: str
    line: int
    text: str


@dataclass(frozen=True, slots=True)
class Hint:
    """One lead: ``kind`` names the screen, ``value`` what was removed, and where."""

    kind: str
    value: str
    origin: str
    locations: tuple[Location, ...]


@dataclass(slots=True)
class _Sides:
    removed: list[tuple[str, str]]
    added: set[str]


_HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


def _diff_sides(diff_text: str) -> _Sides:
    """Removed lines with their file, and every added line, stripped.

    Hunk headers say how many old and new lines follow, so a removed line whose text
    starts with ``--`` is never taken for the next file's header.
    """

    sides = _Sides(removed=[], added=set())
    path: str | None = None
    old_left = new_left = 0
    for line in diff_text.splitlines():
        if old_left <= 0 and new_left <= 0:
            hunk = _HUNK.match(line)
            if hunk is not None:
                old_left = int(hunk.group(1) or 1)
                new_left = int(hunk.group(2) or 1)
            elif line.startswith("diff --git "):
                path = None
            elif line.startswith(("--- ", "+++ ")):
                raw = line[4:].split("\t", 1)[0]
                for prefix in ("a/", "b/", "src://", "dst://"):
                    raw = raw.removeprefix(prefix)
                if raw != "/dev/null" and (path is None or line.startswith("--- ")):
                    path = normalize_source_path(raw)
            continue
        if line.startswith("\\"):
            continue
        if line.startswith("-"):
            old_left -= 1
            if path is not None:
                sides.removed.append((path, line[1:]))
        elif line.startswith("+"):
            new_left -= 1
            sides.added.add(line[1:].strip())
        else:
            old_left -= 1
            new_left -= 1
    return sides


def _translation_pattern(calls: Sequence[str]) -> re.Pattern[str]:
    names = "|".join(
        r"\.".join(
            r"[A-Za-z_$][\w$]*" if part == "*" else re.escape(part) for part in call.split(".")
        )
        for call in (calls or _DEFAULT_TRANSLATION_CALLS)
    )
    return re.compile(rf"(?<![\w$.])(?:{names})\(\s*[\"'`]([\w.-]+\.[\w.-]+)[\"'`]")


def _word(value: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![\w$-]){re.escape(value)}(?![\w$-])")


def _needles(
    sides: _Sides, translation: re.Pattern[str]
) -> list[tuple[str, str, str, re.Pattern[str]]]:
    """``(kind, value, origin, pattern)`` for every removed value no added line keeps."""

    added_text = "\n".join(sides.added)
    found: dict[tuple[str, str], tuple[str, str, str, re.Pattern[str]]] = {}

    def add(kind: str, value: str, origin: str, pattern: re.Pattern[str]) -> None:
        if (kind, value) not in found and not pattern.search(added_text):
            found[(kind, value)] = (kind, value, origin, pattern)

    for origin, text in sides.removed:
        for name in _EXPORT.findall(text):
            if len(name) > 2:
                add("removed_export", name, origin, _word(name))
        for value in _DATA_TID.findall(text):
            add("removed_data_tid", value, origin, _word(value))
        for key in translation.findall(text):
            add("removed_translation_key", key, origin, _word(key))
        if origin.endswith((".css", ".scss", ".less", ".pcss")):
            variable = _CSS_VARIABLE.match(text)
            if variable:
                add("removed_css_variable", variable.group(1), origin, _word(variable.group(1)))
            selector = _CSS_CLASS.match(text)
            if selector:
                add("removed_css_class", selector.group(1), origin, _word(selector.group(1)))
    return list(found.values())[:_MAX_NEEDLES]


def _module_stem(path: str) -> str | None:
    pure = PurePosixPath(path)
    parts = pure.with_suffix("").parts
    if parts and parts[-1] == "index":
        parts = parts[:-1]
    if not parts:
        return None
    stem = "/".join(parts[-2:])
    return stem if len(stem) > 3 else None


def _scan(
    files: Mapping[str, str],
    pattern: re.Pattern[str],
    *,
    exclude: frozenset[str],
    line_filter: re.Pattern[str] | None = None,
    skip_text: str | None = None,
) -> tuple[Location, ...]:
    hits: list[Location] = []
    for path, content in files.items():
        if path in exclude or pattern.search(content) is None:
            continue
        for number, line in enumerate(content.splitlines(), start=1):
            if pattern.search(line) is None:
                continue
            if line_filter is not None and line_filter.search(line) is None:
                continue
            if skip_text is not None and line.strip() == skip_text:
                continue
            hits.append(Location(path, number, line.strip()[:_MAX_TEXT]))
            if len(hits) >= MAX_LOCATIONS:
                return tuple(hits)
    return tuple(hits)


def _copies(sides: _Sides, files: Mapping[str, str]) -> list[Hint]:
    """Removed lines, not re-added anywhere, that still exist verbatim at the head."""

    wanted: dict[str, str] = {}
    for origin, text in sides.removed:
        stripped = text.strip()
        if (
            len(stripped) >= _MIN_COPY_CHARS
            and re.search(r"[A-Za-z]", stripped)
            and not stripped.startswith(("//", "#", "*", "/*", "import ", "from "))
            and stripped not in sides.added
        ):
            wanted.setdefault(stripped, origin)
        if len(wanted) >= _MAX_NEEDLES:
            break
    if not wanted:
        return []
    found: dict[str, list[Location]] = {}
    for path, content in files.items():
        for number, line in enumerate(content.splitlines(), start=1):
            stripped = line.strip()
            if stripped in wanted and len(found.setdefault(stripped, [])) < MAX_LOCATIONS:
                found[stripped].append(Location(path, number, stripped[:_MAX_TEXT]))
    return [
        Hint("removed_line_copy", text[:_MAX_TEXT], wanted[text], tuple(locations))
        for text, locations in found.items()
        if locations
    ]


def find_left_behind(
    diff_text: str,
    changed_files: Iterable[ChangedFile],
    files: Mapping[str, str],
    *,
    translation_calls: Sequence[str] = (),
) -> tuple[Hint, ...]:
    """Leads for what the change removes or moves that unchanged code still holds."""

    changed = tuple(changed_files)
    touched = frozenset(
        normalize_source_path(path)
        for item in changed
        for path in (item.path, item.old_path)
        if path
    )
    sides = _diff_sides(diff_text)
    hints: list[Hint] = _copies(sides, files)
    for kind, value, origin, pattern in _needles(sides, _translation_pattern(translation_calls)):
        locations = _scan(files, pattern, exclude=touched)
        if locations:
            hints.append(Hint(kind, value, origin, locations))
    for item in changed:
        old = item.old_path if item.status == "renamed" else item.path
        if item.status not in {"renamed", "deleted"} or not old:
            continue
        stem = _module_stem(normalize_source_path(old))
        if stem is None:
            continue
        locations = _scan(
            files, re.compile(re.escape(stem)), exclude=touched, line_filter=_IMPORT_LINE
        )
        if locations:
            hints.append(Hint("moved_path_reference", stem, normalize_source_path(old), locations))
    return tuple(hints[:MAX_HINTS])


_KIND_TEXT = {
    "removed_line_copy": "a line this change removes still exists verbatim",
    "removed_export": "an export this change removes is still named",
    "removed_data_tid": "a data-tid this change removes is still used",
    "removed_translation_key": "a translation key this change stops using still appears",
    "removed_css_variable": "a CSS variable this change removes is still read",
    "removed_css_class": "a CSS class this change removes is still referenced",
    "moved_path_reference": "a path this change deletes or renames is still imported",
}


def left_behind_prompt(hints: Sequence[Hint]) -> str:
    """The leads as a prompt section, or an empty string when there are none."""

    if not hints:
        return ""
    lines = [
        "Left-behind leads. Product code searched every file at the head revision, "
        "outside the files this change touches, for things the change removes or moves. "
        "Each is a lead, not a finding: open the location, decide whether the change "
        "breaks it or leaves a stale copy, and report only what the code confirms, "
        "anchored to the changed line that causes it. A translation key that only a "
        "catalog still holds is dead text, not a break."
    ]
    for hint in hints:
        where = "; ".join(f"{item.path}:{item.line} `{item.text}`" for item in hint.locations)
        kind = _KIND_TEXT.get(hint.kind, hint.kind)
        lines.append(f"- {kind} (`{hint.value}`, from {hint.origin}): {where}")
    return "\n".join(lines)


def hints_for_scope(hints: Sequence[Hint], scope: Iterable[str]) -> tuple[Hint, ...]:
    paths = frozenset(scope)
    return tuple(hint for hint in hints if hint.origin in paths)


def left_behind_summary(hints: Sequence[Hint]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for hint in hints:
        counts[hint.kind] = counts.get(hint.kind, 0) + 1
    return dict(sorted(counts.items()))


__all__ = [
    "Hint",
    "Location",
    "find_left_behind",
    "hints_for_scope",
    "left_behind_prompt",
    "left_behind_summary",
]
