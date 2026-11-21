from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from speccircuit_core.cost_meter import CostMeter
from speccircuit_core.events import EventType, Recorder, SQLiteEventStore
from speccircuit_core.models import LLMUsage
from speccircuit_core.pricing import RateCard
from speccircuit_core.projections import ProjectionStore
from support.db import migrated_url, scratch_url


def test_cost_meter_provider_precedence_and_configured_fallback() -> None:
    events = SQLiteEventStore(scratch_url())
    recorder = Recorder(events, "costs", "test")
    card = RateCard.parse(
        json.dumps({"priced": {"input": 2.0, "output": 4.0, "cache_read": 0.2}})
    )
    meter = CostMeter(recorder, rate_card=card)

    provider = meter.record(
        LLMUsage(tokens_in=100, tokens_out=50, cost=0.75), model="priced"
    )
    configured = meter.record(
        LLMUsage(tokens_in=1_000_000, tokens_out=500_000), model="priced"
    )
    # A model outside the rate card must stay unpriced rather than borrow rates.
    unlisted = meter.record(LLMUsage(tokens_in=10, tokens_out=5), model="absent")
    unavailable = CostMeter(recorder).record(LLMUsage(tokens_in=10, tokens_out=5))

    assert provider.cost == pytest.approx(0.75)
    assert provider.payload["cost_source"] == "provider"
    assert configured.cost == pytest.approx(4.0)
    assert configured.payload["cost_source"] == "configured"
    assert unlisted.cost == 0
    assert unlisted.payload["cost_source"] == "unavailable"
    assert unavailable.cost == 0
    assert unavailable.payload["cost_source"] == "unavailable"
    events.close()


def test_cost_projection_accumulates_cache_tokens_and_keeps_source(tmp_path) -> None:
    events = SQLiteEventStore(migrated_url(tmp_path / 'cache-events.db'))
    projections = ProjectionStore(migrated_url(tmp_path / 'cache-projections.db'))
    recorder = Recorder(events, "run-cache", "test")
    recorder.record(EventType.RUN_STARTED, {"flow_name": "review", "inputs": {}})
    meter = CostMeter(recorder)

    # Prompt caching makes uncached input tiny while the real context rides in
    # the cache counters, so the rollup has to accumulate all four categories.
    meter.record(
        LLMUsage(tokens_in=1, tokens_out=41, cache_write_tokens=3_486),
        step=5,
        skill="correctness",
    )
    meter.record(
        LLMUsage(tokens_in=2, tokens_out=201, cache_read_tokens=3_486, cache_write_tokens=146),
        step=5,
        skill="correctness",
    )
    projections.catch_up(events)

    run = projections.get_run("run-cache")
    assert (run["tokens_in"], run["tokens_out"]) == (3, 242)
    assert run["cache_write_tokens"] == 3_632
    assert run["cache_read_tokens"] == 3_486
    assert run["cost_source"] == "unavailable"
    assert run["cost"] == 0

    rollup = projections.list_costs("run-cache")[0]
    assert rollup["cache_write_tokens"] == 3_632
    assert rollup["cache_read_tokens"] == 3_486
    assert rollup["cost_source"] == "unavailable"

    # A later priced turn must upgrade the aggregate source away from unavailable.
    meter.record(
        LLMUsage(tokens_in=5, tokens_out=10, cost=0.5), step=5, skill="correctness"
    )
    projections.catch_up(events)
    assert projections.get_run("run-cache")["cost_source"] == "provider"
    assert projections.list_costs("run-cache")[0]["cost_source"] == "provider"

    projections.close()
    events.close()


def test_projection_reprices_unavailable_events_at_their_own_date(tmp_path) -> None:
    events = SQLiteEventStore(migrated_url(tmp_path / 'reprice-events.db'))
    card = RateCard.parse(
        json.dumps(
            {
                "cheap-then-dear": [
                    {"until": "2026-08-31", "input": 2.0, "output": 10.0},
                    {"from": "2026-09-01", "input": 3.0, "output": 15.0},
                ],
                "flat": {"input": 5.0, "cache_write": 6.25, "cache_read": 0.5, "output": 25.0},
            }
        )
    )
    recorder = Recorder(events, "run-reprice", "test")
    recorder.record(EventType.RUN_STARTED, {"flow_name": "review", "inputs": {}})
    unpriced = CostMeter(recorder)

    # These turns ran before the rate card existed, so the meter stamped them
    # unavailable; replay has to recover the cost from model and timestamp alone.
    for step, skill, moment in (
        (1, "early", datetime(2026, 8, 30, tzinfo=UTC)),
        (2, "late", datetime(2026, 9, 2, tzinfo=UTC)),
    ):
        recorder.record(
            EventType.TOKENS_USED,
            {
                "step": step,
                "skill": skill,
                "model": "cheap-then-dear",
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "cost_source": "unavailable",
            },
            tokens_in=1_000_000,
            tokens_out=1_000_000,
            timestamp=moment,
        )
    unpriced.record(
        LLMUsage(cache_read_tokens=1_000_000, cache_write_tokens=1_000_000),
        step=3,
        skill="cached",
        model="flat",
    )
    unpriced.record(
        LLMUsage(tokens_in=10, tokens_out=5), step=4, skill="unknown", model="absent"
    )

    projections = ProjectionStore(
        migrated_url(tmp_path / 'reprice-projections.db'), rate_card=card
    )
    projections.catch_up(events)
    costs = {row["skill"]: row for row in projections.list_costs("run-reprice")}

    assert costs["early"]["cost"] == pytest.approx(12.0)
    assert costs["early"]["cost_source"] == "repriced"
    # A rate change must not reach back over turns that ran under the old price.
    assert costs["late"]["cost"] == pytest.approx(18.0)
    assert costs["cached"]["cost"] == pytest.approx(6.75)
    assert costs["unknown"]["cost"] == 0
    assert costs["unknown"]["cost_source"] == "unavailable"

    run = projections.get_run("run-reprice")
    assert run["cost"] == pytest.approx(36.75)
    assert run["cost_source"] == "repriced"

    # The events themselves stay untouched: repricing is a read-model concern.
    token_events = [
        event for event in events.read_all() if event.type == EventType.TOKENS_USED
    ]
    assert all(event.cost == 0 for event in token_events)
    assert {event.payload["cost_source"] for event in token_events} == {"unavailable"}

    unpriced.record(
        LLMUsage(tokens_in=1, tokens_out=1, cost=0.5),
        step=1,
        skill="early",
        model="cheap-then-dear",
    )
    projections.catch_up(events)
    # A provider price still outranks anything computed after the fact.
    assert projections.get_run("run-reprice")["cost_source"] == "provider"

    projections.close()
    events.close()


def test_admission_projects_queued_then_started_running(tmp_path) -> None:
    events = SQLiteEventStore(migrated_url(tmp_path / 'admission-events.db'))
    projections = ProjectionStore(migrated_url(tmp_path / 'admission-projections.db'))
    recorder = Recorder(events, "run-admitted", "api")
    inputs = {"pr_url": "fixture", "use_result_cache": True}

    recorder.record(
        EventType.RUN_ADMITTED,
        {"flow_name": "review", "inputs": inputs},
    )
    projections.catch_up(events)
    queued = projections.get_run("run-admitted")
    assert queued is not None
    assert queued["status"] == "queued"
    assert queued["inputs"] == inputs
    assert projections.list_steps("run-admitted") == []

    recorder.record(
        EventType.RUN_STARTED,
        {"flow_name": "review", "inputs": inputs, "step_names": ["one"]},
    )
    projections.catch_up(events)
    running = projections.get_run("run-admitted")
    assert running is not None
    assert running["status"] == "running"
    # One declared step projects one step; the store no longer pads to a fixed seven.
    assert [step["name"] for step in projections.list_steps("run-admitted")] == ["one"]

    snapshot = (projections.list_runs(), projections.list_steps("run-admitted"))
    assert projections.rebuild(events) == 2
    assert snapshot == (projections.list_runs(), projections.list_steps("run-admitted"))
    projections.close()
    events.close()


def test_replay_rebuild_findings_attention_and_costs_are_idempotent(tmp_path) -> None:
    events = SQLiteEventStore(migrated_url(tmp_path / 'events.db'))
    projections = ProjectionStore(migrated_url(tmp_path / 'projections.db'))
    recorder = Recorder(events, "run-1", "flow")
    recorder.record(
        EventType.RUN_STARTED,
        {
            "flow_name": "review",
            "inputs": {"pr_url": "fixture"},
            "step_names": ["one", "two"],
        },
    )
    recorder.record(EventType.STEP_STARTED, {"step": 1, "name": "one"})
    recorder.record(EventType.STEP_COMPLETED, {"step": 1, "name": "one", "output": {}})
    recorder.record(
        EventType.REVIEW_RESULT,
        {
            "findings": [
                {
                    "category": "correctness",
                    "severity": "high",
                    "file": "core.py",
                    "lines": [10, 12],
                    "explanation": "A real problem",
                    "confidence": 0.9,
                }
            ]
        },
    )
    recorder.record(
        EventType.ATTENTION_REQUESTED,
        {"request_id": "request-1", "reason": "risk", "rationale": "large change"},
    )
    recorder.record(
        EventType.ATTENTION_RESOLVED,
        {"request_id": "request-1", "decision": "resume", "adjustments": {}},
    )
    recorder.record(EventType.AGENT_TURN, {}, tokens_in=999, tokens_out=999, cost=99)
    CostMeter(recorder).record(
        LLMUsage(
            tokens_in=100,
            tokens_out=25,
            cache_read_tokens=700,
            cache_write_tokens=300,
            cost=0.125,
        ),
        step=5,
        skill="correctness",
    )
    recorder.record(EventType.RUN_COMPLETED)

    event_count = len(events.read_all())
    assert projections.catch_up(events) == event_count
    assert projections.catch_up(events) == 0
    assert projections.get_run("run-1") == {
        "run_id": "run-1",
        "flow_name": "review",
        "status": "completed",
        "inputs": {"pr_url": "fixture"},
        "started_at": projections.get_run("run-1")["started_at"],
        "completed_at": projections.get_run("run-1")["completed_at"],
        "error": None,
        "tokens_in": 100,
        "tokens_out": 25,
        "cache_read_tokens": 700,
        "cache_write_tokens": 300,
        "cost": 0.125,
        "cost_source": "provider",
    }
    steps = projections.list_steps("run-1")
    assert len(steps) == 2
    assert steps[0]["status"] == "completed"
    # Names come from the flow's own step_names, never from a list held in core.
    assert steps[1]["name"] == "two"
    assert steps[1]["status"] == "pending"
    assert projections.list_findings("run-1")[0]["body"] == "A real problem"
    assert projections.list_attention(status="open") == []
    assert projections.list_attention(status="resolved")[0]["decision"] == "resume"
    assert projections.list_costs("run-1") == [
        {
            "run_id": "run-1",
            "step": 5,
            "skill": "correctness",
            "tokens_in": 100,
            "tokens_out": 25,
            "cache_read_tokens": 700,
            "cache_write_tokens": 300,
            "cost": 0.125,
            "cost_source": "provider",
        }
    ]

    snapshot = (
        projections.list_runs(),
        projections.list_steps("run-1"),
        projections.list_findings("run-1"),
        projections.list_attention(),
        projections.list_costs("run-1"),
    )
    assert projections.rebuild(events) == event_count
    assert snapshot == (
        projections.list_runs(),
        projections.list_steps("run-1"),
        projections.list_findings("run-1"),
        projections.list_attention(),
        projections.list_costs("run-1"),
    )
    projections.close()
    events.close()
