"""Check what a finding cites against the revision it reviewed.

A reviewer cites `path:line` from memory of a file it read several turns earlier, so
line numbers drift by one or two and a "the same check as X does" can describe code X
does not contain. Each citation carries a quote of the cited line; product code looks
the quote up in the reviewed revision and records what it found, so a wrong line is
corrected and an invented quote is visible, without trusting the model to re-check.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import PurePosixPath

from speccircuit_core.runtime import Citation, ReviewFinding, ReviewResult

# A quote this close to the cited line counts as the line the reviewer meant.
NEAR_LINES = 3
MAX_FETCHED = 20

_RUN_CLAIM = re.compile(
    r"\b(?:I|we)\s+(?:ran|re-?ran|executed|reproduced|ran it|tried it|tested it)\b"
    r"|\b(?:running|executing) it (?:showed|printed|produced|returned)\b",
    re.IGNORECASE,
)
RUN_CLAIM_NOTE = (
    "The text describes running something, but no verification evidence is linked to "
    "this finding; read it as reasoning about the code, not an observed run."
)


def _squash(text: str) -> str:
    return " ".join(text.split())


def locate(text: str, line: int, quote: str) -> int | None:
    """The 1-based line holding ``quote``: the cited line if it is there, else the
    nearest match, preferring one within NEAR_LINES. None when the file lacks it."""

    needle = _squash(quote)
    if not needle:
        return None
    hits = [
        number
        for number, content in enumerate(text.splitlines(), start=1)
        if needle in _squash(content)
    ]
    if not hits:
        return None
    return min(hits, key=lambda number: (abs(number - line), number))


def _retarget(text: str | None, moves: dict[str, tuple[int, int]]) -> str | None:
    if not text:
        return text
    for name, (old, new) in moves.items():
        text = re.sub(rf"(?<![\w/.-]){re.escape(name)}:{old}(?!\d)", f"{name}:{new}", text)
    return text


def _check_finding(
    finding: ReviewFinding, read: Callable[[str], str | None]
) -> ReviewFinding:
    checked: list[Citation] = []
    moves: dict[str, tuple[int, int]] = {}
    basenames = [PurePosixPath(item.path).name for item in finding.evidence]
    for citation in finding.evidence:
        text = read(citation.path)
        found = None if text is None else locate(text, citation.line, citation.quote)
        if found is None:
            checked.append(citation.model_copy(update={"status": "not_found"}))
        elif found == citation.line:
            checked.append(citation.model_copy(update={"status": "verified"}))
        else:
            checked.append(
                citation.model_copy(
                    update={"status": "moved", "line": found, "cited_line": citation.line}
                )
            )
            moves[citation.path] = (citation.line, found)
            name = PurePosixPath(citation.path).name
            # A bare file name is rewritten only when it names one cited file.
            if basenames.count(name) == 1 and name != citation.path:
                moves[name] = (citation.line, found)

    update: dict[str, object] = {"evidence": tuple(checked)}
    if moves:
        for field in ("summary", "explanation", "suggested_change", "reproduction"):
            update[field] = _retarget(getattr(finding, field), moves)
    claims_run = any(
        _RUN_CLAIM.search(text or "")
        for text in (finding.summary, finding.explanation, finding.reproduction)
    )
    if claims_run and RUN_CLAIM_NOTE not in finding.unverified:
        update["unverified"] = (*finding.unverified, RUN_CLAIM_NOTE)
    return finding.model_copy(update=update)


def check_citations(
    result: ReviewResult, read: Callable[[str], str | None]
) -> ReviewResult:
    """``result`` with every citation looked up through ``read`` (path to file text,
    None when unreadable). Each distinct path is read at most once, and at most
    MAX_FETCHED paths are read; citations past that stay ``unchecked``."""

    cache: dict[str, str | None] = {}

    def cached(path: str) -> str | None:
        if path not in cache:
            if len(cache) >= MAX_FETCHED:
                return None
            cache[path] = read(path)
        return cache[path]

    findings = []
    for finding in result.findings:
        checked = _check_finding(finding, cached)
        # A path dropped by the fetch cap was never looked at, so it is unchecked, not absent.
        evidence = tuple(
            citation.model_copy(update={"status": "unchecked"})
            if citation.status == "not_found" and citation.path not in cache
            else citation
            for citation in checked.evidence
        )
        findings.append(checked.model_copy(update={"evidence": evidence}))
    return result.model_copy(update={"findings": tuple(findings)})


__all__ = ["RUN_CLAIM_NOTE", "check_citations", "locate"]
