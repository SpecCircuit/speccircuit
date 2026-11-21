"""A tool that keeps returning the same result for one target stops spending the budget."""

from __future__ import annotations

import json

import pytest

from speccircuit_api.config import Settings
from speccircuit_core.events import EventType, Recorder, SQLiteEventStore
from speccircuit_core.graph import Node
from speccircuit_core.models import OperationContext, ToolUse
from speccircuit_core.runtime import AgentRuntime, RuntimeTools
from speccircuit_pr_review import PrReviewConfig
from support.db import scratch_url
from test_runtime import ScriptedLlm, context, final_turn, graph_tools, tool_turn

__all__ = ["context", "graph_tools"]


def _probe(node_id: str, index: int):
    return tool_turn(ToolUse(id=f"probe-{index}", name="get_node", input={"node_id": node_id}))


def _review(provider: ScriptedLlm, tools: RuntimeTools, context, *, limit: int):
    events = SQLiteEventStore(scratch_url())
    AgentRuntime(
        provider,
        Recorder(events, "run-1", "runtime"),
        max_turns=8,
        tool_budget=6,
        repeated_result_limit=limit,
    ).review("system", "prompt", context, tools)
    return list(events.read("run-1"))


def _tool_output(request) -> dict:
    return json.loads(request.messages[-1].content[0].content)


def test_identical_results_are_annotated_then_refused_without_spending_budget(
    context: OperationContext, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    tools, symbol = graph_tools
    provider = ScriptedLlm(
        [
            *(_probe(symbol.id, index) for index in range(4)),
            _probe("function:absent", 4),
            final_turn(),
        ]
    )

    recorded = _review(provider, tools, context, limit=3)

    assert "repeated_result" not in _tool_output(provider.requests[1])
    second = _tool_output(provider.requests[2])["repeated_result"]
    assert second["times"] == 2
    assert "will not add evidence" in second["note"]
    assert "refused" not in second["note"]
    third = _tool_output(provider.requests[3])["repeated_result"]
    assert third["times"] == 3
    assert f"get_node is now refused for {symbol.id}" in third["note"]
    refused = _tool_output(provider.requests[4])
    assert refused["error"]["code"] == "repeated_result"
    assert "get_file" in refused["error"]["message"]

    uses = [event for event in recorded if str(event.type) == EventType.TOOL_USE]
    assert [event.payload["permitted"] for event in uses] == [True, True, True, False, True]
    assert uses[3].payload["refused"] == "repeated_result"
    assert uses[3].payload["budget_remaining"] == uses[2].payload["budget_remaining"] == 3
    assert uses[4].payload["budget_remaining"] == 2
    results = [event for event in recorded if str(event.type) == EventType.TOOL_RESULT]
    assert [event.payload.get("repeat_count") for event in results] == [None, 2, 3, None, None]


def test_without_a_limit_repeats_pass_through_unchanged(
    context: OperationContext, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    tools, symbol = graph_tools
    provider = ScriptedLlm([*(_probe(symbol.id, index) for index in range(4)), final_turn()])

    recorded = _review(provider, tools, context, limit=0)

    assert all("repeated_result" not in _tool_output(request) for request in provider.requests[1:])
    uses = [event for event in recorded if str(event.type) == EventType.TOOL_USE]
    assert all(event.payload["permitted"] for event in uses)


def test_a_limit_of_one_is_rejected_everywhere() -> None:
    events = SQLiteEventStore(scratch_url())
    with pytest.raises(ValueError, match="repeated_result_limit"):
        AgentRuntime(ScriptedLlm([]), Recorder(events, "run-1", "runtime"), repeated_result_limit=1)
    with pytest.raises(ValueError, match="repeated_result_limit"):
        PrReviewConfig(repeated_result_limit=1)
    with pytest.raises(ValueError, match="repeated_result_limit"):
        Settings(review_repeated_result_limit=1)
