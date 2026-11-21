"""Bounded, redacted, revision-qualified source excerpts for correction and ambiguity.

Excerpts are served only for a step's own ``sourceRef`` in a revision of a visible
attachment, only from the snapshot the promoting run captured at exactly that revision,
and never across projects. They are bounded in lines and characters and pass through a
conservative secret redactor before leaving the process. A deleted run means the source
is gone: the excerpt is reported unavailable, never reconstructed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

MAX_EXCERPT_LINES = 60
MAX_EXCERPT_CHARS = 6_000
CONTEXT_LINES = 3
REDACTION = "[REDACTED]"

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{16,}\b"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}"),
    re.compile(
        r"(?i)((?:password|passwd|secret|token|api[_-]?key|access[_-]?key|client[_-]?secret)"
        r"\s*[:=]\s*)(['\"]?)[^'\"\s,;]{6,}\2"
    ),
)


def redact(text: str) -> tuple[str, int]:
    """Replace likely secrets; returns the text and the number of redactions."""

    count = 0
    for pattern in _SECRET_PATTERNS:
        if pattern.groups >= 2:
            text, replaced = pattern.subn(lambda m: f"{m.group(1)}{REDACTION}", text)
        else:
            text, replaced = pattern.subn(REDACTION, text)
        count += replaced
    return text, count


@dataclass(frozen=True, slots=True)
class Excerpt:
    path: str
    revision: str
    start_line: int
    end_line: int
    text: str
    truncated: bool
    redactions: int

    def as_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "revision": self.revision,
            "startLine": self.start_line,
            "endLine": self.end_line,
            "text": self.text,
            "truncated": self.truncated,
            "redactions": self.redactions,
        }


def excerpt(
    source: str, *, path: str, revision: str, start_line: int | None, end_line: int | None
) -> Excerpt:
    lines = source.splitlines()
    first = max(1, (start_line or 1) - CONTEXT_LINES)
    last = min(len(lines), (end_line or start_line or 1) + CONTEXT_LINES)
    truncated = False
    if last - first + 1 > MAX_EXCERPT_LINES:
        last = first + MAX_EXCERPT_LINES - 1
        truncated = True
    text = "\n".join(lines[first - 1 : last])
    if len(text) > MAX_EXCERPT_CHARS:
        text = text[:MAX_EXCERPT_CHARS]
        truncated = True
    text, redactions = redact(text)
    return Excerpt(
        path=path,
        revision=revision,
        start_line=first,
        end_line=max(first, last),
        text=text,
        truncated=truncated,
        redactions=redactions,
    )


__all__ = ["MAX_EXCERPT_CHARS", "MAX_EXCERPT_LINES", "Excerpt", "excerpt", "redact"]
