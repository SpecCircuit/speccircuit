from __future__ import annotations

import json
from dataclasses import replace

import pytest

from speccircuit_core.events import EventType, Recorder, SQLiteEventStore
from speccircuit_core.graph import Node
from speccircuit_core.models import (
    ChangedFile,
    LLMContent,
    LLMTurn,
    LLMUsage,
    OperationContext,
    PRDiff,
    ToolUse,
)
from speccircuit_core.runtime import AgentRuntime, RuntimeTools, ToolBudget
from speccircuit_pr_review import PrReviewConfig
from speccircuit_pr_review.flow import (
    CODE_REVIEW_STEP_NAME,
    COMPLETE_STEP_NAME,
    REFUTATION_CHALLENGE,
    REVIEW_BOOST_KEY,
    VERIFICATION_STEP_NAME,
    refutation_challenge,
)
from support.db import scratch_url
from test_pr_review import ScriptedLlm as FlowScriptedLlm
from test_pr_review import make_orchestrator, scripted_turns
from test_runtime import ScriptedLlm, context, final_turn, graph_tools, tool_turn

__all__ = ["context", "graph_tools"]

_CHALLENGE = "Try to refute the draft."


def _text_turn(text: str) -> LLMTurn:
    return LLMTurn(
        content=(LLMContent(type="text", text=text),),
        stop_reason="end_turn",
        usage=LLMUsage(tokens_in=12, tokens_out=8, cost=0.02),
    )


def _revised_turn() -> LLMTurn:
    finding = {
        "category": "correctness",
        "severity": "medium",
        "file": "src/example.py",
        "lines": [3, 3],
        "explanation": "An empty peer list drops the projected total.",
        "confidence": 0.8,
    }
    original = json.loads(final_turn().content[0].text or "")
    revised = {**original, "findings": [*original["findings"], finding]}
    return _text_turn(json.dumps(revised))


def _runtime(
    provider: ScriptedLlm, *, rounds: int = 1, max_turns: int = 4
) -> tuple[AgentRuntime, SQLiteEventStore]:
    events = SQLiteEventStore(scratch_url())
    runtime = AgentRuntime(
        provider,
        Recorder(events, "run-1", "runtime"),
        model="fixture-model",
        max_turns=max_turns,
        tool_budget=4,
        challenge=_CHALLENGE,
        challenge_rounds=rounds,
    )
    return runtime, events


def test_challenge_turn_replaces_the_draft_with_one_revised_result(
    context: OperationContext, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    tools, symbol = graph_tools
    provider = ScriptedLlm(
        [
            final_turn(),
            tool_turn(ToolUse(id="probe", name="get_node", input={"node_id": symbol.id})),
            _revised_turn(),
        ]
    )
    runtime, events = _runtime(provider)

    result = runtime.review("system", "prompt", context, tools)

    assert len(result.findings) == 2
    recorded = list(events.read("run-1"))
    assert [str(event.type) for event in recorded].count(EventType.REVIEW_RESULT) == 1
    challenges = [event for event in recorded if event.type == "review_challenge"]
    assert [event.payload["draft_finding_count"] for event in challenges] == [1]
    assert any(str(event.type) == EventType.GRAPH_NODE_READ for event in recorded)
    challenge_message = provider.requests[1].messages[-1]
    assert challenge_message.role == "user"
    assert challenge_message.content[-1].text == _CHALLENGE
    assert provider.requests[1].tools


def test_challenge_without_a_parseable_revision_keeps_the_draft(
    context: OperationContext, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    tools, _symbol = graph_tools
    provider = ScriptedLlm(
        [final_turn(), _text_turn("still thinking"), _text_turn("no json either")]
    )
    runtime, events = _runtime(provider, max_turns=2)

    result = runtime.review("system", "prompt", context, tools)

    assert len(result.findings) == 1
    assert [str(event.type) for event in events.read("run-1")].count(EventType.REVIEW_RESULT) == 1


def test_zero_challenge_rounds_accepts_the_first_result(
    context: OperationContext, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    tools, _symbol = graph_tools
    provider = ScriptedLlm([final_turn()])
    runtime, events = _runtime(provider, rounds=0)

    runtime.review("system", "prompt", context, tools)

    assert len(provider.requests) == 1
    assert not [event for event in events.read("run-1") if event.type == "review_challenge"]


def test_challenge_rounds_need_challenge_text() -> None:
    events = SQLiteEventStore(scratch_url())
    with pytest.raises(ValueError, match="challenge text"):
        AgentRuntime(ScriptedLlm([]), Recorder(events, "run-1", "runtime"), challenge_rounds=1)


def test_refutation_rounds_are_validated() -> None:
    with pytest.raises(ValueError, match="refutation_rounds"):
        PrReviewConfig(refutation_rounds=4)


def test_review_step_sends_the_refutation_challenge(tmp_path) -> None:
    tool, final = scripted_turns()
    orchestrator, vcs, llm, *_rest = make_orchestrator(
        tmp_path / "review.sqlite", llm=FlowScriptedLlm([tool, final, final])
    )
    orchestrator.config = replace(orchestrator.config, refutation_rounds=1)

    result = orchestrator.start(vcs.metadata.url, run_id="refuted")

    assert result.status == "completed"
    assert len(llm.requests) == 3
    assert llm.requests[2].messages[-1].content[-1].text == REFUTATION_CHALLENGE


def test_a_callable_challenge_sees_the_paths_the_agent_opened(context, graph_tools) -> None:
    tools, _symbol = graph_tools
    seen: list[frozenset[str]] = []

    def challenge(opened: frozenset[str]) -> str:
        seen.append(opened)
        return f"opened {sorted(opened)}"

    provider = ScriptedLlm(
        [
            tool_turn(
                ToolUse(id="read", name="get_file", input={"path": "src/example.py"}),
                ToolUse(id="miss", name="get_file", input={"path": "src/absent.py"}),
            ),
            final_turn(),
            _revised_turn(),
        ]
    )
    events = SQLiteEventStore(scratch_url())
    runtime = AgentRuntime(
        provider,
        Recorder(events, "run-1", "runtime"),
        max_turns=4,
        tool_budget=4,
        challenge=challenge,
        challenge_rounds=1,
    )

    runtime.review("sys", "prompt", context, tools)

    # Only the successful read counts; the not-found path was never opened.
    assert seen == [frozenset({"src/example.py"})]
    assert provider.requests[2].messages[-1].content[-1].text == "opened ['src/example.py']"


def test_refutation_challenge_names_unread_scoped_files() -> None:
    challenge = refutation_challenge(["web/List.tsx", "web/Filter.tsx"])

    assert challenge(frozenset({"web/List.tsx", "web/Filter.tsx"})) == REFUTATION_CHALLENGE
    text = challenge(frozenset({"web/List.tsx"}))
    assert text.startswith(REFUTATION_CHALLENGE)
    assert text.endswith(
        "with get_diff_hunk or get_file: web/Filter.tsx. Read them before you answer."
    )
    assert "Hunt: compare list_changed_files" in REFUTATION_CHALLENGE
    assert "rests on the code being tested is not a verdict" in REFUTATION_CHALLENGE


def test_refutation_challenge_names_unread_changed_tests() -> None:
    challenge = refutation_challenge(["web/List.tsx"], ["web/List.test.tsx", "web/api.test.ts"])

    read_all = frozenset({"web/List.tsx", "web/List.test.tsx", "web/api.test.ts"})
    assert challenge(read_all) == REFUTATION_CHALLENGE
    text = challenge(frozenset({"web/List.tsx", "web/List.test.tsx"}))
    assert text.startswith(REFUTATION_CHALLENGE)
    assert "You have not opened these changed tests: web/api.test.ts." in text
    assert "counts as coverage for nothing" in text
    assert "do not call a test you leave unread clean" in text
    assert "files in your scope" not in text
    both = challenge(frozenset())
    assert both.index("files in your scope") < both.index("these changed tests")


def test_review_step_names_an_unread_changed_test_in_the_challenge(tmp_path) -> None:
    tool, final = scripted_turns()
    orchestrator, vcs, llm, *_rest = make_orchestrator(
        tmp_path / "review.sqlite", llm=FlowScriptedLlm([tool, final, final])
    )
    orchestrator.config = replace(orchestrator.config, refutation_rounds=1)
    case = "assert run(2) == 4"
    vcs.files["tests/test_service.py"] = f"{case}\n"
    vcs.diff = PRDiff(
        text=vcs.diff.text
        + "diff --git a/tests/test_service.py b/tests/test_service.py\n"
        "--- a/tests/test_service.py\n+++ b/tests/test_service.py\n"
        f"@@ -1,0 +1,1 @@\n+{case}\n",
        files=(*vcs.diff.files, ChangedFile(path="tests/test_service.py", status="added")),
    )

    result = orchestrator.start(vcs.metadata.url, run_id="unread-test")

    assert result.status == "completed"
    challenge = llm.requests[2].messages[-1].content[-1].text
    assert challenge.startswith(REFUTATION_CHALLENGE)
    assert "You have not opened these changed tests: tests/test_service.py." in challenge


def test_refutation_challenge_tests_the_proposed_fixes() -> None:
    assert "Fix: take each suggested_change that gives replacement code" in REFUTATION_CHALLENGE
    assert 'mark the line you copied with "precedent": true' in REFUTATION_CHALLENGE
    assert "lint and formatter configuration" in REFUTATION_CHALLENGE
    assert "replace any suggested_change the fix check overturns" in REFUTATION_CHALLENGE


def test_correctness_skill_models_a_fix_on_existing_code() -> None:
    from importlib.resources import files

    import yaml

    skill = yaml.safe_load(
        files("speccircuit_pr_review").joinpath("skills", "correctness.yaml").read_text(
            encoding="utf-8"
        )
    )

    rubric = " ".join(skill["rubric"])
    assert "Write replacement code the way the repository already writes it" in rubric
    assert 'add "precedent": true to that line\'s entry in `evidence`' in rubric
    assert "Look in its lint and formatter configuration" in rubric
    assert "what the author meant to write, not what the tooling kept" in rubric


def test_correctness_skill_reports_untested_behavior_as_a_finding() -> None:
    from importlib.resources import files

    import yaml

    skill = yaml.safe_load(
        files("speccircuit_pr_review").joinpath("skills", "correctness.yaml").read_text(
            encoding="utf-8"
        )
    )

    coverage = " ".join(skill["coverage"].split())
    assert "a behavior this change adds or changes that no test would notice breaking" in coverage
    assert "report it as a finding, not only as a sentence in the summary" in coverage


def test_correctness_skill_refuses_tests_as_proof() -> None:
    from importlib.resources import files

    import yaml

    skill = yaml.safe_load(
        files("speccircuit_pr_review").joinpath("skills", "correctness.yaml").read_text(
            encoding="utf-8"
        )
    )

    method = " ".join(skill["method"])
    assert "Tests are not evidence that code is correct" in method
    assert "Read the largest changed source file in full" in method
    assert "Before a test counts for anything" in method
    assert "not an intermediate signal" in method
    assert any(entry.startswith("A clean verdict needs") for entry in skill["rubric"])


def test_tool_budget_holds_calls_back_until_released() -> None:
    budget = ToolBudget(10)

    assert budget.hold(3) == 3
    assert budget.remaining == 7
    assert [budget.consume() for _ in range(8)] == [True] * 7 + [False]
    assert budget.exhausted
    assert budget.release() == 3
    assert budget.remaining == 2
    assert not budget.exhausted
    assert ToolBudget(2).hold(5) == 2


def _reserved_runtime(
    provider: ScriptedLlm, *, budget: int = 10, fraction: float = 0.3, minimum: int = 0
) -> tuple[AgentRuntime, SQLiteEventStore]:
    events = SQLiteEventStore(scratch_url())
    runtime = AgentRuntime(
        provider,
        Recorder(events, "run-1", "runtime"),
        max_turns=12,
        tool_budget=budget,
        challenge=_CHALLENGE,
        challenge_rounds=1,
        challenge_reserve_fraction=fraction,
        challenge_reserve_min=minimum,
    )
    return runtime, events


def test_spent_exploration_asks_for_a_draft_then_refutes_it_on_the_reserve(
    context: OperationContext, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    tools, symbol = graph_tools

    def probe(index: int) -> LLMTurn:
        use = ToolUse(id=f"probe-{index}", name="get_node", input={"node_id": symbol.id})
        return tool_turn(use)

    provider = ScriptedLlm(
        [*(probe(index) for index in range(7)), final_turn(), probe(7), _revised_turn()]
    )
    runtime, events = _reserved_runtime(provider)

    result = runtime.review("system", "prompt", context, tools)

    assert len(result.findings) == 2
    draft_request = provider.requests[7]
    assert not draft_request.tools
    assert "a refutation pass with its own reserved tool budget follows" in (
        draft_request.messages[-1].content[-1].text or ""
    )
    challenge_request = provider.requests[8]
    assert challenge_request.tools
    assert challenge_request.tool_call_budget == 3
    assert challenge_request.messages[-1].content[-1].text == _CHALLENGE
    recorded = list(events.read("run-1"))
    started = next(event for event in recorded if str(event.type) == EventType.REVIEW_STARTED)
    assert started.payload["challenge_reserve"] == 3
    assert started.payload["budget_remaining"] == 7
    challenge = next(event for event in recorded if event.type == "review_challenge")
    assert challenge.payload["after_exhaustion"] is True
    assert challenge.payload["reserve_released"] == 3
    uses = [event for event in recorded if str(event.type) == EventType.TOOL_USE]
    assert [event.payload["permitted"] for event in uses] == [True] * 8


def test_an_early_draft_is_refuted_with_exploration_leftovers_plus_the_reserve(
    context: OperationContext, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    tools, symbol = graph_tools
    provider = ScriptedLlm(
        [
            tool_turn(ToolUse(id="probe", name="get_node", input={"node_id": symbol.id})),
            final_turn(),
            _revised_turn(),
        ]
    )
    runtime, events = _reserved_runtime(provider, budget=12, fraction=0.0, minimum=4)

    runtime.review("system", "prompt", context, tools)

    assert provider.requests[0].tool_call_budget == 8
    assert provider.requests[2].tool_call_budget == 11
    challenge = next(event for event in events.read("run-1") if event.type == "review_challenge")
    assert challenge.payload["reserve_released"] == 4
    assert "after_exhaustion" not in challenge.payload


def test_the_reserve_never_takes_more_than_half_and_needs_challenge_rounds(
    context: OperationContext, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    tools, _symbol = graph_tools
    capped = ScriptedLlm([final_turn(), _revised_turn()])
    runtime, _events = _reserved_runtime(capped, budget=6, fraction=0.5, minimum=10)
    runtime.review("system", "prompt", context, tools)
    assert capped.requests[0].tool_call_budget == 3

    unchallenged = ScriptedLlm([final_turn()])
    events = SQLiteEventStore(scratch_url())
    AgentRuntime(
        unchallenged,
        Recorder(events, "run-1", "runtime"),
        tool_budget=6,
        challenge_reserve_min=3,
    ).review("system", "prompt", context, tools)
    assert unchallenged.requests[0].tool_call_budget == 6


def test_challenge_reserve_settings_are_validated() -> None:
    events = SQLiteEventStore(scratch_url())
    with pytest.raises(ValueError, match="challenge_reserve_fraction"):
        AgentRuntime(
            ScriptedLlm([]), Recorder(events, "run-1", "runtime"), challenge_reserve_fraction=0.6
        )
    with pytest.raises(ValueError, match="challenge_reserve_min"):
        PrReviewConfig(challenge_reserve_min=-1)


def test_a_refutation_that_runs_out_of_tools_is_marked_truncated(
    context: OperationContext, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    tools, symbol = graph_tools

    def probe(index: int) -> LLMTurn:
        use = ToolUse(id=f"probe-{index}", name="get_node", input={"node_id": symbol.id})
        return tool_turn(use)

    provider = ScriptedLlm([final_turn(), probe(0), probe(1), _revised_turn()])
    events = SQLiteEventStore(scratch_url())
    runtime = AgentRuntime(
        provider,
        Recorder(events, "run-1", "runtime"),
        max_turns=6,
        tool_budget=2,
        challenge=_CHALLENGE,
        challenge_rounds=1,
    )

    runtime.review("system", "prompt", context, tools)

    assert runtime.challenge_truncated
    completed = [
        event for event in events.read("run-1") if str(event.type) == EventType.REVIEW_COMPLETED
    ]
    assert completed[-1].payload["challenge_truncated"] is True

    finished = ScriptedLlm([final_turn(), _revised_turn()])
    runtime.provider = finished
    runtime.review("system", "prompt", context, tools)
    assert not runtime.challenge_truncated


def test_a_boosted_review_rerun_raises_only_the_named_units_budget(tmp_path) -> None:
    tool, final = scripted_turns()
    orchestrator, vcs, llm, _knowledge, events, *_rest = make_orchestrator(
        tmp_path / "review.sqlite", llm=FlowScriptedLlm([tool, final, final, tool, final, final])
    )
    orchestrator.config = replace(orchestrator.config, refutation_rounds=1)
    orchestrator.start(vcs.metadata.url, run_id="boosted")

    def review_output() -> dict:
        return [
            event.payload["output"]
            for event in events.read("boosted")
            if event.type == EventType.STEP_COMPLETED and event.payload.get("name") == "Code review"
        ][-1]

    first = review_output()
    [unit] = first["review_units"]
    assert unit["budget_boost"] == 0
    assert first["challenge_truncated_units"] == []
    first_prompt = llm.requests[0].messages[0].content[0].text

    steps = orchestrator.begin_step_rerun(
        "boosted",
        steps=(CODE_REVIEW_STEP_NAME, VERIFICATION_STEP_NAME, COMPLETE_STEP_NAME),
        adjustments={REVIEW_BOOST_KEY: {"units": [unit["label"]], "extra_tool_calls": 9}},
    )
    result = orchestrator.continue_run("boosted", rerun_steps=steps)

    assert result.status == "completed"
    [boosted] = review_output()["review_units"]
    assert boosted["budget_boost"] == 9
    assert boosted["tool_budget"] == unit["tool_budget"] + 9
    rerun_request = llm.requests[3]
    assert rerun_request.tool_call_budget == llm.requests[0].tool_call_budget + 9
    # The boost changes budgets only, so the prompt the cache keys on is unchanged.
    assert rerun_request.messages[0].content[0].text == first_prompt


def test_the_review_step_lists_units_whose_refutation_ran_out(tmp_path) -> None:
    tool, final = scripted_turns()
    orchestrator, vcs, _llm, _knowledge, events, *_rest = make_orchestrator(
        tmp_path / "review.sqlite", llm=FlowScriptedLlm([final, tool, final])
    )
    orchestrator.config = replace(orchestrator.config, refutation_rounds=1, tool_call_budget=1)

    orchestrator.start(vcs.metadata.url, run_id="truncated")

    output = next(
        event.payload["output"]
        for event in events.read("truncated")
        if event.type == EventType.STEP_COMPLETED and event.payload.get("name") == "Code review"
    )
    [unit] = output["review_units"]
    assert unit["challenge_truncated"] is True
    assert output["challenge_truncated_units"] == [unit["label"]]
