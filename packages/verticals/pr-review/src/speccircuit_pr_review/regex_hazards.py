r"""Static screening of the regular expressions a change adds, for catastrophic backtracking.

A reviewer reading a regex judges it against the inputs it has in mind, usually the
well-formed ones today's caller passes, and backtracking blow-ups only show on near
misses such as an unterminated string. This screen parses each added JavaScript,
TypeScript, or Python regex with Python's own regex parser (the constructs involved
mean the same in both dialects) and flags three shapes a backtracking engine can take
exponential or polynomial time on:

- alternatives under an unbounded quantifier that can start with the same character,
  so one input splits between them in many ways (``(?:\\u[0-9a-f]{4}|\\.|[^"])*``);
- an unbounded quantifier whose body is itself one unbounded quantifier (``(a+)+``);
- adjacent unbounded quantifiers, with only optional items between them, that can
  consume the same character (``\d+\.?\d+``).

It is a screen, not a proof: a flagged pattern still needs an input that fails after
the ambiguous part, which the reviewer is asked to construct or rule out.
"""

from __future__ import annotations

import re
import string
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

try:
    from re import _constants as _sre
    from re import _parser as _sre_parse
except ImportError:  # Python < 3.11
    import sre_constants as _sre  # type: ignore[no-redef]
    import sre_parse as _sre_parse  # type: ignore[no-redef]

from speccircuit_core.graph import parse_unified_diff

_JS_SUFFIXES = frozenset({".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"})
_PY_SUFFIXES = frozenset({".py"})
_TEST_PATH = re.compile(
    r"(?:^|/)(?:__tests__|tests?)/|\.(?:test|spec)\.[cm]?[jt]sx?$"
    r"|(?:^|/)test_[^/]*\.py$|_test\.py$|(?:^|/)conftest\.py$"
)
# A regex literal: it follows an operator, bracket, or keyword (never a value, which would
# make the slash a division) and is not a comment.
_JS_LITERAL = re.compile(
    r"(?:^|[=(:,!&|?;{}\[]|\breturn|\btypeof)\s*"
    r"/(?![/*])((?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\[\n])+)/([dgimsuyv]*)"
)
_JS_CONSTRUCTOR = re.compile(
    r"\bRegExp\(\s*(['\"`])((?:\\.|(?!\1).)*)\1(?:\s*,\s*['\"`]([a-z]*)['\"`])?"
)
_PY_CALL = re.compile(
    r"\bre\.(?:compile|match|search|fullmatch|sub|subn|findall|finditer|split)\(\s*"
    r"([rRbB]{0,2})(['\"])((?:\\.|(?!\2).)*)\2"
)
_ALPHABET = frozenset(string.printable + "\u00e9")
_REPEATS = frozenset(
    op
    for op in (
        _sre.MAX_REPEAT,
        _sre.MIN_REPEAT,
        getattr(_sre, "POSSESSIVE_REPEAT", None),
    )
    if op is not None
)
_ATOMIC = getattr(_sre, "ATOMIC_GROUP", None)
_CATEGORY_PATTERNS = {
    _sre.CATEGORY_DIGIT: re.compile(r"\d"),
    _sre.CATEGORY_NOT_DIGIT: re.compile(r"\D"),
    _sre.CATEGORY_SPACE: re.compile(r"\s"),
    _sre.CATEGORY_NOT_SPACE: re.compile(r"\S"),
    _sre.CATEGORY_WORD: re.compile(r"\w"),
    _sre.CATEGORY_NOT_WORD: re.compile(r"\W"),
}


@dataclass(frozen=True, slots=True)
class RegexHazard:
    path: str
    line: int
    pattern: str
    kind: str
    detail: str


@dataclass(frozen=True, slots=True)
class _Regex:
    path: str
    line: int
    source: str
    flags: str


def _show(chars: Iterable[str]) -> str:
    sample = sorted(chars)[:3]
    return ", ".join(repr(char) for char in sample)


class _Analyzer:
    def __init__(self, ignore_case: bool, dot_all: bool) -> None:
        self.ignore_case = ignore_case
        self.dot_all = dot_all

    def _chars(self, chars: Iterable[str]) -> set[str]:
        found = set(chars)
        if self.ignore_case:
            found |= {char.swapcase() for char in found}
        return found & _ALPHABET

    def _class(self, items) -> set[str]:
        negate = False
        found: set[str] = set()
        for op, av in items:
            if op == _sre.NEGATE:
                negate = True
            elif op == _sre.LITERAL:
                found |= self._chars({chr(av)})
            elif op == _sre.RANGE:
                low, high = av
                found |= self._chars(char for char in _ALPHABET if low <= ord(char) <= high)
            elif op == _sre.CATEGORY:
                pattern = _CATEGORY_PATTERNS.get(av)
                found |= (
                    {char for char in _ALPHABET if pattern.fullmatch(char)}
                    if pattern is not None
                    else set(_ALPHABET)
                )
        return set(_ALPHABET) - found if negate else found

    def first(self, sequence) -> tuple[set[str], bool]:
        """Characters a sequence can start with, and whether it can match nothing."""

        found: set[str] = set()
        for item in sequence:
            chars, nullable = self.first_item(item)
            found |= chars
            if not nullable:
                return found, False
        return found, True

    def first_item(self, item) -> tuple[set[str], bool]:
        op, av = item
        if op == _sre.LITERAL:
            return self._chars({chr(av)}), False
        if op == _sre.NOT_LITERAL:
            return set(_ALPHABET) - self._chars({chr(av)}), False
        if op == _sre.ANY:
            return set(_ALPHABET) if self.dot_all else set(_ALPHABET) - {"\n"}, False
        if op == _sre.IN:
            return self._class(av), False
        if op == _sre.SUBPATTERN:
            return self.first(av[-1])
        if _ATOMIC is not None and op == _ATOMIC:
            return self.first(av)
        if op in _REPEATS:
            low, _high, body = av
            chars, nullable = self.first(body)
            return chars, nullable or low == 0
        if op == _sre.BRANCH:
            found: set[str] = set()
            nullable = False
            for alternative in av[1]:
                chars, empty = self.first(alternative)
                found |= chars
                nullable = nullable or empty
            return found, nullable
        if op in (_sre.AT, _sre.ASSERT, _sre.ASSERT_NOT):
            return set(), True
        return set(_ALPHABET), op in (_sre.GROUPREF, _sre.GROUPREF_EXISTS)

    def nullable(self, item) -> bool:
        return self.first_item(item)[1]


def _unbounded(item) -> bool:
    op, av = item
    return op in _REPEATS and av[1] == _sre.MAXREPEAT


def _unwrap(sequence, analyzer: _Analyzer):
    """The one item a sequence reduces to through groups, ignoring optional items."""

    items = [item for item in sequence if not analyzer.nullable(item)]
    while len(items) == 1 and items[0][0] == _sre.SUBPATTERN:
        items = [item for item in items[0][1][-1] if not analyzer.nullable(item)]
    return items[0] if len(items) == 1 else None


def _mark_alternatives(source: str) -> str:
    """Close every alternative with an empty lookahead.

    Python's parser merges single-character alternatives into one set, which hides the
    ambiguity of ``(\\w|\\d)+``; a trailing ``(?=)`` keeps each alternative separate and
    matches the same strings.
    """

    out: list[str] = []
    has_bar = [False]
    index = 0
    while index < len(source):
        char = source[index]
        if char == "\\":
            out.append(source[index : index + 2])
            index += 2
            continue
        if char == "[":
            end = index + 1
            if source[end : end + 1] == "^":
                end += 1
            if source[end : end + 1] == "]":
                end += 1
            while end < len(source) and source[end] != "]":
                end += 2 if source[end] == "\\" else 1
            out.append(source[index : end + 1])
            index = end + 1
            continue
        if char == "(":
            has_bar.append(False)
        elif char == "|":
            has_bar[-1] = True
            out.append("(?=)")
        elif char == ")" and len(has_bar) > 1 and has_bar.pop():
            out.append("(?=)")
        out.append(char)
        index += 1
    if has_bar[0]:
        out.append("(?=)")
    return "".join(out)


def _hazards_in(sequence, analyzer: _Analyzer) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    items = list(sequence)
    for index, item in enumerate(items):
        op, av = item
        if _unbounded(item):
            body = list(av[2])
            inner = _unwrap(body, analyzer)
            if inner is not None and _unbounded(inner):
                found.append(
                    (
                        "nested_quantifier",
                        "an unbounded quantifier repeats a body that is itself one "
                        "unbounded quantifier, so a run of matching characters splits "
                        "between the two loops in exponentially many ways",
                    )
                )
            for part in body:
                # The parser factors a prefix shared by every alternative out of the
                # branch, so (a|a) arrives as a followed by two empty alternatives.
                if part[0] == _sre.BRANCH and (
                    sum(analyzer.first(alternative)[1] for alternative in part[1][1]) > 1
                ):
                    found.append(
                        (
                            "overlapping_alternatives",
                            "two alternatives under an unbounded quantifier match the "
                            "same text, so input that fails after them is retried across "
                            "every split",
                        )
                    )
            branch = _unwrap(body, analyzer)
            if branch is not None and branch[0] == _sre.BRANCH:
                alternatives = branch[1][1]
                firsts = [analyzer.first(alternative)[0] for alternative in alternatives]
                for left in range(len(firsts)):
                    for right in range(left + 1, len(firsts)):
                        shared = firsts[left] & firsts[right]
                        if shared:
                            found.append(
                                (
                                    "overlapping_alternatives",
                                    f"alternatives {left + 1} and {right + 1} under an "
                                    "unbounded quantifier can both start with "
                                    f"{_show(shared)}, so input that fails to match "
                                    "after them is retried across every split",
                                )
                            )
            body_first = analyzer.first(body)[0]
            for following in items[index + 1 :]:
                if _unbounded(following):
                    shared = body_first & analyzer.first(following[1][2])[0]
                    if shared:
                        found.append(
                            (
                                "adjacent_quantifiers",
                                "two unbounded quantifiers with only optional items "
                                f"between them can both consume {_show(shared)}, so a "
                                "long run of it is split between them in every way",
                            )
                        )
                    break
                if not analyzer.nullable(following):
                    break
        for child in _children(item):
            found.extend(_hazards_in(child, analyzer))
    return found


def _children(item):
    op, av = item
    if op == _sre.SUBPATTERN:
        return [av[-1]]
    if _ATOMIC is not None and op == _ATOMIC:
        return [av]
    if op in _REPEATS:
        return [av[2]]
    if op == _sre.BRANCH:
        return list(av[1])
    if op in (_sre.ASSERT, _sre.ASSERT_NOT):
        return [av[1]]
    if op == _sre.GROUPREF_EXISTS:
        return [part for part in av[1:] if part is not None]
    return []


def _from_js(source: str) -> str | None:
    if re.search(r"\\[pPk]\{|\\u\{|\\c[A-Za-z]", source):
        return None
    source = re.sub(r"\(\?<(?![=!])", "(?P<", source)
    source = re.sub(r"\\k<(\w+)>", r"(?P=\1)", source)
    return source.replace("[^]", r"[\s\S]")


def _unescape_string(text: str) -> str:
    return re.sub(r"\\(.)", r"\1", text)


def _added_lines(diff_text: str, paths: Sequence[str]):
    wanted = set(paths)
    for path, file_diff in parse_unified_diff(diff_text).items():
        if path not in wanted:
            continue
        for hunk in file_diff.hunks:
            line = hunk.new_start
            for raw in hunk.text.splitlines()[1:]:
                if raw.startswith("+") and not raw.startswith("+++"):
                    yield path, line, raw[1:]
                    line += 1
                elif raw.startswith(" ") or raw == "":
                    line += 1


def _regexes(diff_text: str, paths: Sequence[str]) -> list[_Regex]:
    found: list[_Regex] = []
    for path, line, text in _added_lines(diff_text, paths):
        suffix = PurePosixPath(path).suffix.lower()
        if _TEST_PATH.search(path):
            continue
        if suffix in _JS_SUFFIXES:
            stripped = text.lstrip()
            if stripped.startswith(("//", "*", "/*")):
                continue
            for match in _JS_LITERAL.finditer(text):
                source = _from_js(match.group(1))
                if source is not None:
                    found.append(_Regex(path, line, source, match.group(2)))
            for match in _JS_CONSTRUCTOR.finditer(text):
                source = _from_js(_unescape_string(match.group(2)))
                if source is not None:
                    found.append(_Regex(path, line, source, match.group(3) or ""))
        elif suffix in _PY_SUFFIXES:
            if text.lstrip().startswith("#"):
                continue
            for match in _PY_CALL.finditer(text):
                raw = "r" in match.group(1).lower()
                body = match.group(3)
                found.append(
                    _Regex(path, line, body if raw else _unescape_string(body), "")
                )
    return found


def find_regex_hazards(diff_text: str, scope: Sequence[str]) -> tuple[RegexHazard, ...]:
    """Backtracking hazards in regexes the scoped, non-test files add, in diff order."""

    hazards: list[RegexHazard] = []
    for regex in _regexes(diff_text, scope):
        ignore_case = "i" in regex.flags
        flags = re.IGNORECASE if ignore_case else 0
        try:
            parsed = _sre_parse.parse(_mark_alternatives(regex.source), flags)
        except (re.error, OverflowError, RecursionError, ValueError):
            continue
        analyzer = _Analyzer(ignore_case=ignore_case, dot_all="s" in regex.flags)
        seen: set[tuple[str, str]] = set()
        for kind, detail in _hazards_in(parsed, analyzer):
            if (kind, detail) in seen:
                continue
            seen.add((kind, detail))
            hazards.append(RegexHazard(regex.path, regex.line, regex.source, kind, detail))
    return tuple(hazards)


def regex_hazard_prompt(hazards: Sequence[RegexHazard]) -> str:
    """The unit-prompt section that hands the reviewer the screen's results."""

    if not hazards:
        return ""
    lines = "\n".join(
        f"- {hazard.path}:{hazard.line} ({hazard.kind}) `{hazard.pattern}`: {hazard.detail}."
        for hazard in hazards
    )
    return (
        "Static regex screen. Product code parsed the regexes this scope adds and flagged "
        "these shapes a backtracking engine can take exponential or polynomial time on. "
        "For each one, either report a finding (category performance, anchored to that "
        "line) naming an input that matches the ambiguous part and then fails, such as an "
        "unterminated string or a long run of the shared character, and a rewrite whose "
        "alternatives cannot start the same way; or name it in the summary with the "
        "reason no such input can reach it. Consider every input the code accepts, not "
        "only what today's caller passes.\n"
        f"{lines}"
    )


__all__ = ["RegexHazard", "find_regex_hazards", "regex_hazard_prompt"]
