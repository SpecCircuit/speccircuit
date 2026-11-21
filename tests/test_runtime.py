from __future__ import annotations

import builtins
import json
from collections.abc import Sequence

import pytest
from pydantic import ValidationError

from speccircuit_core.events import EventType, Recorder, SQLiteEventStore
from speccircuit_core.graph import DependencyGraph, Edge, GraphStore, Node
from speccircuit_core.models import (
    KnowledgeNote,
    KnowledgeRef,
    LLMContent,
    LLMMessage,
    LLMRequest,
    LLMTurn,
    LLMUsage,
    OperationContext,
    PRMetadata,
    ToolUse,
)
from speccircuit_core.pricing import RateCard
from speccircuit_core.runtime import (
    AgentRuntime,
    ReviewFailedError,
    ReviewFinding,
    ReviewParseError,
    ReviewResult,
    RuntimeTools,
    SQLiteRequestCache,
    ToolBudget,
    parse_review_result,
    warm_context,
)
from support.db import scratch_database, scratch_url


class ScriptedLlm:
    def __init__(self, turns: Sequence[LLMTurn]) -> None:
        self.turns = list(turns)
        self.requests: list[LLMRequest] = []

    def complete(self, request: LLMRequest, context: OperationContext) -> LLMTurn:
        assert context.run_id == "run-1"
        self.requests.append(request)
        if not self.turns:
            raise AssertionError("unexpected provider call")
        return self.turns.pop(0)


class FakeKnowledgeStore:
    def __init__(self) -> None:
        self.writes: list[tuple[KnowledgeNote, OperationContext]] = []

    def write(self, note: KnowledgeNote, context: OperationContext) -> KnowledgeRef:
        self.writes.append((note, context))
        return KnowledgeRef(key=note.key, path=f"memory://{note.key}", title=note.title)

    def get(self, key: str, context: OperationContext) -> KnowledgeNote | None:
        return None

    def search(
        self, query: str, context: OperationContext, *, limit: int = 10
    ) -> tuple[KnowledgeRef, ...]:
        return ()


@pytest.fixture
def context() -> OperationContext:
    return OperationContext(run_id="run-1", actor="test", step=2, skill="correctness")


@pytest.fixture
def graph_tools() -> tuple[RuntimeTools, Node]:
    graph = DependencyGraph()
    source = graph.add_node(
        Node(
            kind="file",
            path="src/example.py",
            name="example.py",
            qualified_name="src/example.py",
            start_line=1,
            end_line=3,
            language="python",
        )
    )
    symbol = graph.add_node(
        Node(
            kind="function",
            path="src/example.py",
            name="answer",
            qualified_name="answer",
            start_line=1,
            end_line=2,
            language="python",
        )
    )
    graph.add_edge(Edge(source=source.id, target=symbol.id, kind="contains"))
    store = GraphStore(scratch_database())
    store.save("run-1", graph, {"src/example.py": "def answer():\n    return 42\n"})
    diff = """diff --git a/src/example.py b/src/example.py
--- a/src/example.py
+++ b/src/example.py
@@ -1,2 +1,2 @@
 def answer():
-    return 41
+    return 42
"""
    return RuntimeTools("run-1", store, diff), symbol


def tool_turn(*uses: ToolUse, usage: LLMUsage | None = None) -> LLMTurn:
    return LLMTurn(
        content=tuple(LLMContent(type="tool_use", tool_use=use) for use in uses),
        stop_reason="tool_use",
        usage=usage or LLMUsage(tokens_in=10, tokens_out=3, cost=0.01),
    )


def final_turn(*, fenced: bool = False, usage: LLMUsage | None = None) -> LLMTurn:
    value = {
        "findings": [
            {
                "category": "correctness",
                "severity": "high",
                "path": "src/example.py",
                "line_range": {"start": 2, "end": 2},
                "body": "The returned value changes behavior.",
                "confidence": 0.9,
            }
        ],
        "summary": "One finding.",
        "confidence": 0.85,
    }
    text = json.dumps(value)
    if fenced:
        text = f"Result follows:\n```json\n{text}\n```"
    return LLMTurn(
        content=(LLMContent(type="text", text=text),),
        stop_reason="end_turn",
        usage=usage or LLMUsage(tokens_in=12, tokens_out=8, cost=0.02),
    )


def runtime_parts(
    provider: ScriptedLlm,
    *,
    max_turns: int = 4,
    max_tokens: int = 4096,
    thinking: str | None = None,
    tool_budget: int = 4,
    temperature: float = 0.0,
    min_evidence_calls: int = 0,
    max_gate_retries: int = 3,
) -> tuple[AgentRuntime, SQLiteEventStore]:
    events = SQLiteEventStore(scratch_url())
    recorder = Recorder(events, "run-1", "runtime")
    runtime = AgentRuntime(
        provider,
        recorder,
        model="fixture-model",
        max_turns=max_turns,
        max_tokens=max_tokens,
        thinking=thinking,
        tool_budget=tool_budget,
        temperature=temperature,
        min_evidence_calls=min_evidence_calls,
        max_gate_retries=max_gate_retries,
    )
    return runtime, events


def test_review_tool_call_then_structured_result_and_events(
    context: OperationContext, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    tools, symbol = graph_tools
    provider = ScriptedLlm(
        [
            tool_turn(
                ToolUse(id="call-1", name="get_node", input={"node_id": symbol.id})
            ),
            final_turn(),
        ]
    )
    runtime, events = runtime_parts(provider)

    result = runtime.review("Review safely.", "Review this change.", context, tools)

    assert isinstance(result, ReviewResult)
    assert result.findings[0].lines == (2, 2)
    assert provider.requests[1].messages[-1].content[0].type == "tool_result"
    event_types = [event.type for event in events.read("run-1")]
    assert event_types.count(EventType.TOKENS_USED) == 2
    assert EventType.GRAPH_NODE_READ in event_types
    assert event_types[-2:] == [EventType.REVIEW_RESULT, EventType.REVIEW_COMPLETED]
    agent_turns = [event for event in events.read("run-1") if event.type == EventType.AGENT_TURN]
    assert all(event.tokens_in == event.tokens_out == 0 for event in agent_turns)


def test_exact_multi_tool_budget_and_forced_final(
    context: OperationContext, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    tools, symbol = graph_tools
    provider = ScriptedLlm(
        [
            tool_turn(
                ToolUse(id="one", name="get_node", input={"node_id": symbol.id}),
                ToolUse(id="two", name="get_node", input={"node_id": symbol.id}),
                ToolUse(id="three", name="get_node", input={"node_id": symbol.id}),
            ),
            final_turn(),
        ]
    )
    runtime, events = runtime_parts(provider, tool_budget=2)
    budget = ToolBudget(2)

    runtime.review("system", "prompt", context, tools, budget)

    assert (budget.used, budget.remaining, budget.exhausted) == (3, 0, True)
    assert len(provider.requests[0].tools) == 6
    assert provider.requests[1].tools == ()
    assert "tool budget is exhausted" in provider.requests[1].messages[-1].content[0].text
    uses = [event for event in events.read("run-1") if event.type == EventType.TOOL_USE]
    assert len(uses) == 3
    assert [event.payload["permitted"] for event in uses] == [True, True, False]
    assert all(event.payload["budget_remaining"] >= 0 for event in uses)


def test_unknown_and_invalid_tools_still_count(
    context: OperationContext, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    tools, _symbol = graph_tools
    provider = ScriptedLlm(
        [
            tool_turn(
                ToolUse(id="unknown", name="does_not_exist", input={}),
                ToolUse(
                    id="invalid",
                    name="get_file",
                    input={"path": "src/example.py", "start_line": 3, "end_line": 1},
                ),
            ),
            final_turn(),
        ]
    )
    runtime, events = runtime_parts(provider, tool_budget=2)
    budget = ToolBudget(2)

    runtime.review("system", "prompt", context, tools, budget)

    assert budget.used == 2
    results = [event for event in events.read("run-1") if event.type == EventType.TOOL_RESULT]
    assert len(results) == 2
    assert all(event.payload["is_error"] is True for event in results)


def test_max_turn_failure_is_sanitized_and_costed(
    context: OperationContext, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    tools, _symbol = graph_tools
    nonsense = LLMTurn(
        content=(LLMContent(type="text", text="not json; internal detail"),),
        usage=LLMUsage(tokens_in=5, tokens_out=2, cost=0.1),
    )
    # Two exploratory turns exhaust max_turns; the forced-final answer-only turn and
    # its one repair turn are still not valid JSON, so the run fails with the
    # turn-limit error. Four provider calls are costed.
    provider = ScriptedLlm([nonsense, nonsense, nonsense, nonsense])
    runtime, events = runtime_parts(provider, max_turns=2)

    with pytest.raises(ReviewFailedError, match="maximum of 2 turns"):
        runtime.review("system", "prompt", context, tools)

    recorded = events.read("run-1")
    assert sum(event.type == EventType.TOKENS_USED for event in recorded) == 4
    assert provider.requests[-1].tools == ()
    assert "tool budget is exhausted" in provider.requests[-2].messages[-1].content[0].text
    assert "no JSON object" in provider.requests[-1].messages[-1].content[0].text
    failed = next(event for event in recorded if event.type == "review_failed")
    assert "internal detail" not in json.dumps(failed.payload)
    assert failed.payload["reason"] == "turns_exhausted"
    assert failed.payload["message"] == "review exceeded maximum of 2 turns"
    assert failed.payload["issues"] == ["no JSON object was found"]
    assert recorded[-1].type == EventType.REVIEW_COMPLETED
    assert recorded[-1].payload["status"] == "failed"


def test_turn_exhaustion_takes_a_graceful_final_answer_turn(
    context: OperationContext, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    tools, symbol = graph_tools
    # The agent keeps calling tools until it runs out of turns (never exhausting its
    # larger tool budget). Instead of failing hard, the loop must give it one final
    # answer-only turn, which produces the review.
    provider = ScriptedLlm(
        [
            tool_turn(ToolUse(id="one", name="get_node", input={"node_id": symbol.id})),
            tool_turn(ToolUse(id="two", name="get_node", input={"node_id": symbol.id})),
            final_turn(),
        ]
    )
    runtime, events = runtime_parts(provider, max_turns=2, tool_budget=8)

    result = runtime.review("system", "prompt", context, tools)

    assert len(result.findings) == 1
    # The final turn is answer-only: no tools offered, forced-final instruction sent.
    assert provider.requests[-1].tools == ()
    assert "tool budget is exhausted" in provider.requests[-1].messages[-1].content[0].text
    recorded = events.read("run-1")
    assert recorded[-1].type == EventType.REVIEW_COMPLETED
    assert recorded[-1].payload["status"] == "completed"
    # Two exploratory turns plus the final answer turn were all costed.
    assert sum(event.type == EventType.TOKENS_USED for event in recorded) == 3


def test_unparseable_forced_final_gets_one_repair_turn(
    context: OperationContext, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    tools, symbol = graph_tools
    invalid = LLMTurn(
        content=(
            LLMContent(
                type="text",
                text='{"findings":[{"category":"correctness","severity":"low",'
                '"confidence":0.4}],"summary":"One finding.","confidence":0.6}',
            ),
        ),
        stop_reason="end_turn",
        usage=LLMUsage(tokens_in=5, tokens_out=2, cost=0.1),
    )
    provider = ScriptedLlm(
        [
            tool_turn(ToolUse(id="one", name="get_node", input={"node_id": symbol.id})),
            invalid,
            final_turn(),
        ]
    )
    runtime, events = runtime_parts(provider, tool_budget=1)

    result = runtime.review("system", "prompt", context, tools)

    assert len(result.findings) == 1
    repair = provider.requests[-1]
    assert repair.tools == ()
    assert repair.messages[-2].role == "assistant"
    assert "findings.0.explanation: Field required" in repair.messages[-1].content[-1].text
    recorded = events.read("run-1")
    requested = next(event for event in recorded if event.type == "review_repair_requested")
    assert requested.payload["issue_count"] == 1
    assert recorded[-1].payload["status"] == "completed"
    assert sum(event.type == EventType.TOKENS_USED for event in recorded) == 3


def test_invalid_final_review_records_why_it_failed(
    context: OperationContext, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    tools, symbol = graph_tools
    invalid = LLMTurn(
        content=(
            LLMContent(
                type="text",
                text='{"findings":[{"category":"correctness","severity":"low",'
                '"explanation":"private code excerpt"}],"summary":"One finding."}',
            ),
        ),
        stop_reason="end_turn",
        usage=LLMUsage(tokens_in=5, tokens_out=2, cost=0.1),
    )
    provider = ScriptedLlm(
        [
            tool_turn(ToolUse(id="one", name="get_node", input={"node_id": symbol.id})),
            invalid,
            invalid,
        ]
    )
    runtime, events = runtime_parts(provider, tool_budget=1)

    with pytest.raises(ReviewFailedError) as raised:
        runtime.review("system", "prompt", context, tools)

    assert raised.value.category == "invalid_final_response"
    failed = next(event for event in events.read("run-1") if event.type == "review_failed")
    assert failed.payload["reason"] == "invalid_final_response"
    assert failed.payload["message"] == "forced final LLM response was not valid review JSON"
    assert failed.payload["issues"] == ["confidence: Field required"]
    assert "private code excerpt" not in json.dumps(failed.payload)


def test_parse_errors_name_the_review_candidate_without_echoing_input() -> None:
    # Nested finding objects are tried as candidates too; the reported issues must
    # come from the top-level review, not from whichever object was tried last.
    with pytest.raises(ReviewParseError) as raised:
        parse_review_result(
            'Here it is:\n```json\n{"findings":[{"category":"correctness",'
            '"severity":"secret-severity-value","explanation":"x","confidence":0.4}],'
            '"summary":"One finding.","confidence":0.6}\n```'
        )

    assert len(raised.value.issues) == 1
    assert raised.value.issues[0].startswith("findings.0.severity: ")
    assert "secret-severity-value" not in " ".join(raised.value.issues)
    with pytest.raises(ReviewParseError) as raised:
        parse_review_result("no json here")
    assert raised.value.issues == ("no JSON object was found",)


def test_cost_events_reconcile_exactly_once_per_provider_call(
    context: OperationContext, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    tools, symbol = graph_tools
    usages = [
        LLMUsage(tokens_in=7, tokens_out=3, cache_read_tokens=2, cost=0.07),
        LLMUsage(tokens_in=11, tokens_out=5, cache_write_tokens=4, cost=0.11),
    ]
    provider = ScriptedLlm(
        [
            tool_turn(
                ToolUse(id="read", name="get_node", input={"node_id": symbol.id}),
                usage=usages[0],
            ),
            final_turn(usage=usages[1]),
        ]
    )
    runtime, events = runtime_parts(provider)

    runtime.review("system", "prompt", context, tools)

    cost_events = [event for event in events.read("run-1") if event.type == EventType.TOKENS_USED]
    assert len(cost_events) == len(provider.requests) == 2
    assert sum(event.tokens_in for event in cost_events) == 18
    assert sum(event.tokens_out for event in cost_events) == 8
    assert sum(event.cost for event in cost_events) == pytest.approx(0.18)
    assert {(event.payload["step"], event.payload["skill"]) for event in cost_events} == {
        (2, "correctness")
    }


def test_runtime_uses_configured_cost_when_provider_cost_is_unavailable(
    context: OperationContext,
) -> None:
    provider = ScriptedLlm(
        [
            final_turn(
                usage=LLMUsage(
                    tokens_in=1_000_000,
                    tokens_out=500_000,
                    cache_read_tokens=4_000_000,
                    cache_write_tokens=2_000_000,
                )
            )
        ]
    )
    events = SQLiteEventStore(scratch_url())
    recorder = Recorder(events, "run-1", "runtime")
    runtime = AgentRuntime(
        provider,
        recorder,
        model="priced-deployment",
        rate_card=RateCard.parse(
            json.dumps(
                {
                    "priced-deployment": {
                        "input": 2.0,
                        "cache_write": 2.5,
                        "cache_read": 0.2,
                        "output": 4.0,
                    }
                }
            )
        ),
    )

    runtime.review("system", "prompt", context, None)

    cost_event = next(
        event for event in events.read("run-1") if event.type == EventType.TOKENS_USED
    )
    # Cache tokens carry their own rates: 2.00 + 2.00 + 5.00 + 0.80.
    assert cost_event.cost == pytest.approx(9.8)
    assert cost_event.payload["cost_source"] == "configured"
    events.close()


def test_tools_use_snapshots_and_reject_unsafe_paths_and_ranges(
    monkeypatch: pytest.MonkeyPatch, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    tools, symbol = graph_tools

    def forbidden_open(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("runtime tools must not access the filesystem")

    monkeypatch.setattr(builtins, "open", forbidden_open)
    file_result = json.loads(
        tools.execute("get_file", {"path": "src/example.py", "start_line": 1, "end_line": 1})
    )
    assert file_result["content"] == "def answer():\n"
    assert "error" in json.loads(tools.execute("get_file", {"path": "../../etc/passwd"}))
    assert "error" in json.loads(
        tools.execute("get_file", {"path": "src/example.py", "start_line": 0})
    )
    neighbors = json.loads(
        tools.execute(
            "get_neighbors", {"node_id": symbol.id, "direction": "up", "depth": 99}
        )
    )
    assert neighbors["nodes"][0]["kind"] == "file"
    assert "return 42" in json.loads(
        tools.execute("get_diff_hunk", {"path": "src/example.py", "hunk_index": 0})
    )["hunk"]


def test_list_changed_files_reports_only_diff_paths(
    graph_tools: tuple[RuntimeTools, Node],
) -> None:
    tools, _ = graph_tools

    listed = json.loads(tools.execute("list_changed_files", {}))

    assert listed["changed_file_count"] == len(listed["files"])
    assert [entry["path"] for entry in listed["files"]] == ["src/example.py"]
    assert listed["files"][0]["hunk_count"] >= 1
    assert "error" in json.loads(tools.execute("list_changed_files", {"path": "src/example.py"}))


def test_finding_keeps_anchor_and_normalizes_unverified() -> None:
    result = parse_review_result(
        '{"findings":[{"category":"correctness","severity":"high","file":"a.ts",'
        '"lines":[10,12],"anchor":"a.ts:11","explanation":"What changed: x",'
        '"unverified":"grep the frontend","confidence":0.6}],'
        '"summary":"One finding","confidence":0.5}'
    )

    finding = result.findings[0]
    assert finding.anchor == "a.ts:11"
    assert finding.unverified == ("grep the frontend",)
    assert finding.proposed_checks == ()


def test_finding_accepts_typed_check_proposals_but_never_free_form_commands() -> None:
    result = parse_review_result(
        '{"findings":[{"category":"correctness","severity":"high","file":"a.py",'
        '"lines":[10,12],"anchor":"a.py:11","explanation":"What changed: x",'
        '"unverified":["run the suite"],"confidence":0.6,'
        '"proposed_checks":[{"template":"python.pytest.reproduce",'
        '"params":{"test_target":"tests/test_a.py::test_bug"}},"python.compileall"]}],'
        '"summary":"One finding","confidence":0.5}'
    )
    proposals = result.findings[0].proposed_checks
    assert [(p.template_id, dict(p.parameters)) for p in proposals] == [
        ("python.pytest.reproduce", {"test_target": "tests/test_a.py::test_bug"}),
        ("python.compileall", {}),
    ]
    # Prose stays prose; it never becomes an executable proposal.
    assert result.findings[0].unverified == ("run the suite",)

    base = {
        "category": "correctness",
        "severity": "high",
        "explanation": "x",
        "confidence": 0.5,
    }
    for hostile in (
        [{"template": "sh -c 'rm -rf /'"}],
        [{"template": "python.pytest", "params": {"argv": ["--", "-c"]}}],
        [{"template": "python.pytest", "shell": "make test"}],
        [{"template": "python.pytest", "params": {"bad name": "x"}}],
        [{"template": "python.pytest", "params": {"x": ""}}],
        [{"template": f"t{i}"} for i in range(9)],
    ):
        with pytest.raises(ValidationError):
            ReviewFinding.model_validate({**base, "proposed_checks": hostile})


def test_review_schema_aliases_lines_and_json_parsing() -> None:
    result = parse_review_result(
        "prefix ```JSON\n"
        '{"issues":[{"category":"tests","severity":"warning","file":"x.py",'
        '"line":"4-6","message":"Add coverage","confidence":0.7}],'
        '"overview":"Needs tests","overall_confidence":0.8}'
        "\n``` suffix"
    )

    assert result.summary == "Needs tests"
    assert result.findings[0].category == "missing_tests"
    assert result.findings[0].severity == "medium"
    assert result.findings[0].lines == (4, 6)
    assert result.findings[0].body == "Add coverage"
    with pytest.raises(ValidationError):
        ReviewFinding(
            category="correctness",
            severity="high",
            lines=(5, 4),
            body="bad range",
            confidence=0.5,
        )


def test_category_synonyms_and_unknowns_never_fail_the_review() -> None:
    def category(value: str) -> str:
        return ReviewFinding.model_validate(
            {"category": value, "severity": "low", "explanation": "x", "confidence": 0.5}
        ).category

    assert category("maintainability") == "architecture"
    assert category("Maintainability") == "architecture"
    assert category("readability") == "unclear_code"
    assert category("style") == "unclear_code"
    assert category("documentation") == "unclear_code"
    # An unrecognized label must degrade to a safe bucket, not raise and discard
    # the whole review the way it did before.
    assert category("totally-invented-category") == "unclear_code"
    # A whole review with one off-vocabulary category still validates end to end.
    result = parse_review_result(
        '{"findings":['
        '{"category":"correctness","severity":"low","file":"a.py",'
        '"lines":"1-2","explanation":"ok","confidence":0.9},'
        '{"category":"maintainability","severity":"low","file":"b.py",'
        '"lines":"3-4","explanation":"refactor","confidence":0.5}],'
        '"summary":"Two findings.","confidence":0.7}'
    )
    assert [f.category for f in result.findings] == ["correctness", "architecture"]


def test_multi_range_lines_collapse_to_enclosing_span() -> None:
    def lines(value: object) -> tuple[int, int] | None:
        return ReviewFinding.model_validate(
            {"category": "correctness", "severity": "low", "explanation": "x",
             "confidence": 0.5, "lines": value}
        ).lines

    # Several ranges, comma lists, and unicode dashes must not discard the review.
    assert lines("37-40, 68-74") == (37, 74)
    assert lines("12, 15, 19") == (12, 19)
    assert lines("88\u201392") == (88, 92)
    # Single ranges are unchanged.
    assert lines("153-160") == (153, 160)
    assert lines("104") == (104, 104)
    # A string with no digits is still rejected.
    with pytest.raises(ValidationError):
        ReviewFinding.model_validate(
            {"category": "correctness", "severity": "low", "explanation": "x",
             "confidence": 0.5, "lines": "top of file"}
        )
    # A whole review carrying a multi-range finding validates end to end.
    result = parse_review_result(
        '{"findings":['
        '{"category":"correctness","severity":"low","file":"a.py",'
        '"lines":"37-40, 68-74","explanation":"two spots","confidence":0.6}],'
        '"summary":"One finding.","confidence":0.6}'
    )
    assert result.findings[0].lines == (37, 74)


def test_finding_without_confidence_keeps_the_review() -> None:
    # A forced-final answer once stated the finding's confidence only as prose
    # ("Confidence: 0.4 — ...") and the whole review was discarded over it.
    result = parse_review_result(
        "```json\n"
        '{"findings":[{"category":"missing_tests","severity":"low",'
        '"file":"build/config/resolveCatalog.nodetest.ts","lines":[18,19],'
        '"anchor":"build/config/resolveCatalog.nodetest.ts:19",'
        '"explanation":"What changed: x\\nConfidence: 0.4 - not traced",'
        '"unverified":["read the rest of the test"],'
        '"suggested_question":"Is the narrowing intended?"}],'
        '"summary":"One finding.","confidence":0.58}'
        "\n```"
    )

    assert result.confidence == 0.58
    assert result.findings[0].confidence is None
    assert result.findings[0].category == "missing_tests"
    with pytest.raises(ValidationError):
        ReviewFinding.model_validate(
            {"category": "correctness", "severity": "low", "explanation": "x", "confidence": 1.5}
        )


def test_identical_review_reuses_two_cached_turns_without_token_events(
    context: OperationContext, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    tools, symbol = graph_tools
    provider = ScriptedLlm(
        [
            tool_turn(ToolUse(id="read", name="get_node", input={"node_id": symbol.id})),
            final_turn(),
        ]
    )
    events = SQLiteEventStore(scratch_url())
    recorder = Recorder(events, "run-1", "runtime")
    cache = SQLiteRequestCache(scratch_database(), recorder=recorder)
    runtime = AgentRuntime(provider, recorder, cache=cache, model="fixture-model")

    first = runtime.review("system", "prompt", context, tools)
    second = runtime.review("system", "prompt", context, tools)

    assert second == first
    assert len(provider.requests) == 2
    event_types = [event.type for event in events.read("run-1")]
    assert event_types.count(EventType.TOKENS_USED) == 2
    assert event_types.count(EventType.CACHE_HIT) == 2
    assert event_types.count(EventType.CACHE_WRITTEN) == 2
    cache.close()
    events.close()


def test_cache_hit_miss_write_and_secret_rejection() -> None:
    events = SQLiteEventStore(scratch_url())
    recorder = Recorder(events, "run-1", "cache")
    cache = SQLiteRequestCache(scratch_database(), recorder=recorder, ttl_seconds=60)
    request = {"model": "fixture", "messages": ["hello"]}

    assert cache.get(request) is None
    key = cache.put(request, {"role": "assistant", "content": [{"text": "ok"}]})
    assert len(key) == 64
    assert cache.get(request) == {"role": "assistant", "content": [{"text": "ok"}]}
    with pytest.raises(ValueError, match="sensitive"):
        cache.put({"other": True}, {"access_token": "must-not-be-written"})
    assert [event.type for event in events.read("run-1")] == [
        EventType.CACHE_MISS,
        EventType.CACHE_WRITTEN,
        EventType.CACHE_HIT,
    ]
    cache.close()


def test_context_warming_writes_once_through_knowledge_store(
    context: OperationContext,
) -> None:
    pull_request = PRMetadata(
        url="https://example.test/pr/7",
        repository="owner/repo",
        pull_request_id="7",
        title="Use snapshots",
        author="developer",
        source_branch="feature",
        target_branch="main",
        description="Prevent working-tree reads.",
    )
    knowledge = FakeKnowledgeStore()

    ref, text = warm_context(
        pull_request,
        {"nodes": 4, "edges": 3, "files": 1},
        ["No filesystem reads", "Deterministic output"],
        knowledge,
        context,
    )

    assert ref.key == "review-context/owner/repo/7"
    assert text == knowledge.writes[0][0].body
    assert len(knowledge.writes) == 1
    assert "## What" in text and "## Why" in text and "## Approach" in text
    assert text.index("- Deterministic output") < text.index("- No filesystem reads")


def test_configured_temperature_reaches_every_provider_request(
    context: OperationContext, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    tools, symbol = graph_tools
    provider = ScriptedLlm(
        [
            tool_turn(ToolUse(id="one", name="get_node", input={"node_id": symbol.id})),
            final_turn(),
        ]
    )
    runtime, _events = runtime_parts(provider, temperature=0.4)

    runtime.review("system", "prompt", context, tools)

    assert [request.temperature for request in provider.requests] == [0.4, 0.4]


def test_temperature_defaults_to_zero_and_rejects_out_of_range() -> None:
    provider = ScriptedLlm([final_turn()])
    runtime, _events = runtime_parts(provider)

    assert runtime.temperature == 0.0
    with pytest.raises(ValueError, match="temperature"):
        runtime_parts(ScriptedLlm([]), temperature=2.5)


def test_llm_request_temperature_bounds_and_default() -> None:
    message = LLMMessage(role="user", content=(LLMContent(type="text", text="hi"),))

    assert LLMRequest(system="s", messages=(message,)).temperature == 0.0
    assert LLMRequest(system="s", messages=(message,), temperature=2).temperature == 2
    for invalid in (-0.1, 2.1, float("nan"), float("inf")):
        with pytest.raises(ValidationError):
            LLMRequest(system="s", messages=(message,), temperature=invalid)


def test_forced_final_turn_is_never_gated_when_the_tool_budget_runs_out(
    context: OperationContext, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    tools, symbol = graph_tools
    provider = ScriptedLlm(
        [
            tool_turn(ToolUse(id="one", name="get_node", input={"node_id": symbol.id})),
            final_turn(),
        ]
    )
    runtime, events = runtime_parts(provider, tool_budget=1, min_evidence_calls=5)
    budget = ToolBudget(1)

    result = runtime.review("system", "prompt", context, tools, budget)

    assert len(result.findings) == 1
    assert budget.exhausted
    assert provider.requests[-1].tools == ()
    assert not [event for event in events.read("run-1") if event.type == "review_gate_pushback"]


def test_gate_pushes_back_on_a_review_written_without_reading_code(
    context: OperationContext, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    tools, symbol = graph_tools
    provider = ScriptedLlm(
        [
            final_turn(),
            tool_turn(
                ToolUse(
                    id="read",
                    name="get_file",
                    input={"path": "src/example.py", "start_line": 1, "end_line": 2},
                ),
                ToolUse(id="neighbors", name="get_neighbors", input={"node_id": symbol.id}),
            ),
            final_turn(),
        ]
    )
    runtime, events = runtime_parts(provider, min_evidence_calls=2)

    result = runtime.review("system", "prompt", context, tools)

    assert len(result.findings) == 1
    pushbacks = [event for event in events.read("run-1") if event.type == "review_gate_pushback"]
    assert len(pushbacks) == 1
    assert pushbacks[0].payload["evidence_calls"] == 0
    assert pushbacks[0].payload["code_read_seen"] is False
    assert "Do not finalize yet" in provider.requests[1].messages[-1].content[-1].text


def test_gate_accepts_the_first_review_once_evidence_was_gathered(
    context: OperationContext, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    tools, symbol = graph_tools
    provider = ScriptedLlm(
        [
            tool_turn(
                ToolUse(
                    id="read",
                    name="get_file",
                    input={"path": "src/example.py", "start_line": 1, "end_line": 2},
                ),
                ToolUse(id="neighbors", name="get_neighbors", input={"node_id": symbol.id}),
            ),
            final_turn(),
        ]
    )
    runtime, events = runtime_parts(provider, min_evidence_calls=2)

    result = runtime.review("system", "prompt", context, tools)

    assert len(result.findings) == 1
    assert not [event for event in events.read("run-1") if event.type == "review_gate_pushback"]


def test_gate_is_disabled_by_default_and_accepts_an_immediate_review(
    context: OperationContext, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    tools, _symbol = graph_tools
    provider = ScriptedLlm([final_turn()])
    runtime, events = runtime_parts(provider)

    result = runtime.review("system", "prompt", context, tools)

    assert len(result.findings) == 1
    assert provider.requests and not provider.turns
    assert not [event for event in events.read("run-1") if event.type == "review_gate_pushback"]


def test_gate_stops_pushing_back_after_max_gate_retries(
    context: OperationContext, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    tools, _symbol = graph_tools
    provider = ScriptedLlm([final_turn(), final_turn(), final_turn()])
    runtime, events = runtime_parts(provider, min_evidence_calls=2, max_gate_retries=1)

    result = runtime.review("system", "prompt", context, tools)

    assert len(result.findings) == 1
    pushbacks = [event for event in events.read("run-1") if event.type == "review_gate_pushback"]
    assert len(pushbacks) == 1
    assert len(provider.requests) == 2


def test_runtime_states_the_thinking_mode_and_token_ceiling_on_every_request(
    context: OperationContext, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    """Reasoning tokens are drawn from max_tokens, so the two travel together."""

    tools, _symbol = graph_tools
    provider = ScriptedLlm([final_turn()])
    runtime, events = runtime_parts(provider, max_tokens=16_000, thinking="adaptive")

    runtime.review("system", "prompt", context, tools)

    assert provider.requests
    for request in provider.requests:
        assert request.max_tokens == 16_000
        assert request.thinking == "adaptive"
    events.close()


def test_runtime_leaves_thinking_unset_unless_asked(
    context: OperationContext, graph_tools: tuple[RuntimeTools, Node]
) -> None:
    """Callers that never opt in keep whatever the model already defaulted to."""

    tools, _symbol = graph_tools
    provider = ScriptedLlm([final_turn()])
    runtime, events = runtime_parts(provider)

    runtime.review("system", "prompt", context, tools)

    assert provider.requests[0].thinking is None
    assert provider.requests[0].max_tokens == 4096
    events.close()
