"""No user-facing text claims what SpecCircuit is not.

Scans the user- and operator-facing documents, release notes, the web UI, and the
publication payload templates for affirmative claims of a public preview, a
hosted service, universal SCM or language support, semantic truth, conformance proof, or
merge safety. Negations ("not a public preview", "no merge-safety claim") are allowed and
are how the documents state these limits.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).parents[1]
_SCANNED = (
    "README.md",
    "SUPPORT.md",
    "SECURITY.md",
    "CONTRIBUTING.md",
    "CHANGELOG.md",
    "TRADEMARKS.md",
    "NOTICE",
    "docs",
    "apps/web/src",
    "packages/program/src/speccircuit_program/publication_render.py",
)
_SUFFIXES = {".md", ".ts", ".tsx", ".py", ""}

# Affirmative claim shapes. A match is reported only when no negation precedes it in the
# same sentence.
BANNED = (
    r"\bpublic (?:preview|beta)\b",
    r"\bhosted (?:service|offering|saas)\b",
    r"\b(?:generally|publicly) available\b",
    r"\b(?:supports?|support for) (?:all|any|every) (?:programming )?"
    r"(?:languages?|scms?|source control systems?|providers?)\b",
    r"\buniversal (?:scm|language|provider) support\b",
    r"\b(?:guarantees?|ensures?|proves?|certif(?:y|ies)|establish(?:es)?) "
    r"(?:merge[- ]safety|semantic truth|(?:behavior(?:al)? )?conformance)\b",
    r"\bmerge[- ]safe\b",
    r"\bsafe to merge\b",
    r"\bconformance proof\b",
    r"\bsemantic truth\b",
)
_NEGATIONS = re.compile(
    r"\b(?:not|no|none|nothing|never|nor|without|isn't|is not|does not|doesn't|cannot|neither|"
    r"refus\w*|exclud\w*|forbid\w*|denies|deny|reserve[sd]?|instead of|rather than|"
    r"out of scope|non-claims?|unverifiable|ban(?:ned)?)\b",
    re.IGNORECASE,
)
_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n\s*\n|\n[-*|#]")


def _files() -> list[Path]:
    paths: list[Path] = []
    for entry in _SCANNED:
        path = _ROOT / entry
        if path.is_file():
            paths.append(path)
        elif path.is_dir():
            paths.extend(
                p
                for p in sorted(path.rglob("*"))
                if p.is_file() and p.suffix in _SUFFIXES and "node_modules" not in p.parts
            )
    return paths


_HEADING = re.compile(r"^#{1,6}\s+(.*)$", re.MULTILINE)


def _sections(text: str) -> list[tuple[str, str]]:
    """(heading, body) pairs; text before the first heading has an empty heading."""

    sections: list[tuple[str, str]] = []
    position, heading = 0, ""
    for match in _HEADING.finditer(text):
        sections.append((heading, text[position : match.start()]))
        heading, position = match.group(1), match.end()
    sections.append((heading, text[position:]))
    return sections


def violations(text: str) -> list[str]:
    found: list[str] = []
    for heading, body in _sections(text):
        # A section titled as a list of limits ("Explicitly not built", "Not supported")
        # negates every item in it.
        if _NEGATIONS.search(heading):
            continue
        found.extend(_sentence_violations(body))
    return found


def _sentence_violations(text: str) -> list[str]:
    found: list[str] = []
    for sentence in _SENTENCE.split(text):
        for pattern in BANNED:
            for match in re.finditer(pattern, sentence, re.IGNORECASE):
                prefix = sentence[: match.start()]
                if _NEGATIONS.search(prefix):
                    continue
                found.append(sentence.strip()[:160])
    return found


@pytest.mark.parametrize("path", _files(), ids=lambda p: str(p.relative_to(_ROOT)))
def test_no_affirmative_banned_claim(path: Path) -> None:
    assert violations(path.read_text(encoding="utf-8", errors="replace")) == []


def test_the_checker_catches_affirmative_claims_and_allows_negations() -> None:
    assert violations("The public preview is now open to everyone.")
    assert violations("Our report guarantees merge safety.")
    assert violations("We offer a hosted service for teams.")
    assert violations("It supports all languages out of the box.")
    assert not violations("This is not a public preview and not a hosted service.")
    assert not violations("No result claims merge safety or semantic truth.")
    assert not violations("Nothing here is a conformance proof.")
    assert not violations("## Explicitly not built\n\n- Universal language support.\n")
    assert violations("## Features\n\n- Universal language support.\n")
