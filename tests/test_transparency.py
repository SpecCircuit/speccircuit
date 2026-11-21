from __future__ import annotations

import json

from speccircuit_api.bootstrap import build_container
from speccircuit_api.config import Settings
from speccircuit_api.demo import DEMO_PR_URL
from speccircuit_core.events import EventType, replay_timeline
from speccircuit_core.projections import ProjectionStore
from support.db import migrated_url


def test_paused_demo_replays_complete_safe_timeline_and_rebuilds_projections(tmp_path) -> None:
    run_id = "transparent-review"
    container = build_container(
        Settings(
            database_url=migrated_url(tmp_path / 'events.sqlite'),
            knowledge_vault_path=tmp_path / "knowledge",
            demo_mode=True,
            allowed_pr_hosts=("demo.local",),
            max_blast_radius=0,
            max_source_files=10,
            max_turns=4,
            tool_call_budget=4,
        )
    )
    rebuilt = ProjectionStore(migrated_url(tmp_path / 'rebuilt.sqlite'))
    try:
        with container.managed_orchestrator(run_id) as orchestrator:
            paused = orchestrator.start(DEMO_PR_URL, run_id=run_id)
            assert paused.status == "paused" and paused.request_id
            completed = orchestrator.resume(
                run_id,
                decision="adjust",
                adjustments={"review_scope": "continue with deterministic fixture"},
                request_id=paused.request_id,
            )
            assert completed.status == "completed"

        timeline = replay_timeline(container.event_store, run_id)
        types = [str(event.type) for event in timeline]
        positions = {event_type: types.index(event_type) for event_type in set(types)}

        assert [event.seq for event in timeline] == list(range(1, len(timeline) + 1))
        assert types[0] == EventType.RUN_STARTED
        assert types[-1] == EventType.RUN_COMPLETED
        assert {
            EventType.STEP_STARTED,
            EventType.STEP_COMPLETED,
            EventType.ADAPTER_CALL_STARTED,
            EventType.ADAPTER_CALL_COMPLETED,
            EventType.GRAPH_BUILD_STARTED,
            EventType.GRAPH_BUILT,
            EventType.GRAPH_NODE_READ,
            EventType.AGENT_TURN,
            EventType.TOOL_USE,
            EventType.TOOL_RESULT,
            EventType.KNOWLEDGE_WRITTEN,
            EventType.TOKENS_USED,
            EventType.REVIEW_RESULT,
            EventType.REVIEW_COMPLETED,
            EventType.ATTENTION_REQUESTED,
            EventType.HUMAN_DECISION,
            EventType.ATTENTION_RESOLVED,
            EventType.FLOW_PAUSED,
            EventType.FLOW_RESUMED,
        } <= set(types)
        assert positions[EventType.GRAPH_BUILD_STARTED] < positions[EventType.GRAPH_BUILT]
        assert (
            positions[EventType.ATTENTION_REQUESTED]
            < positions[EventType.HUMAN_DECISION]
            < positions[EventType.ATTENTION_RESOLVED]
        )
        assert positions[EventType.AGENT_TURN] < positions[EventType.TOOL_USE]
        assert positions[EventType.TOOL_USE] < positions[EventType.TOOL_RESULT]
        assert positions[EventType.REVIEW_RESULT] < positions[EventType.REVIEW_COMPLETED]

        by_id = {event.id: event for event in timeline}
        for event in timeline:
            if event.parent_id is not None:
                assert by_id[event.parent_id].seq < event.seq
        fetch = next(
            event
            for event in timeline
            if event.type == EventType.STEP_COMPLETED and event.payload.get("step") == 2
        )
        assert len(fetch.payload["output"]["diff_sha256"]) == 64
        assert len(fetch.payload["output"]["base_sources_sha256"]) == 64
        assert len(fetch.payload["output"]["head_sources_sha256"]) == 64
        tool_result = next(event for event in timeline if event.type == EventType.TOOL_RESULT)
        assert "output" not in tool_result.payload
        assert tool_result.payload["output_length"] > 0
        assert len(tool_result.payload["output_sha256"]) == 64
        serialized = json.dumps([event.model_dump(mode="json") for event in timeline])
        assert "export function total(value: number): number" not in serialized
        assert "return calculate(value)" not in serialized
        assert "Return original total" not in serialized
        assert 'title="Return original total"' not in serialized

        assert rebuilt.rebuild(container.event_store) == len(timeline)
        run = rebuilt.get_run(run_id)
        assert run is not None and run["status"] == "completed"
        assert [step["status"] for step in rebuilt.list_steps(run_id)] == [
            "completed",
            "completed",
            "completed",
            "completed",
            "completed",
            "completed",  # Verification: explicit policy-denied/infra evidence in demo
            "skipped",  # Reconciliation: no persistent program bound
            "skipped",  # Publication: no persistent program bound
            "completed",
        ]
        verification_types = {
            EventType.VERIFICATION_REQUESTED,
            EventType.VERIFICATION_ATTEMPT_STARTED,
            EventType.VERIFICATION_EVIDENCE_RECORDED,
            EventType.VERIFICATION_GATE_DECIDED,
        }
        assert verification_types <= set(types)
        for event in timeline:
            if str(event.type).startswith("verification_"):
                assert "output" not in event.payload and "content" not in event.payload
                assert str(tmp_path) not in json.dumps(event.payload)
        assert len(rebuilt.list_findings(run_id)) == 1
        assert sum(row["cost"] for row in rebuilt.list_costs(run_id)) > 0
        attention = rebuilt.list_attention(status="resolved")
        assert len(attention) == 1 and attention[0]["decision"] == "adjust"
    finally:
        rebuilt.close()
        container.close()
