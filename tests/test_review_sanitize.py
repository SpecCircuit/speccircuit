"""Model-written finding text cannot mention people or load outside URLs."""

from __future__ import annotations

import json

from speccircuit_core.events import EventType
from speccircuit_core.models import LLMContent, LLMTurn, LLMUsage
from speccircuit_core.runtime import ReviewResult
from speccircuit_pr_review.flow import TRUST_BOUNDARY
from speccircuit_pr_review.sanitize import (
    WORD_JOINER,
    pull_request_host,
    sanitize_result,
    sanitize_text,
)
from test_pr_review import ScriptedLlm, make_orchestrator, scripted_turns

WJ = WORD_JOINER


def test_mentions_are_broken_outside_code_only() -> None:
    text = 'Ask @alice or @"Bob Smith"; `@ts-expect-error` and\n```\n@property\n```'

    assert sanitize_text(text) == (
        f'Ask @{WJ}alice or @{WJ}"Bob Smith"; `@ts-expect-error` and\n```\n@property\n```'
    )


def test_outside_links_and_every_image_are_neutralized() -> None:
    text = (
        "[ok](https://git.example.test/pr/1) [bad](https://evil.test/x) "
        "![pixel](https://git.example.test/a.png) [js](javascript:alert(1)) "
        '<img src="https://evil.test/p.png">'
    )

    assert sanitize_text(text, ["git.example.test"]) == (
        f"[ok](https://git.example.test/pr/1) [bad]{WJ}(https://evil.test/x) "
        f"![pixel]{WJ}(https://git.example.test/a.png) [js]{WJ}(javascript:alert(1)) "
        f'<{WJ}img src="https://evil.test/p.png">'
    )


def test_sanitizing_twice_changes_nothing_more() -> None:
    text = "@carol [x](https://evil.test) <a href=x>"
    once = sanitize_text(text)

    assert sanitize_text(once) == once


def test_result_sanitizes_prose_but_keeps_checked_quotes() -> None:
    result = ReviewResult.model_validate(
        {
            "summary": "cc @lead",
            "confidence": 0.5,
            "file_verdicts": [{"path": "a.ts", "verdict": "clean", "note": "ping @x"}],
            "findings": [
                {
                    "category": "correctness",
                    "severity": "low",
                    "summary": "tell @owner",
                    "explanation": "see ![i](https://evil.test/i.png)",
                    "suggested_change": "use `@scope/pkg` and ask @owner",
                    "unverified": ["ask @owner"],
                    "evidence": [{"path": "a.ts", "line": 1, "quote": "@Component()"}],
                }
            ],
        }
    )

    clean = sanitize_result(result)
    finding = clean.findings[0]

    assert clean.summary == f"cc @{WJ}lead"
    assert clean.file_verdicts[0].note == f"ping @{WJ}x"
    assert finding.summary == f"tell @{WJ}owner"
    assert finding.explanation == f"see ![i]{WJ}(https://evil.test/i.png)"
    assert finding.suggested_change == f"use `@scope/pkg` and ask @{WJ}owner"
    assert finding.unverified == (f"ask @{WJ}owner",)
    assert finding.evidence[0].quote == "@Component()"


def test_pull_request_host() -> None:
    assert pull_request_host(" https://Git.Example.test/p/1 ") == "git.example.test"
    assert pull_request_host("not a url") is None


def test_review_step_states_the_trust_boundary_and_records_sanitized_text(tmp_path) -> None:
    tool_turn, _final = scripted_turns()
    result = {
        "findings": [
            {
                "category": "correctness",
                "severity": "high",
                "file": "src/service.py",
                "lines": [4, 4],
                "summary": "Ping @admin, see [docs](https://evil.test/d).",
                "explanation": "The new helper changes the returned value.",
            }
        ],
        "summary": "One finding, @everyone.",
        "confidence": 0.8,
    }
    final_turn = LLMTurn(
        content=(LLMContent(type="text", text=json.dumps(result)),),
        stop_reason="end_turn",
        usage=LLMUsage(tokens_in=30, tokens_out=12, cost=0.03),
    )
    llm = ScriptedLlm([tool_turn, final_turn])
    orchestrator, vcs, _llm, _knowledge, events, _graph, _artifacts = make_orchestrator(
        tmp_path / "review.sqlite", llm=llm
    )

    assert orchestrator.start(vcs.metadata.url, run_id="clean").status == "completed"

    review_requests = [request for request in llm.requests if request.tools]
    assert review_requests and review_requests[0].system.startswith(TRUST_BOUNDARY)
    recorded = next(
        event.payload for event in events.read("clean") if event.type == EventType.REVIEW_RESULT
    )
    assert recorded["summary"] == f"One finding, @{WJ}everyone."
    assert recorded["findings"][0]["summary"] == (
        f"Ping @{WJ}admin, see [docs]{WJ}(https://evil.test/d)."
    )
