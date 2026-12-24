"""A suggested change is labeled when no existing line of the repository backs it."""

from __future__ import annotations

import json

import pytest

from speccircuit_core.events import EventType
from speccircuit_core.models import LLMContent, LLMTurn, LLMUsage
from speccircuit_core.runtime import ReviewFinding, ReviewResult, WithheldFinding
from speccircuit_pr_review.suggestions import (
    UNBACKED_SUGGESTION_NOTE,
    gives_code,
    has_precedent,
    label_unbacked_suggestions,
)
from test_pr_review import ScriptedLlm, make_orchestrator, scripted_turns

SUGGESTION = "Replace `timeout=None` with `timeout=DEFAULT_TIMEOUT`."


def _finding(**overrides) -> ReviewFinding:
    data = {
        "category": "correctness",
        "severity": "medium",
        "explanation": "What breaks: the request never times out.",
        **overrides,
    }
    return ReviewFinding.model_validate(data)


def _precedent(status: str, *, precedent: bool = True) -> dict[str, object]:
    return {
        "path": "src/client.py",
        "line": 12,
        "quote": "timeout=DEFAULT_TIMEOUT",
        "status": status,
        "precedent": precedent,
    }


def _labeled(*findings: ReviewFinding) -> tuple[ReviewFinding, ...]:
    result = ReviewResult(findings=findings, summary="s", confidence=0.5)
    return label_unbacked_suggestions(result).findings


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (SUGGESTION, True),
        ("Use the shared helper:\n```py\nreturn calculate(value)\n```", True),
        ("Delete the second assertion; the first already pins the value.", False),
        ("Replace the comment with `/* Keeps the header above the list */`.", False),
        ("Shorten the note to one line, e.g. `// Retries stop after the third failure`.", False),
        ("Drop the note above it, `# kept for the old importer`, and nothing else.", False),
        ("Say why:\n```py\n# Retries stop after the third failure.\n```", False),
        ("Say why:\n```ts\n/*\n * Kept for the old importer.\n */\n```", False),
        ("Use:\n```\n// Bounded, see config\nfetch(url, options)\n```", True),
        ("Match `src/**/*.ts` instead.", True),
        (None, False),
    ],
)
def test_gives_code_is_a_code_span_that_holds_more_than_comments(text, expected) -> None:
    assert gives_code(text) is expected


def test_a_code_suggestion_with_no_precedent_is_labeled_once() -> None:
    bare = _finding(suggested_change=SUGGESTION, unverified=["Whether callers retry."])

    (labeled,) = _labeled(bare)
    (again,) = _labeled(labeled)

    assert labeled.unverified == ("Whether callers retry.", UNBACKED_SUGGESTION_NOTE)
    assert labeled.suggested_change == SUGGESTION
    assert again.unverified == labeled.unverified


@pytest.mark.parametrize("status", ["verified", "moved"])
def test_a_precedent_found_in_the_reviewed_revision_backs_the_suggestion(status) -> None:
    backed = _finding(suggested_change=SUGGESTION, evidence=[_precedent(status)])

    assert has_precedent(backed)
    assert _labeled(backed)[0].unverified == ()


@pytest.mark.parametrize("status", ["not_found", "undelivered", "unchecked"])
def test_a_precedent_that_did_not_check_out_backs_nothing(status) -> None:
    claimed = _finding(suggested_change=SUGGESTION, evidence=[_precedent(status)])

    assert not has_precedent(claimed)
    assert _labeled(claimed)[0].unverified == (UNBACKED_SUGGESTION_NOTE,)


def test_a_verified_citation_that_is_not_marked_is_not_a_precedent() -> None:
    cited = _finding(
        suggested_change=SUGGESTION, evidence=[_precedent("verified", precedent=False)]
    )

    assert _labeled(cited)[0].unverified == (UNBACKED_SUGGESTION_NOTE,)


def test_suggestions_without_code_and_withheld_findings_are_left_alone() -> None:
    question = _finding(suggested_question="Is the timeout meant to be unbounded?")
    prose = _finding(suggested_change="Delete the second test; the first already covers it.")
    held = WithheldFinding(reason="unanchored", finding=_finding(suggested_change=SUGGESTION))
    result = ReviewResult(
        findings=(question, prose), withheld=(held,), summary="s", confidence=0.5
    )

    labeled = label_unbacked_suggestions(result)

    assert labeled.findings == (question, prose)
    assert labeled.withheld == (held,)


def test_review_step_labels_the_suggestion_that_cites_no_precedent(tmp_path) -> None:
    tool_turn, _final = scripted_turns()
    change = "Replace `return value` with `return calculate(value)`."
    base = {
        "category": "correctness",
        "severity": "high",
        "file": "src/service.py",
        "lines": [4, 4],
        "explanation": "Why: run() has to delegate to the helper.",
        "suggested_change": change,
        "confidence": 0.9,
    }
    precedent = {
        "path": "src/service.py",
        "line": 4,
        "quote": "return calculate(value)",
        "precedent": True,
    }
    result = {
        "findings": [{**base, "evidence": [precedent]}, base],
        "summary": "Two findings.",
        "confidence": 0.8,
    }
    final_turn = LLMTurn(
        content=(LLMContent(type="text", text=json.dumps(result)),),
        stop_reason="end_turn",
        usage=LLMUsage(tokens_in=30, tokens_out=12, cost=0.03),
    )
    orchestrator, vcs, _llm, _knowledge, events, _graph, _artifacts = make_orchestrator(
        tmp_path / "review.sqlite", llm=ScriptedLlm([tool_turn, final_turn])
    )

    assert orchestrator.start(vcs.metadata.url, run_id="precedent").status == "completed"

    backed, bare = next(
        event.payload
        for event in events.read("precedent")
        if event.type == EventType.REVIEW_RESULT
    )["findings"]
    assert backed["evidence"] == [{**precedent, "status": "verified", "cited_line": None}]
    assert backed["unverified"] == []
    assert bare["suggested_change"] == change
    assert bare["unverified"] == [UNBACKED_SUGGESTION_NOTE]
