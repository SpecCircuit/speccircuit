"""Product code, not the reviewer, decides which findings a review reports."""

from __future__ import annotations

import json

from speccircuit_core.events import EventType
from speccircuit_core.models import LLMContent, LLMTurn, LLMUsage, ToolUse
from speccircuit_core.runtime import ReviewFinding, ReviewResult, RuntimeTools
from speccircuit_pr_review.profiles import ReviewProfile
from speccircuit_pr_review.validation import finding_anchor, validate_review, validation_summary
from test_pr_review import ScriptedLlm, make_orchestrator

DIFF = (
    "diff --git a/src/a.py b/src/a.py\n"
    "--- a/src/a.py\n"
    "+++ b/src/a.py\n"
    "@@ -10,3 +10,4 @@\n"
    " keep = 1\n"
    "+added = 2\n"
    " keep = 3\n"
    " keep = 4\n"
    "diff --git a/src/gone.py b/src/gone.py\n"
    "--- a/src/gone.py\n"
    "+++ /dev/null\n"
    "@@ -1,2 +0,0 @@\n"
    "-x = 1\n"
    "-y = 2\n"
)


def _finding(**overrides) -> ReviewFinding:
    return ReviewFinding.model_validate(
        {"category": "correctness", "severity": "high", "explanation": "e", **overrides}
    )


def _validate(*findings: ReviewFinding, delivered=None, **flags) -> ReviewResult:
    result = ReviewResult(findings=findings, summary="s", confidence=0.5)
    return validate_review(result, diff_text=DIFF, delivered=delivered or {}, **flags)


def test_anchor_comes_from_the_anchor_then_the_location() -> None:
    assert finding_anchor(_finding(anchor="./src/a.py:11")) == ("src/a.py", 11)
    assert finding_anchor(_finding(anchor="src/a.py:11-12")) == ("src/a.py", 11)
    assert finding_anchor(_finding(file="src/a.py", lines=[12, 13])) == ("src/a.py", 12)
    assert finding_anchor(_finding()) is None


def test_findings_off_the_diff_are_withheld_as_unanchored() -> None:
    on_hunk = _finding(anchor="src/a.py:13")
    deleted_file = _finding(anchor="src/gone.py:40")
    outside = _finding(anchor="src/a.py:30")
    unchanged_file = _finding(anchor="src/other.py:11")
    nowhere = _finding()

    result = _validate(on_hunk, deleted_file, outside, unchanged_file, nowhere)

    assert result.findings == (on_hunk, deleted_file)
    assert [(item.reason, item.finding) for item in result.withheld] == [
        ("unanchored", outside),
        ("unanchored", unchanged_file),
        ("unanchored", nowhere),
    ]


def test_quotes_the_reviewer_never_received_are_undelivered() -> None:
    finding = _finding(
        anchor="src/a.py:11",
        evidence=[
            {"path": "src/a.py", "line": 11, "quote": "added = 2", "status": "verified"},
            {"path": "src/b.py", "line": 5, "quote": "other()", "status": "moved"},
            {"path": "src/c.py", "line": 2, "quote": "never", "status": "not_found"},
        ],
    )

    result = _validate(finding, delivered={"src/a.py": [(10, 13)], "src/b.py": [(1, 4)]})

    statuses = [citation.status for citation in result.findings[0].evidence]
    assert statuses == ["verified", "undelivered", "not_found"]


def test_findings_whose_every_citation_failed_are_unsupported() -> None:
    unsupported = _finding(
        anchor="src/a.py:11",
        evidence=[
            {"path": "src/a.py", "line": 11, "quote": "added = 2", "status": "verified"},
            {"path": "src/z.py", "line": 1, "quote": "z", "status": "not_found"},
        ],
    )
    uncited = _finding(anchor="src/a.py:11")
    unchecked = _finding(
        anchor="src/a.py:11",
        evidence=[{"path": "src/y.py", "line": 1, "quote": "y", "status": "unchecked"}],
    )

    result = _validate(unsupported, uncited, unchecked)

    assert [item.reason for item in result.withheld] == ["unsupported"]
    assert result.findings == (uncited, unchecked)
    assert validation_summary(result) == {
        "reported": 2,
        "withheld": {"unsupported": 1},
        "citations": {"not_found": 1, "unchecked": 1, "undelivered": 1},
    }


def test_profile_flags_keep_failing_findings_reported() -> None:
    outside = _finding(anchor="src/a.py:30")

    result = _validate(outside, withhold_unanchored=False, withhold_unsupported=False)

    assert result.findings == (outside,) and result.withheld == ()


def test_the_model_cannot_supply_its_own_withheld_list() -> None:
    supplied = ReviewResult.model_validate(
        {
            "summary": "s",
            "confidence": 0.5,
            "withheld": [{"reason": "unanchored", "finding": _finding().model_dump()}],
        }
    )

    assert validate_review(supplied, diff_text=DIFF, delivered={}).withheld == ()


def test_tools_record_the_lines_they_return(tmp_path) -> None:
    class Graph:
        def get_file(self, run_id, path):
            return "\n".join(f"line {number}" for number in range(1, 51))

    tools = RuntimeTools("run", Graph(), DIFF, max_read_chars=70)

    tools.execute("get_file", {"path": "src/a.py", "start_line": 5})
    tools.execute("get_diff_hunk", {"path": "src/a.py", "hunk_index": 0})

    first = tools.delivered["src/a.py"]
    assert first[0][0] == 5 and first[0][1] < 50
    assert first[1] == (10, 13)


def test_profile_round_trips_withhold_flags_and_keeps_old_hashes() -> None:
    default = ReviewProfile()
    data = default.to_json()

    assert "withhold_unanchored" not in data["reporting"]
    data["reporting"]["withhold_unanchored"] = False
    assert ReviewProfile.from_json(data).reporting.withhold_unanchored is False


def test_review_step_withholds_and_reports_validation(tmp_path) -> None:
    read = LLMTurn(
        content=(
            LLMContent(
                type="tool_use",
                tool_use=ToolUse(
                    id="read",
                    name="get_file",
                    input={"path": "src/service.py", "start_line": 4, "end_line": 4},
                ),
            ),
        ),
        stop_reason="tool_use",
        usage=LLMUsage(tokens_in=20, tokens_out=4),
    )
    result = {
        "findings": [
            {
                "category": "correctness",
                "severity": "high",
                "anchor": "src/service.py:4",
                "explanation": "kept",
                "evidence": [
                    {"path": "src/service.py", "line": 4, "quote": "return calculate(value)"}
                ],
            },
            {
                "category": "correctness",
                "severity": "high",
                "anchor": "src/helper.py:4",
                "explanation": "context file, not the change",
            },
            {
                "category": "correctness",
                "severity": "high",
                "anchor": "src/service.py:4",
                "explanation": "cited from memory",
                "evidence": [
                    {"path": "src/service.py", "line": 1, "quote": "from .helper import calculate"}
                ],
            },
        ],
        "summary": "Three.",
        "confidence": 0.8,
    }
    final = LLMTurn(
        content=(LLMContent(type="text", text=json.dumps(result)),),
        stop_reason="end_turn",
        usage=LLMUsage(tokens_in=30, tokens_out=12),
    )
    orchestrator, vcs, _llm, _knowledge, events, _graph, _artifacts = make_orchestrator(
        tmp_path / "review.sqlite", llm=ScriptedLlm([read, final])
    )

    assert orchestrator.start(vcs.metadata.url, run_id="validated").status == "completed"

    recorded = next(
        event.payload for event in events.read("validated") if event.type == EventType.REVIEW_RESULT
    )
    assert [finding["explanation"] for finding in recorded["findings"]] == ["kept"]
    assert [(item["reason"], item["finding"]["explanation"]) for item in recorded["withheld"]] == [
        ("unanchored", "context file, not the change"),
        ("unsupported", "cited from memory"),
    ]
    output = next(
        event.payload["output"]
        for event in events.read("validated")
        if event.type == EventType.STEP_COMPLETED and event.payload.get("name") == "Code review"
    )
    assert output["validation"] == {
        "reported": 1,
        "withheld": {"unanchored": 1, "unsupported": 1},
        "citations": {"undelivered": 1, "verified": 1},
    }
