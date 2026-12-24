"""A finding's short summary, its cited code, and its reproduction recipe."""

from __future__ import annotations

import json

from speccircuit_core.events import EventType
from speccircuit_core.models import LLMContent, LLMTurn, LLMUsage
from speccircuit_core.runtime import Citation, ReviewFinding, ReviewResult
from speccircuit_pr_review.citations import RUN_CLAIM_NOTE, check_citations, locate
from test_pr_review import ScriptedLlm, make_orchestrator, scripted_turns

STORY_SHOT = "\n".join(
    [
        "const chrome = requireChrome();",
        "",
        "const out = path.resolve(values.out);",
        "const fence = process.env.FIGMA_PAGE_GEN_FENCE;",
        "",
        "if (!/^http:\\/\\/(localhost|127\\.0\\.0\\.1):\\d+\\/?$/.test(values.url)) {",
        "  console.error(`--url must be a local Storybook, got ${values.url}`);",
    ]
)
LOCALHOST_CHECK = "if (!/^http:\\/\\/(localhost|127\\.0\\.0\\.1):\\d+\\/?$/.test(values.url)) {"


def _finding(**overrides) -> ReviewFinding:
    data = {
        "category": "security",
        "severity": "high",
        "explanation": "Why: the sibling storyShot.ts:5 accepts only localhost.",
        **overrides,
    }
    return ReviewFinding.model_validate(data)


def _result(*findings: ReviewFinding) -> ReviewResult:
    return ReviewResult(findings=findings, summary="s", confidence=0.5)


def _read(files: dict[str, str]):
    calls: list[str] = []

    def read(path: str) -> str | None:
        calls.append(path)
        return files.get(path)

    return read, calls


def test_summary_and_reproduction_are_optional_and_normalized() -> None:
    plain = _finding()
    assert plain.summary is None and plain.reproduction is None and plain.evidence == ()

    shaped = _finding(
        short="  takes any --url\n and   any --script-file ",
        repro="x" * 3_000,
        citations=[
            {"file": "./a.ts", "line": 3, "code": "\n  const x = 1;\n  const y = 2;"},
            {"path": "a.ts", "line": 0, "quote": "bad line number"},
        ],
    )
    assert shaped.summary == "takes any --url and any --script-file"
    assert len(shaped.reproduction) == 2_000
    # The malformed citation is dropped rather than failing the whole review.
    assert [(item.path, item.line, item.quote) for item in shaped.evidence] == [
        ("a.ts", 3, "const x = 1;")
    ]
    assert len(_finding(summary="w " * 600).summary) == 800


def test_locate_prefers_the_cited_line_then_the_nearest_match() -> None:
    text = "a\nneedle\nb\nneedle\n"
    assert locate(text, 4, "needle") == 4
    assert locate(text, 3, "needle") == 2
    assert locate(text, 1, "  needle ") == 2
    assert locate(text, 1, "absent") is None


def test_an_off_by_one_citation_is_corrected_in_the_evidence_and_the_text() -> None:
    finding = _finding(
        summary="Copy the check at storyShot.ts:5.",
        suggested_change="Reuse scripts/storybook/storyShot.ts:5 verbatim.",
        evidence=[{"path": "scripts/storybook/storyShot.ts", "line": 5, "quote": LOCALHOST_CHECK}],
    )
    read, _calls = _read({"scripts/storybook/storyShot.ts": STORY_SHOT})

    checked = check_citations(_result(finding), read).findings[0]

    citation = checked.evidence[0]
    assert (citation.status, citation.line, citation.cited_line) == ("moved", 6, 5)
    assert checked.summary == "Copy the check at storyShot.ts:6."
    assert checked.explanation == "Why: the sibling storyShot.ts:6 accepts only localhost."
    assert checked.suggested_change == "Reuse scripts/storybook/storyShot.ts:6 verbatim."


def test_a_quote_the_file_lacks_is_marked_not_found_and_the_text_is_kept() -> None:
    finding = _finding(
        evidence=[
            {
                "path": "scripts/storybook/storyShot.ts",
                "line": 5,
                "quote": "/^http:\\/\\/localhost:\\d+\\/iframe\\.html\\?/",
            },
            {"path": "scripts/storybook/storyShot.ts", "line": 7, "quote": "console.error("},
            {"path": "missing.ts", "line": 1, "quote": "x"},
        ]
    )
    read, calls = _read({"scripts/storybook/storyShot.ts": STORY_SHOT})

    checked = check_citations(_result(finding), read).findings[0]

    assert [item.status for item in checked.evidence] == ["not_found", "verified", "not_found"]
    assert checked.explanation == finding.explanation
    assert calls == ["scripts/storybook/storyShot.ts", "missing.ts"]


def test_a_claimed_run_without_evidence_is_flagged_not_trusted() -> None:
    ran = _finding(summary="I ran a headless session and it loaded example.com.")
    recipe = _finding(reproduction="figmaCapture --script-file /etc/hosts prints a SyntaxError")
    read, _calls = _read({})

    flagged, clean = check_citations(_result(ran, recipe), read).findings

    assert flagged.unverified == (RUN_CLAIM_NOTE,)
    assert clean.unverified == ()


def test_citations_past_the_fetch_cap_stay_unchecked() -> None:
    def cites(paths: range) -> ReviewFinding:
        return _finding(evidence=[{"path": f"f{i}.ts", "line": 1, "quote": "x"} for i in paths])

    findings = [cites(range(12)), cites(range(12, 24))]
    read, calls = _read({f"f{index}.ts": "x\n" for index in range(24)})

    checked = check_citations(_result(*findings), read).findings

    statuses = [item.status for finding in checked for item in finding.evidence]
    assert statuses == ["verified"] * 20 + ["unchecked"] * 4
    assert len(calls) == 20


def test_review_step_records_checked_citations(tmp_path) -> None:
    tool_turn, _final = scripted_turns()
    result = {
        "findings": [
            {
                "category": "correctness",
                "severity": "high",
                "file": "src/service.py",
                "lines": [4, 4],
                "summary": "run() now returns calculate(value) (service.py:3).",
                "explanation": "Why: service.py:3 delegates to the helper.",
                "evidence": [
                    {"path": "src/service.py", "line": 3, "quote": "return calculate(value)"}
                ],
                "confidence": 0.9,
            }
        ],
        "summary": "One finding.",
        "confidence": 0.8,
    }
    final_turn = LLMTurn(
        content=(LLMContent(type="text", text=json.dumps(result)),),
        stop_reason="end_turn",
        usage=LLMUsage(tokens_in=30, tokens_out=12, cost=0.03),
    )
    orchestrator, _vcs, _llm, _knowledge, events, _graph, _artifacts = make_orchestrator(
        tmp_path / "review.sqlite", llm=ScriptedLlm([tool_turn, final_turn])
    )

    assert orchestrator.start(_vcs.metadata.url, run_id="cites").status == "completed"

    recorded = next(
        event.payload
        for event in events.read("cites")
        if event.type == EventType.REVIEW_RESULT
    )["findings"][0]
    assert recorded["evidence"] == [
        {
            "path": "src/service.py",
            "line": 4,
            "quote": "return calculate(value)",
            "status": "moved",
            "cited_line": 3,
            "precedent": False,
        }
    ]
    assert recorded["summary"] == "run() now returns calculate(value) (service.py:4)."
    assert recorded["explanation"] == "Why: service.py:4 delegates to the helper."


def test_a_citation_is_a_precedent_only_when_the_reviewer_marks_it() -> None:
    plain = Citation.model_validate({"path": "a.py", "line": 1, "quote": "x"})
    marked = Citation.model_validate({"path": "a.py", "line": 1, "quote": "x", "precedent": True})

    assert plain.precedent is False
    assert marked.precedent is True
    assert marked.model_dump(mode="json")["precedent"] is True
