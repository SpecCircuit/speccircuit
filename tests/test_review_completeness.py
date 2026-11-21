"""A review that fell short says so instead of reading as clean."""

from __future__ import annotations

from speccircuit_core.events import EventType
from speccircuit_core.runtime import ReviewResult, RuntimeTools
from speccircuit_pr_review.completeness import gap_sentence, review_gaps
from test_pr_review import make_orchestrator


class _Graph:
    def get_file(self, run_id, path):
        return None


def _result(**data) -> ReviewResult:
    return ReviewResult.model_validate({"summary": "s", "confidence": 0.5, **data})


def test_a_review_with_every_verdict_and_nothing_cut_short_has_no_gaps() -> None:
    result = _result(file_verdicts=[{"path": "a.py", "verdict": "clean"}])

    gaps = review_gaps(
        required=["a.py"],
        result=result,
        failed_units=[],
        truncated_units=[],
        tools=[RuntimeTools("run", _Graph())],
        snapshot_output={"snapshot_coverage": {"head": {"changed_scope": {"truncated": False}}}},
    )

    assert gaps == []


def test_every_recorded_shortfall_is_a_gap() -> None:
    tools = RuntimeTools("run", _Graph())
    tools.truncated_searches = 2
    tools.refused_fetches = 1
    result = _result(
        file_verdicts=[
            {"path": "a.py", "verdict": "clean"},
            {"path": "b.py", "verdict": "not_reviewed"},
        ],
        findings=[
            {
                "category": "correctness",
                "severity": "low",
                "explanation": "e",
                "evidence": [{"path": "z.py", "line": 1, "quote": "z", "status": "unchecked"}],
            }
        ],
    )

    gaps = review_gaps(
        required=["a.py", "b.py", "c.py"],
        result=result,
        failed_units=["pkg/x"],
        truncated_units=["pkg/y"],
        tools=[tools],
        snapshot_output={"snapshot_coverage": {"head": {"provider_compare_truncated": True}}},
    )

    assert gaps == [
        {"code": "diff_truncated"},
        {"code": "review_unit_failed", "units": ["pkg/x"]},
        {"code": "files_not_reviewed", "count": 2, "paths": ["b.py", "c.py"]},
        {"code": "refutation_truncated", "units": ["pkg/y"]},
        {"code": "citations_unchecked", "count": 1},
        {"code": "search_truncated", "count": 2},
        {"code": "fetch_limit_reached", "count": 1},
    ]
    assert gap_sentence(gaps[:2]) == "review incomplete (diff_truncated, review_unit_failed)"


def test_tools_count_refused_fetches() -> None:
    tools = RuntimeTools(
        "run", _Graph(), fetch_file=lambda path: "x\n", max_fetched_files=1
    )

    tools.execute("get_file", {"path": "one.py"})
    tools.execute("get_file", {"path": "two.py"})

    assert tools.refused_fetches == 1


def test_a_review_without_verdicts_is_partial_and_the_run_says_so(tmp_path) -> None:
    orchestrator, vcs, _llm, _knowledge, events, _graph, _artifacts = make_orchestrator(
        tmp_path / "review.sqlite"
    )

    assert orchestrator.start(vcs.metadata.url, run_id="gappy").status == "completed"

    outputs = {
        event.payload.get("name"): event.payload.get("output")
        for event in events.read("gappy")
        if event.type == EventType.STEP_COMPLETED
    }
    review = outputs["Code review"]
    assert review["status"] == "partial" and review["complete"] is False
    assert review["gaps"] == [
        {"code": "files_not_reviewed", "count": 1, "paths": ["src/service.py"]}
    ]
    assert outputs["Complete"]["review_complete"] is False
    assert "review incomplete (files_not_reviewed)" in outputs["Complete"]["summary"]
