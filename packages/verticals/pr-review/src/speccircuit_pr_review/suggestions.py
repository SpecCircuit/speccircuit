"""Say when a suggested change rests on no existing line of the repository.

A reviewer can propose replacement code that the repository's own tooling undoes when
the author commits it: a lint autofix that drops an argument, a formatter that rewrites
a form. Code already in the reviewed revision is the cheapest evidence that a form is
left alone, so the reviewer is asked to mark the existing line a suggestion is modeled
on as a ``precedent`` citation, and ``check_citations`` looks that quote up like any
other.

Asking is not checking. A suggested change that quotes code and has no precedent
citation that checked out is reported with ``UNBACKED_SUGGESTION_NOTE`` under
``unverified``. The suggestion itself is never dropped or rewritten, and a precedent
that checks out proves only that the quoted line exists, not that the suggestion
matches it.
"""

from __future__ import annotations

import re

from speccircuit_core.runtime import ReviewFinding, ReviewResult

UNBACKED_SUGGESTION_NOTE = (
    "The suggested change cites no existing line that checks out as its model, so "
    "nothing shows the repository already writes it this way or that its linters and "
    "formatters would leave it as written."
)

_SPAN = re.compile(r"```(.+?)(?:```|\Z)|`([^`\n]+)`", re.DOTALL)
# The rest of a fence's opening line: a language name or nothing.
_FENCE_INFO = re.compile(r"\A[\w+#.-]*[ \t]*\n")
# Comments that start a line. A span that holds nothing else only rewords a comment, so
# it proposes no code form to find a precedent for.
_COMMENT = re.compile(
    r"^[ \t]*(?:/\*.*?(?:\*/|\Z)|<!--.*?(?:-->|\Z)|(?://|#(?=\s|\Z))[^\n]*)",
    re.DOTALL | re.MULTILINE,
)
_CHECKED_OUT = frozenset({"verified", "moved"})


def gives_code(text: str | None) -> bool:
    """Whether ``text`` quotes code to write: a code span that holds more than comments."""

    return any(
        _COMMENT.sub("", _FENCE_INFO.sub("", match.group(1) or match.group(2))).strip()
        for match in _SPAN.finditer(text or "")
    )


def has_precedent(finding: ReviewFinding) -> bool:
    """Whether a ``precedent`` citation of ``finding`` was found in the reviewed revision."""

    return any(
        citation.precedent and citation.status in _CHECKED_OUT for citation in finding.evidence
    )


def _label(finding: ReviewFinding) -> ReviewFinding:
    if (
        not gives_code(finding.suggested_change)
        or has_precedent(finding)
        or UNBACKED_SUGGESTION_NOTE in finding.unverified
    ):
        return finding
    return finding.model_copy(
        update={"unverified": (*finding.unverified, UNBACKED_SUGGESTION_NOTE)}
    )


def label_unbacked_suggestions(result: ReviewResult) -> ReviewResult:
    """``result`` with the note on each reported finding whose suggested change quotes
    code without a precedent that checked out. Run it after ``check_citations`` and
    ``validate_review``, which set the citation statuses it reads."""

    return result.model_copy(
        update={"findings": tuple(_label(finding) for finding in result.findings)}
    )


__all__ = [
    "UNBACKED_SUGGESTION_NOTE",
    "gives_code",
    "has_precedent",
    "label_unbacked_suggestions",
]
