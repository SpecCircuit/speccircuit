"""Large changes are reviewed in bounded units, and every scoped file needs a verdict."""

from __future__ import annotations

import json
from dataclasses import replace

from speccircuit_core.events import EventType, Recorder, SQLiteEventStore
from speccircuit_core.models import ChangedFile, LLMContent, LLMTurn, LLMUsage, PRDiff
from speccircuit_core.ports import TransientProviderError
from speccircuit_core.runtime import AgentRuntime, FileVerdict, ReviewFinding, ReviewResult
from speccircuit_pr_review.partition import (
    ReviewUnit,
    coverage_output,
    is_focus_path,
    merge_review_results,
    plan_review_units,
    unit_max_turns,
    unit_scope_prompt,
    unit_tool_budget,
)
from support.db import scratch_url
from test_pr_review import ScriptedLlm, make_orchestrator
from test_runtime import context  # noqa: F401  (pytest fixture)


def _added(path: str, lines: int) -> str:
    body = "".join(f"+line {index}\n" for index in range(lines))
    return (
        f"diff --git a/{path} b/{path}\n--- /dev/null\n+++ b/{path}\n"
        f"@@ -0,0 +1,{lines} @@\n{body}"
    )


def _plan(diff: str, paths: list[str], **kwargs) -> tuple[ReviewUnit, ...]:
    options = {"max_unit_lines": 100, "max_units": 8, "strong_min_lines": None}
    options.update(kwargs)
    return plan_review_units(diff, paths, **options)


def test_focus_excludes_tests_stories_generated_and_translations() -> None:
    assert is_focus_path("components/Filter/Filter.tsx")
    assert is_focus_path("components/Filter/Filter.css")
    assert is_focus_path("components/Filter/Filter.en.ts")
    assert not is_focus_path("components/Filter/Filter.test.tsx")
    assert not is_focus_path("components/Filter/Filter.Text.stories.tsx")
    assert not is_focus_path("components/Filter/Filter.de.ts")
    assert not is_focus_path("components/Filter/Filter.zh-Hans.ts")
    assert not is_focus_path("apps/Asgard/sharedProviders.generated.ts")
    assert not is_focus_path("types/ambient/global.d.ts")
    assert not is_focus_path("pnpm-lock.yaml")


def test_a_change_that_fits_one_unit_is_never_split() -> None:
    paths = ["apps/Events/List.tsx", "components/Radio/Radio.tsx"]
    diff = _added(paths[0], 30) + _added(paths[1], 30)

    units = _plan(diff, paths)

    assert [unit.label for unit in units] == ["all changes"]
    assert units[0].files == tuple(paths)


def test_large_changes_split_by_package_and_oversized_files_stand_alone() -> None:
    paths = [
        "apps/Events/List.tsx",
        "apps/Events/List.test.tsx",
        "components/Filter/Filter.tsx",
        "components/Filter/Text.tsx",
        "components/Filter/Select.tsx",
    ]
    diff = (
        _added(paths[0], 60)
        + _added(paths[1], 40)
        + _added(paths[2], 250)
        + _added(paths[3], 50)
        + _added(paths[4], 40)
    )

    units = _plan(diff, paths, strong_min_lines=200)

    assert [(unit.label, unit.files, unit.strong) for unit in units] == [
        ("apps/Events", ("apps/Events/List.tsx",), False),
        ("components/Filter (1/2)", ("components/Filter/Filter.tsx",), True),
        (
            "components/Filter (2/2)",
            ("components/Filter/Select.tsx", "components/Filter/Text.tsx"),
            False,
        ),
    ]
    assert units[0].related == ("apps/Events/List.test.tsx",)
    assert units[1].changed_lines == 250


def test_unit_count_is_bounded_by_merging_the_smallest() -> None:
    paths = [f"pkg{index}/src/file.ts" for index in range(4)]
    diff = "".join(_added(path, 60 + index) for index, path in enumerate(paths))

    units = _plan(diff, paths, max_units=3)

    assert len(units) == 3
    assert units[0].label == "pkg0/src + pkg1/src"
    assert units[0].files == ("pkg0/src/file.ts", "pkg1/src/file.ts")


def _result(*verdicts: tuple[str, str], findings: int = 1, confidence: float = 0.8):
    return ReviewResult(
        findings=tuple(
            ReviewFinding(
                category="correctness",
                severity="medium",
                anchor=f"a.ts:{index}",
                explanation="x",
                confidence=0.7,
            )
            for index in range(findings)
        ),
        summary="checked",
        confidence=confidence,
        file_verdicts=tuple(FileVerdict(path=p, verdict=v) for p, v in verdicts),
    )


def test_scope_prompt_lets_a_unit_report_defects_in_its_related_tests() -> None:
    with_tests = ReviewUnit(
        label="web", files=("web/api.ts",), related=("web/api.test.ts",), changed_lines=12
    )
    alone = replace(with_tests, related=())

    prompt = unit_scope_prompt(with_tests, 1, 1)
    assert "- web/api.test.ts" in prompt
    assert "anchored to that test's changed line" in prompt
    assert "Anchor every other finding to a changed line in your scope" in prompt
    assert "Anchor every finding to a changed line in your scope" in unit_scope_prompt(
        alone, 1, 1
    )


def test_merge_dedupes_findings_and_marks_failed_units_not_reviewed() -> None:
    units = (
        ReviewUnit("one", ("a.ts",), (), 10),
        ReviewUnit("two", ("b.ts",), (), 10),
        ReviewUnit("three", ("c.ts", "d.ts"), (), 10),
    )
    merged = merge_review_results(
        units,
        [
            _result(("a.ts", "findings"), findings=1, confidence=0.9),
            None,
            _result(("c.ts", "clean"), findings=1, confidence=0.6),
        ],
    )

    assert len(merged.findings) == 1  # identical anchor/category/explanation
    assert merged.confidence == 0.6
    assert {item.path: item.verdict for item in merged.file_verdicts} == {
        "a.ts": "findings",
        "b.ts": "not_reviewed",
        "c.ts": "clean",
        "d.ts": "not_reviewed",
    }
    assert "[two] review failed" in merged.summary
    assert coverage_output(["a.ts", "b.ts", "c.ts", "d.ts"], merged) == {
        "required_files": 4,
        "reviewed_files": 2,
        "not_reviewed": ["b.ts", "d.ts"],
    }


def _text_turn(value: dict) -> LLMTurn:
    return LLMTurn(
        content=(LLMContent(type="text", text=json.dumps(value)),),
        stop_reason="end_turn",
        usage=LLMUsage(tokens_in=5, tokens_out=5, cost=0.0),
    )


def _review(*verdicts: tuple[str, str], summary: str = "ok") -> dict:
    return {
        "findings": [],
        "summary": summary,
        "confidence": 0.7,
        "file_verdicts": [{"path": p, "verdict": v, "note": "read"} for p, v in verdicts],
    }


def test_runtime_pushes_back_until_every_required_file_has_a_verdict(context) -> None:  # noqa: F811
    events = SQLiteEventStore(scratch_url())
    provider = ScriptedLlm(
        [
            _text_turn(_review(("a.ts", "clean"), ("b.ts", "not_reviewed"))),
            _text_turn(_review(("a.ts", "clean"), ("b.ts", "findings"), summary="both")),
        ]
    )
    runtime = AgentRuntime(
        provider, Recorder(events, "run-1", "runtime"), max_turns=4, tool_budget=4
    )

    result = runtime.review("sys", "prompt", context, None, required_files=("a.ts", "b.ts"))

    assert result.summary == "both"
    pushback = provider.requests[1].messages[-1].content[-1].text or ""
    assert "b.ts" in pushback and "a.ts" not in pushback
    assert [e.type for e in events.read("run-1")].count("review_coverage_pushback") == 1


def test_runtime_coverage_gate_gives_up_after_its_retries(context) -> None:  # noqa: F811
    events = SQLiteEventStore(scratch_url())
    incomplete = _text_turn(_review(("a.ts", "clean")))
    provider = ScriptedLlm([incomplete, incomplete, incomplete])
    runtime = AgentRuntime(
        provider,
        Recorder(events, "run-1", "runtime"),
        max_turns=4,
        tool_budget=4,
        max_gate_retries=2,
    )

    result = runtime.review("sys", "prompt", context, None, required_files=("a.ts", "b.ts"))

    assert result.verdict_paths() == {"a.ts"}
    assert len(provider.requests) == 3


def test_flow_splits_a_large_change_routes_big_units_and_records_one_result(tmp_path) -> None:
    unit_one = _review(("src/service.py", "clean"))
    unit_one["findings"] = [
        {
            "category": "correctness",
            "severity": "low",
            "anchor": "src/service.py:4",
            "explanation": "unit one",
            "confidence": 0.6,
        }
    ]
    unit_two = _review(("web/view.tsx", "findings"))
    unit_two["findings"] = [
        {
            "category": "correctness",
            "severity": "high",
            "anchor": "web/view.tsx:3",
            "explanation": "unit two",
            "confidence": 0.8,
        }
    ]
    llm = ScriptedLlm([_text_turn(unit_one), _text_turn(unit_two)])
    orchestrator, vcs, llm, _knowledge, events, _graph, _artifacts = make_orchestrator(
        tmp_path / "review.sqlite", llm=llm
    )
    orchestrator.config = replace(
        orchestrator.config,
        max_unit_changed_lines=50,
        strong_model="strong-fixture",
        strong_unit_min_changed_lines=60,
        require_file_verdicts=True,
    )
    view = "".join(f"export const v{index} = {index};\n" for index in range(70))
    vcs.files["web/view.tsx"] = view
    vcs.diff = PRDiff(
        text=vcs.diff.text + _added("web/view.tsx", 70),
        files=(*vcs.diff.files, ChangedFile(path="web/view.tsx", status="added")),
    )

    result = orchestrator.start(vcs.metadata.url, run_id="split")

    assert result.status == "completed"
    review_requests = [
        request for request in llm.requests if request.metadata.get("skill") == "correctness"
    ]
    assert [request.model for request in review_requests] == ["fixture-model", "strong-fixture"]
    assert "Review unit 1 of 2: src" in review_requests[0].messages[0].content[0].text
    assert "- web/view.tsx" in review_requests[1].messages[0].content[0].text
    # Each unit is told what the others cover.
    assert "- web: web/view.tsx" in review_requests[0].messages[0].content[0].text
    assert "- src: src/service.py" in review_requests[1].messages[0].content[0].text
    recorded = list(events.read("split"))
    results = [event for event in recorded if event.type == EventType.REVIEW_RESULT]
    assert len(results) == 1
    assert [f["explanation"] for f in results[0].payload["findings"]] == ["unit one", "unit two"]
    assert [event.type for event in recorded].count("review_unit_result") == 2
    output = next(
        event.payload["output"]
        for event in recorded
        if event.type == EventType.STEP_COMPLETED and event.payload.get("name") == "Code review"
    )
    assert [unit["model"] for unit in output["review_units"]] == [
        "fixture-model",
        "strong-fixture",
    ]
    assert output["file_coverage"] == {
        "required_files": 2,
        "reviewed_files": 2,
        "not_reviewed": [],
    }


def test_unit_budget_scales_with_files_and_lines_under_the_ceiling() -> None:
    small = ReviewUnit(label="a", files=("a.ts",), related=(), changed_lines=39)
    wide = ReviewUnit(label="b", files=tuple(f"{n}.ts" for n in range(9)), related=(),
                      changed_lines=603)
    assert unit_tool_budget(small, 100) == 24
    assert unit_tool_budget(wide, 100) == 20 + 36 + 15
    assert unit_tool_budget(wide, 40) == 40
    assert unit_max_turns(small, 100, 64) == 32
    assert unit_max_turns(wide, 100, 64) == 64


class _FlakyLlm(ScriptedLlm):
    """Raises scripted exceptions in place of turns, like a provider outage would."""

    def complete(self, request, operation):  # type: ignore[no-untyped-def]
        if self.turns and isinstance(self.turns[0], Exception):
            self.requests.append(request)
            raise self.turns.pop(0)
        return super().complete(request, operation)


def _split_run(tmp_path, turns: list) -> tuple[list, dict]:
    llm = _FlakyLlm(turns)
    orchestrator, vcs, llm, _knowledge, events, _graph, _artifacts = make_orchestrator(
        tmp_path / "review.sqlite", llm=llm
    )
    orchestrator.config = replace(
        orchestrator.config,
        max_unit_changed_lines=50,
        tool_call_budget=100,
        max_turns=64,
    )
    vcs.files["web/view.tsx"] = "".join(f"export const v{i} = {i};\n" for i in range(70))
    vcs.diff = PRDiff(
        text=vcs.diff.text + _added("web/view.tsx", 70),
        files=(*vcs.diff.files, ChangedFile(path="web/view.tsx", status="added")),
    )
    result = orchestrator.start(vcs.metadata.url, run_id="split")
    assert result.status == "completed"
    recorded = list(events.read("split"))
    output = next(
        event.payload["output"]
        for event in recorded
        if event.type == EventType.STEP_COMPLETED and event.payload.get("name") == "Code review"
    )
    return recorded, output


def _unit_turns() -> list:
    return [
        _text_turn(_review(("src/service.py", "clean"))),
        _text_turn(_review(("web/view.tsx", "clean"))),
    ]


def test_each_unit_gets_a_budget_sized_to_it(tmp_path) -> None:
    recorded, output = _split_run(tmp_path, _unit_turns())

    started = [
        event.payload
        for event in recorded
        if event.type == EventType.REVIEW_STARTED and event.payload.get("skill") == "correctness"
    ]
    expected = [
        20 + 4 * unit["files"] + unit["changed_lines"] // 40 for unit in output["review_units"]
    ]
    assert [unit["tool_budget"] for unit in output["review_units"]] == expected
    assert [payload["budget_remaining"] for payload in started] == expected
    assert [payload["max_turns"] for payload in started] == [budget + 8 for budget in expected]
    assert output["status"] == "completed" and output["failed_units"] == []


def test_a_unit_survives_one_transient_provider_failure(tmp_path) -> None:
    turns = _unit_turns()
    recorded, output = _split_run(tmp_path, [TransientProviderError("outage"), *turns])

    retries = [event.payload for event in recorded if event.type == "review_unit_retry"]
    assert retries == [{"error_type": "TransientProviderError", "label": "src"}]
    assert output["status"] == "completed"
    assert output["file_coverage"]["not_reviewed"] == []


def test_a_unit_lost_twice_marks_the_review_partial(tmp_path) -> None:
    review_two = _unit_turns()[1]
    recorded, output = _split_run(
        tmp_path,
        [TransientProviderError("outage"), TransientProviderError("still down"), review_two],
    )

    assert output["status"] == "partial"
    assert output["failed_units"] == ["src"]
    assert output["file_coverage"]["not_reviewed"] == ["src/service.py"]
    completed = [
        event.payload
        for event in recorded
        if event.type == EventType.REVIEW_COMPLETED and "unit_count" in event.payload
    ]
    assert completed[-1]["status"] == "partial"
    assert completed[-1]["failed_units"] == ["src"]
