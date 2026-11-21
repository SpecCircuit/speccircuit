from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

from fastapi.testclient import TestClient

import speccircuit_api.main as api_main
from speccircuit_api.bootstrap import build_container
from speccircuit_api.config import Settings
from speccircuit_api.demo import DEMO_PR_URL, DemoLlmProvider
from speccircuit_api.main import create_app
from speccircuit_core.behavior import BehaviorComparison, BehaviorComparisonSummary
from speccircuit_core.events import EventType, Recorder
from speccircuit_pr_review import PrReviewArtifactStore
from support.db import migrated_url

_EXPECTED_STEPS = [
    "completed",
    "completed",
    "completed",
    "completed",
    "completed",
    "completed",  # Verification runs headlessly; demo evidence is explicit non-pass
    "skipped",  # Reconciliation: no persistent program bound in this container
    "skipped",  # Publication: no persistent program bound in this container
    "completed",
]


def _settings(
    tmp_path,
    *,
    max_blast_radius: int = 1_000,
    demo_mode: bool = True,
    tool_call_budget: int = 4,
) -> Settings:
    return Settings(
        database_url=migrated_url(tmp_path / 'api.sqlite'),
        knowledge_vault_path=tmp_path / "knowledge",
        demo_mode=demo_mode,
        allowed_pr_hosts=("demo.local",),
        max_blast_radius=max_blast_radius,
        max_source_files=10,
        max_turns=4,
        tool_call_budget=tool_call_budget,
    )


def _submit(client: TestClient, *, force: bool = False) -> dict[str, object]:
    response = client.post("/api/runs", json={"pr_url": DEMO_PR_URL, "force": force})
    assert response.status_code == 202
    run_id = response.json()["id"]
    detail = client.get(f"/api/runs/{run_id}")
    assert detail.status_code == 200
    return detail.json()


def test_health_submit_list_detail_cost_duplicates_and_force(tmp_path) -> None:
    container = build_container(_settings(tmp_path))
    app = create_app(container)

    with TestClient(app) as client:
        for path in ("/health", "/api/health"):
            response = client.get(path)
            assert response.status_code == 200
            body = response.json()
            assert body["review_ready"] is True
            assert body["demo_mode"] is True
            assert body["config"]["temperature"] == 0.0
            assert body["config"]["min_evidence_calls"] == 0
            assert body["config"]["max_gate_retries"] == 3
            serialized = json.dumps(body).casefold()
            assert "api_key" not in serialized
            assert "token" not in serialized
            assert str(tmp_path) not in serialized

        detail = _submit(client)
        assert detail["status"] == "completed"
        assert detail["pr_url"] == DEMO_PR_URL
        assert detail["metadata"] == {
            "pull_request_id": "1",
            "repository": "DEMO/sample",
            "title": "Use the shared calculation helper",
            "author": "demo-developer",
            "source_branch": "feature/shared-helper",
            "target_branch": "main",
            "source_revision": "a" * 40,
            "target_revision": "b" * 40,
        }
        assert [step["status"] for step in detail["steps"]] == _EXPECTED_STEPS
        assert len(detail["findings"]) >= 1
        assert detail["findings"][0]["description"]
        assert detail["findings"][0]["explanation"]
        comparison_summary = detail["behavior_comparison"]
        assert comparison_summary["comparison_id"].startswith("comparison_")
        assert len(comparison_summary["content_sha"]) == 64
        assert comparison_summary == {
            "comparison_id": comparison_summary["comparison_id"],
            "content_sha": comparison_summary["content_sha"],
            "base_sha": "b" * 40,
            "head_sha": "a" * 40,
            "status": "complete",
            "item_count": 1,
            "counts": {
                "modified_behaviors": 1,
                "added_behaviors": 0,
                "removed_behaviors": 0,
                "uncertain_behaviors": 0,
            },
            "schema_version": 1,
            "format": "drakon_text_v1",
        }

        listed = client.get("/api/runs")
        assert listed.status_code == 200
        assert [run["id"] for run in listed.json()] == [detail["id"]]
        assert listed.json()[0]["behavior_comparison"] == comparison_summary

        comparison_response = client.get(
            f"/api/runs/{detail['id']}/behavior-comparison"
        )
        assert comparison_response.status_code == 200
        comparison_body = comparison_response.json()
        assert comparison_body["state"] == "available"
        assert comparison_body["runId"] == detail["id"]
        comparison = comparison_body["comparison"]
        assert comparison["schemaVersion"] == 1
        assert comparison["baseSha"] == "b" * 40
        assert comparison["headSha"] == "a" * 40
        modified = comparison["behaviors"][0]
        assert modified["classification"] == "behavior_modified"
        assert modified["textProjection"]["format"] == "drakon_text_v1"
        assert all(
            modified["textProjection"][field]
            for field in ("before", "changes", "after")
        )

        costs = client.get("/api/cost")
        assert costs.status_code == 200
        assert costs.json()["rows"]
        assert costs.json()["total_usd"] > 0
        row = costs.json()["rows"][0]
        assert set(row) == {
            "run_id",
            "step",
            "skill",
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "total_tokens",
            "cost_usd",
            "cost_source",
        }
        assert row["total_tokens"] == (
            row["input_tokens"]
            + row["output_tokens"]
            + row["cache_read_tokens"]
            + row["cache_write_tokens"]
        )

        events = client.get(f"/api/runs/{detail['id']}/events").json()
        event_types = {event["type"] for event in events}
        assert {
            "cache_miss",
            "cache_written",
            "graph_built",
            "graph_node_read",
            "behavior_comparison_recorded",
            "tool_use",
            "tokens_used",
            "knowledge_written",
        } <= event_types
        comparison_event = next(
            event
            for event in events
            if event["type"] == "behavior_comparison_recorded"
        )
        assert comparison_event["payload"]["status"] == "complete"
        assert comparison_event["payload"]["item_count"] == 1
        assert comparison_event["payload"]["counts"]["modified_behaviors"] == 1
        assert comparison_event["payload"] == comparison_summary
        serialized_events = json.dumps(events)
        for raw_artifact_content in (
            "export function total",
            "return calculate(value);",
            "Return original total",
            "Return the value increased by one",
            '"behaviors"',
            '"textProjection"',
            '"sourceRefs"',
        ):
            assert raw_artifact_content not in serialized_events

        duplicate = client.post("/api/runs", json={"pr_url": DEMO_PR_URL})
        assert duplicate.status_code == 202
        assert duplicate.json()["id"] == detail["id"]

        forced = _submit(client, force=True)
        assert forced["id"] != detail["id"]
        assert forced["status"] == "completed"
        forced_events = client.get(f"/api/runs/{forced['id']}/events").json()
        assert not any(event["type"].startswith("cache_") for event in forced_events)
        assert [run["id"] for run in client.get("/api/runs").json()] == [
            forced["id"],
            detail["id"],
        ]


def test_a_submission_reuses_a_run_only_while_the_head_is_the_one_it_reviewed(
    tmp_path, monkeypatch
) -> None:
    container = build_container(_settings(tmp_path))
    app = create_app(container)

    with TestClient(app) as client:
        first = _submit(client)
        heads = iter([None, "a" * 40, "c" * 40])
        monkeypatch.setattr(container, "pull_request_head", lambda _url: next(heads))

        unreadable = client.post("/api/runs", json={"pr_url": DEMO_PR_URL})
        unchanged = client.post("/api/runs", json={"pr_url": DEMO_PR_URL})
        pushed = client.post("/api/runs", json={"pr_url": DEMO_PR_URL})

        assert unreadable.json()["id"] == first["id"]
        assert unchanged.json()["id"] == first["id"]
        new_id = pushed.json()["id"]
        assert new_id != first["id"]
        assert container.projections.get_run(new_id)["inputs"]["use_result_cache"] is True


def test_submission_is_durable_and_same_url_admission_is_serialized(
    tmp_path, monkeypatch
) -> None:
    container = build_container(_settings(tmp_path))
    app = create_app(container)
    monkeypatch.setattr(api_main, "_start_review", lambda *_args, **_kwargs: None)

    with TestClient(app) as client:
        def submit() -> dict[str, object]:
            response = client.post("/api/runs", json={"pr_url": DEMO_PR_URL})
            assert response.status_code == 202
            return response.json()

        with ThreadPoolExecutor(max_workers=2) as executor:
            submissions = list(executor.map(lambda _index: submit(), range(2)))

        assert submissions[0]["id"] == submissions[1]["id"]
        assert submissions[0]["status"] == "queued"
        assert submissions[0]["behavior_comparison"] is None
        run_id = str(submissions[0]["id"])
        pending = client.get(f"/api/runs/{run_id}/behavior-comparison")
        assert pending.status_code == 200
        assert pending.json() == {
            "state": "pending",
            "runId": run_id,
            "comparison": None,
        }
        assert client.get("/api/runs/unknown/behavior-comparison").status_code == 404
        events = container.event_store.read(run_id)
        assert [str(event.type) for event in events] == [EventType.RUN_ADMITTED]
        assert container.projections.get_run(run_id)["status"] == "queued"


def test_behavior_comparison_hides_the_superseded_artifact_while_the_step_reruns(
    tmp_path,
) -> None:
    """A re-run writes its replacement last, so the old artifact outlives the step start."""

    container = build_container(_settings(tmp_path))
    with TestClient(create_app(container)) as client:
        run_id = _submit(client)["id"]
        assert (
            client.get(f"/api/runs/{run_id}/behavior-comparison").json()["state"]
            == "available"
        )

        # Exactly the state behind the stale panel: step 4 running, previous artifact still
        # on disk because the re-run has not reached its save yet.
        Recorder(container.event_store, run_id, "flow").record(
            EventType.STEP_STARTED, {"step": 4, "name": "Behavior comparison"}
        )
        container.catch_up()
        with PrReviewArtifactStore(container.database_path) as artifacts:
            assert artifacts.load_behavior_comparison(run_id) is not None

        in_flight = client.get(f"/api/runs/{run_id}/behavior-comparison")
        assert in_flight.status_code == 200
        assert in_flight.json() == {"state": "pending", "runId": run_id, "comparison": None}

        # Once the step completes, the artifact is current again and is served.
        Recorder(container.event_store, run_id, "flow").record(
            EventType.STEP_COMPLETED,
            {"step": 4, "name": "Behavior comparison", "output": {}},
        )
        container.catch_up()
        assert (
            client.get(f"/api/runs/{run_id}/behavior-comparison").json()["state"]
            == "available"
        )


def test_behavior_comparison_is_run_scoped_and_fails_closed(tmp_path) -> None:
    container = build_container(_settings(tmp_path))
    app = create_app(container)

    with TestClient(app) as client:
        completed = _submit(client)
        available = client.get(
            f"/api/runs/{completed['id']}/behavior-comparison"
        ).json()
        assert available["state"] == "available"

        legacy = Recorder(container.event_store, "legacy-run", "test")
        legacy.record(
            EventType.RUN_ADMITTED,
            {
                "flow_name": "pr-review-speccircuit-v2",
                "inputs": {"pr_url": DEMO_PR_URL},
            },
        )
        legacy.record(EventType.RUN_COMPLETED, {})
        container.catch_up()
        not_analyzed = client.get("/api/runs/legacy-run/behavior-comparison")
        assert not_analyzed.status_code == 200
        assert not_analyzed.json() == {
            "state": "not_analyzed",
            "runId": "legacy-run",
            "comparison": None,
        }

        failed_comparison = BehaviorComparison(
            id="comparison_failed",
            repository="DEMO/sample",
            base_sha="b" * 40,
            head_sha="a" * 40,
            status="failed",
            summary=BehaviorComparisonSummary(
                modified_behaviors=0,
                added_behaviors=0,
                removed_behaviors=0,
                uncertain_behaviors=0,
            ),
            behaviors=(),
            coverage_notes=("Behavior reconstruction failed.",),
        )
        with PrReviewArtifactStore(container.database_path) as artifacts:
            artifacts.save_behavior_comparison("legacy-run", failed_comparison)
        failed = client.get("/api/runs/legacy-run/behavior-comparison")
        assert failed.status_code == 200
        assert failed.json()["state"] == "failed"
        assert failed.json()["comparison"]["status"] == "failed"

        with sqlite3.connect(container.database_path) as connection:
            connection.execute(
                """
                UPDATE pr_review_behavior_comparisons
                SET content_sha = ?
                WHERE run_id = ?
                """,
                ("0" * 64, "legacy-run"),
            )
        corrupt = client.get("/api/runs/legacy-run/behavior-comparison")
        assert corrupt.status_code == 500
        assert corrupt.json() == {
            "detail": "Behavior comparison artifact is invalid."
        }


def test_behavior_feedback_submit_read_persist_and_isolate(tmp_path) -> None:
    settings = _settings(tmp_path)
    container = build_container(settings)
    app = create_app(container)

    with TestClient(app) as client:
        completed = _submit(client)
        run_id = completed["id"]
        comparison_response = client.get(
            f"/api/runs/{run_id}/behavior-comparison"
        ).json()
        comparison = comparison_response["comparison"]
        identity = {
            "schemaVersion": 1,
            "comparisonId": comparison["id"],
            "comparisonContentSha": completed["behavior_comparison"][
                "content_sha"
            ],
            "baseSha": comparison["baseSha"],
            "headSha": comparison["headSha"],
        }
        feedback_url = f"/api/runs/{run_id}/behavior-comparison/feedback"

        initial = client.get(feedback_url)
        assert initial.status_code == 200
        assert initial.json() == {
            **identity,
            "runId": run_id,
            "feedback": [],
        }

        payload = {
            **identity,
            "behaviorReviewId": comparison["behaviors"][0]["id"],
            "verdict": "partially_correct",
            "correction": "The retry limit also changed.",
            "comment": "The payment path was otherwise helpful.",
        }
        submitted = client.post(feedback_url, json=payload)
        assert submitted.status_code == 201
        saved = submitted.json()["feedback"]
        assert len(saved) == 1
        assert saved[0] == {
            "schemaVersion": 1,
            "id": saved[0]["id"],
            "runId": run_id,
            "comparisonId": comparison["id"],
            "comparisonContentSha": identity["comparisonContentSha"],
            "baseSha": comparison["baseSha"],
            "headSha": comparison["headSha"],
            "behaviorReviewId": comparison["behaviors"][0]["id"],
            "verdict": "partially_correct",
            "correction": "The retry limit also changed.",
            "comment": "The payment path was otherwise helpful.",
            "createdAt": saved[0]["createdAt"],
        }
        assert client.get(feedback_url).json()["feedback"] == saved

        other = _submit(client, force=True)
        other_feedback = client.get(
            f"/api/runs/{other['id']}/behavior-comparison/feedback"
        )
        assert other_feedback.status_code == 200
        assert other_feedback.json()["comparisonId"] == comparison["id"]
        assert other_feedback.json()["feedback"] == []

    container.close()
    reopened = build_container(settings)
    with TestClient(create_app(reopened)) as client:
        assert client.get(feedback_url).json()["feedback"] == saved


def test_behavior_feedback_rejects_malformed_stale_and_wrong_item_payloads(
    tmp_path,
) -> None:
    container = build_container(_settings(tmp_path))
    with TestClient(create_app(container)) as client:
        completed = _submit(client)
        run_id = completed["id"]
        comparison = client.get(
            f"/api/runs/{run_id}/behavior-comparison"
        ).json()["comparison"]
        url = f"/api/runs/{run_id}/behavior-comparison/feedback"
        valid = {
            "schemaVersion": 1,
            "comparisonId": comparison["id"],
            "comparisonContentSha": completed["behavior_comparison"][
                "content_sha"
            ],
            "baseSha": comparison["baseSha"],
            "headSha": comparison["headSha"],
            "verdict": "helpful_correct",
        }

        for malformed in (
            {**valid, "schemaVersion": "1"},
            {**valid, "verdict": "mostly_correct"},
            {**valid, "comment": ""},
            {**valid, "unexpected": True},
        ):
            assert client.post(url, json=malformed).status_code == 422
        assert client.post(
            url, json={**valid, "behaviorReviewId": "missing_item"}
        ).status_code == 422
        stale = client.post(
            url,
            json={**valid, "comparisonContentSha": "0" * 64},
        )
        assert stale.status_code == 409
        assert "reload" in stale.json()["detail"].casefold()
        assert client.get(
            "/api/runs/unknown/behavior-comparison/feedback"
        ).status_code == 404
        assert client.post(
            "/api/runs/unknown/behavior-comparison/feedback", json=valid
        ).status_code == 404


def test_restart_recovery_for_admitted_and_running_runs(tmp_path) -> None:
    settings = _settings(tmp_path)
    original = build_container(settings)
    inputs = {"pr_url": DEMO_PR_URL, "use_result_cache": True}
    for run_id in ("admitted-run", "running-run"):
        Recorder(original.event_store, run_id, "api").record(
            EventType.RUN_ADMITTED,
            {"flow_name": "pr-review-speccircuit-v3", "inputs": inputs},
        )
    Recorder(original.event_store, "running-run", "flow").record(
        EventType.RUN_STARTED,
        {
            "flow_name": "pr-review-speccircuit-v3",
            "inputs": inputs,
            "step_names": [
                "Collect PR Metadata",
                "Fetch Revision Snapshots",
                "Blast Radius",
                "Behavior comparison",
                "Code review",
                "Verification",
                "Reconciliation",
                "Publication",
                "Complete",
            ],
        },
    )
    original.close()

    recovered = build_container(settings)
    with TestClient(create_app(recovered)) as client:
        admitted_state = client.get("/api/runs/admitted-run").json()
        running_state = client.get("/api/runs/running-run").json()
        assert admitted_state["status"] == "interrupted"
        assert admitted_state["recoverable"] is True
        assert running_state["status"] == "interrupted"
        assert running_state["recoverable"] is True
        assert [
            event["type"]
            for event in client.get("/api/runs/running-run/events").json()
        ].count("run_interrupted") == 1

        assert client.post("/api/runs/admitted-run/recover").status_code == 202
        assert client.get("/api/runs/admitted-run").json()["status"] == "completed"

        assert client.post("/api/runs/running-run/recover").status_code == 202
        assert client.get("/api/runs/running-run").json()["status"] == "completed"
        types = [
            event["type"]
            for event in client.get("/api/runs/running-run/events").json()
        ]
        assert types.count("run_started") == 1
        assert types.count("flow_resumed") == 1
        assert client.post("/api/runs/running-run/recover").status_code == 409


def test_failed_prestart_admission_can_be_retried(tmp_path) -> None:
    container = build_container(_settings(tmp_path))
    inputs = {"pr_url": DEMO_PR_URL, "use_result_cache": True}
    recorder = Recorder(container.event_store, "prestart-failed", "api")
    recorder.record(
        EventType.RUN_ADMITTED,
        {"flow_name": "pr-review-speccircuit-v3", "inputs": inputs},
    )
    recorder.record(EventType.RUN_FAILED, {"error": "orchestrator_setup_failed"})
    container.catch_up()

    with TestClient(create_app(container)) as client:
        accepted = client.post("/api/runs/prestart-failed/retry")
        assert accepted.status_code == 202
        assert client.get("/api/runs/prestart-failed").json()["status"] == "completed"
        events = client.get("/api/runs/prestart-failed/events").json()
        assert [event["type"] for event in events].count("run_started") == 1


def test_retry_setup_failure_records_a_new_terminal_event(
    tmp_path, monkeypatch
) -> None:
    container = build_container(_settings(tmp_path))
    inputs = {"pr_url": DEMO_PR_URL, "use_result_cache": True}
    recorder = Recorder(container.event_store, "retry-setup-failed", "api")
    recorder.record(
        EventType.RUN_ADMITTED,
        {"flow_name": "pr-review-speccircuit-v3", "inputs": inputs},
    )
    recorder.record(EventType.RUN_FAILED, {"error": "orchestrator_setup_failed"})
    container.catch_up()

    original_managed = container.managed_orchestrator
    calls = 0

    @contextmanager
    def fail_second_setup(run_id):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("sensitive provider setup detail")
        with original_managed(run_id) as orchestrator:
            yield orchestrator

    monkeypatch.setattr(container, "managed_orchestrator", fail_second_setup)
    with TestClient(create_app(container)) as client:
        accepted = client.post("/api/runs/retry-setup-failed/retry")
        assert accepted.status_code == 202
        assert client.get("/api/runs/retry-setup-failed").json()["status"] == "failed"
        events = client.get("/api/runs/retry-setup-failed/events").json()
        assert [event["type"] for event in events][-2:] == [
            "flow_resumed",
            "run_failed",
        ]
        assert events[-1]["payload"] == {"error": "orchestrator_retry_failed"}
        assert "sensitive provider setup detail" not in json.dumps(events)


def test_retry_endpoint_guards(tmp_path) -> None:
    app = create_app(build_container(_settings(tmp_path)))
    with TestClient(app) as client:
        assert client.post("/api/runs/unknown/retry").status_code == 404

        completed = _submit(client)
        assert completed["status"] == "completed"
        conflict = client.post(f"/api/runs/{completed['id']}/retry")
        assert conflict.status_code == 409


def test_retry_endpoint_rejects_aborted_run(tmp_path) -> None:
    app = create_app(build_container(_settings(tmp_path, max_blast_radius=0)))
    with TestClient(app) as client:
        paused = _submit(client)
        assert paused["status"] == "paused"
        request_id = client.get("/api/attention").json()[0]["request_id"]
        aborted = client.post(
            f"/api/attention/{request_id}/decision", json={"decision": "abort"}
        )
        assert aborted.status_code == 202
        run = client.get(f"/api/runs/{paused['id']}").json()
        assert run["status"] == "failed"
        # An aborted run projects as "failed" but must not be retryable.
        assert client.post(f"/api/runs/{paused['id']}/retry").status_code == 409


_BEHAVIOR_STEP = "Behavior comparison"


def test_step_rerun_endpoint_reruns_behavior_and_complete(tmp_path) -> None:
    app = create_app(build_container(_settings(tmp_path)))
    with TestClient(app) as client:
        completed = _submit(client)
        assert completed["status"] == "completed"
        run_id = completed["id"]
        # The gap this endpoint fills: the run is terminal-clean, so /retry refuses it.
        assert client.post(f"/api/runs/{run_id}/retry").status_code == 409

        accepted = client.post(
            f"/api/runs/{run_id}/steps/{_BEHAVIOR_STEP}/rerun",
            json={"max_behavior_prompt_chars": 240_000, "max_behavior_candidates": 12},
        )
        assert accepted.status_code == 202
        # Must already read "running": a stale terminal status stops the client polling
        # before the re-run streams, the same reason /retry flips synchronously.
        assert accepted.json()["status"] == "running"

        detail = client.get(f"/api/runs/{run_id}").json()
        assert detail["status"] == "completed"
        assert [step["status"] for step in detail["steps"]] == _EXPECTED_STEPS

        events = client.get(f"/api/runs/{run_id}/events").json()
        types = [event["type"] for event in events]
        assert types.count("flow_resumed") == 1
        assert types.count("human_decision") == 1
        assert types.count("run_completed") == 2
        # Exactly two steps ran a second time: the behavior comparison and the summary
        # that quotes it. Every other step replayed its stored output.
        started = [
            event["payload"]["step"] for event in events if event["type"] == "step_started"
        ]
        assert sorted(step for step in set(started) if started.count(step) > 1) == [4, 9]


def test_step_rerun_endpoint_guards(tmp_path) -> None:
    app = create_app(build_container(_settings(tmp_path)))
    with TestClient(app) as client:
        assert (
            client.post(f"/api/runs/unknown/steps/{_BEHAVIOR_STEP}/rerun", json={}).status_code
            == 404
        )

        completed = _submit(client)
        run_id = completed["id"]
        # Earlier steps feed later ones their artifacts, so only the behavior comparison
        # and the code review (for named units, with a boost) can be re-run.
        for step_name in ("Blast Radius", "Complete"):
            refused = client.post(f"/api/runs/{run_id}/steps/{step_name}/rerun", json={})
            assert refused.status_code == 409
            assert "Only the behavior comparison and code review steps" in (
                refused.json()["detail"]
            )
        assert (
            client.post(f"/api/runs/{run_id}/steps/Code review/rerun", json={}).status_code
            == 422
        )

        # Both bounds are rejected before any background work starts.
        for body in (
            {"max_behavior_prompt_chars": 0},
            {"max_behavior_prompt_chars": 1_000_001},
            {"max_behavior_candidates": 0},
            {"max_behavior_candidates": 65},
            {"model": "attacker-chosen"},
        ):
            rejected = client.post(
                f"/api/runs/{run_id}/steps/{_BEHAVIOR_STEP}/rerun", json=body
            )
            assert rejected.status_code == 422

        # An omitted override keeps the server's configured value.
        assert (
            client.post(
                f"/api/runs/{run_id}/steps/{_BEHAVIOR_STEP}/rerun", json={}
            ).status_code
            == 202
        )


def test_code_review_rerun_boosts_named_units_and_replaces_the_findings(tmp_path) -> None:
    app = create_app(build_container(_settings(tmp_path)))
    with TestClient(app) as client:
        run_id = _submit(client)["id"]
        before = client.get(f"/api/runs/{run_id}").json()
        assert before["findings"]
        review_url = f"/api/runs/{run_id}/steps/Code review/rerun"
        for body in (
            {"boost_units": ["web"]},
            {"boost_tool_calls": 5},
            {"boost_units": [], "boost_tool_calls": 5},
            {"boost_units": ["web"], "boost_tool_calls": 0},
            {"boost_units": ["web"], "boost_tool_calls": 101},
            {"boost_units": ["web"], "boost_tool_calls": 5, "max_behavior_candidates": 3},
        ):
            assert client.post(review_url, json=body).status_code == 422, body
        assert (
            client.post(
                f"/api/runs/{run_id}/steps/{_BEHAVIOR_STEP}/rerun",
                json={"boost_units": ["web"], "boost_tool_calls": 5},
            ).status_code
            == 422
        )

        accepted = client.post(
            review_url, json={"boost_units": ["unknown unit"], "boost_tool_calls": 7}
        )

        assert accepted.status_code == 202
        after = client.get(f"/api/runs/{run_id}").json()
        assert after["status"] == "completed"
        assert len(after["findings"]) == len(before["findings"])
        events = client.get(f"/api/runs/{run_id}/events").json()
        decisions = [event for event in events if event["type"] == "human_decision"]
        assert decisions[-1]["payload"]["adjustments"] == {
            "review_unit_boost": {"units": ["unknown unit"], "extra_tool_calls": 7}
        }
        reviews = [event for event in events if event["type"] == "review_result"]
        assert len(reviews) == 2


def test_step_rerun_endpoint_rejects_aborted_run(tmp_path) -> None:
    app = create_app(build_container(_settings(tmp_path, max_blast_radius=0)))
    with TestClient(app) as client:
        paused = _submit(client)
        assert paused["status"] == "paused"
        # A nonterminal run has nothing to re-run yet.
        assert (
            client.post(
                f"/api/runs/{paused['id']}/steps/{_BEHAVIOR_STEP}/rerun", json={}
            ).status_code
            == 409
        )

        request_id = client.get("/api/attention").json()[0]["request_id"]
        client.post(f"/api/attention/{request_id}/decision", json={"decision": "abort"})
        assert client.get(f"/api/runs/{paused['id']}").json()["status"] == "failed"

        # An aborted run projects as "failed" but must not re-run a step either.
        refused = client.post(
            f"/api/runs/{paused['id']}/steps/{_BEHAVIOR_STEP}/rerun", json={}
        )
        assert refused.status_code == 409
        assert "aborted" in refused.json()["detail"]


def test_step_rerun_endpoint_requires_review_ready(tmp_path) -> None:
    container = build_container(_settings(tmp_path))
    with TestClient(create_app(container)) as client:
        run_id = _submit(client)["id"]
        container.review_ready = False
        container.unavailability_reason = "Review service unavailable: missing config."

        response = client.post(
            f"/api/runs/{run_id}/steps/{_BEHAVIOR_STEP}/rerun", json={}
        )
        assert response.status_code == 503
        assert response.json()["detail"] == container.unavailability_reason


def test_step_rerun_setup_failure_records_a_sanitized_terminal_event(
    tmp_path, monkeypatch
) -> None:
    container = build_container(_settings(tmp_path))
    original_managed = container.managed_orchestrator
    calls = 0

    @contextmanager
    def fail_background_setup(run_id, *, config_overrides=None):
        nonlocal calls
        calls += 1
        # The endpoint opens one orchestrator; the background task opens the next.
        if calls == 2:
            raise RuntimeError("sensitive provider setup detail")
        with original_managed(run_id, config_overrides=config_overrides) as orchestrator:
            yield orchestrator

    with TestClient(create_app(container)) as client:
        run_id = _submit(client)["id"]
        monkeypatch.setattr(container, "managed_orchestrator", fail_background_setup)

        accepted = client.post(
            f"/api/runs/{run_id}/steps/{_BEHAVIOR_STEP}/rerun", json={}
        )
        assert accepted.status_code == 202
        assert client.get(f"/api/runs/{run_id}").json()["status"] == "failed"
        events = client.get(f"/api/runs/{run_id}/events").json()
        assert events[-1]["payload"] == {"error": "orchestrator_step_rerun_failed"}
        assert "sensitive provider setup detail" not in json.dumps(events)


def test_retry_endpoint_flips_status_to_running_synchronously(tmp_path, monkeypatch) -> None:
    # A zero tool budget forces an answer-only final turn at once, and a provider that
    # only ever calls tools fails it and its repair turn, so step 5 fails
    # deterministically.
    explore = DemoLlmProvider.complete

    def only_call_tools(self, request, context):
        self._turn = 0
        return explore(self, request, context)

    monkeypatch.setattr(DemoLlmProvider, "complete", only_call_tools)
    app = create_app(build_container(_settings(tmp_path, tool_call_budget=0)))
    with TestClient(app) as client:
        failed = _submit(client)
        assert failed["status"] == "failed"
        assert failed["steps"][4]["status"] == "failed"

        # The retry response must already report "running": the client refetches the
        # run the instant this POST returns, and a stale "failed" (terminal) status
        # would stop every poll and close the event WebSocket before the re-run streams.
        accepted = client.post(f"/api/runs/{failed['id']}/retry")
        assert accepted.status_code == 202
        assert accepted.json()["status"] == "running"
        assert client.get(f"/api/runs/{failed['id']}").json()["status"] in {
            "running",
            "failed",
        }

        events = client.get(f"/api/runs/{failed['id']}/events").json()
        types = [event["type"] for event in events]
        # Exactly one retry marker; the run re-executed from the failed step.
        assert types.count("flow_resumed") == 1
        assert types.count("run_started") == 1


def test_event_after_sequence_and_websocket_replay(tmp_path) -> None:
    app = create_app(build_container(_settings(tmp_path)))

    with TestClient(app) as client:
        detail = _submit(client)
        all_events = client.get(f"/api/runs/{detail['id']}/events").json()
        after_seq = all_events[len(all_events) // 2]["seq"]
        later = client.get(
            f"/api/runs/{detail['id']}/events", params={"after_seq": after_seq}
        )
        assert later.status_code == 200
        assert later.json() == [event for event in all_events if event["seq"] > after_seq]

        replayed: list[dict[str, object]] = []
        with client.websocket_connect(f"/api/runs/{detail['id']}/events?after_seq=0") as socket:
            while not replayed or replayed[-1]["type"] != "run_completed":
                replayed.append(socket.receive_json())
        assert [event["seq"] for event in replayed] == list(range(1, len(replayed) + 1))
        assert replayed[-1]["type"] == "run_completed"

        assert client.get("/api/runs/unknown/events").status_code == 404


def test_pause_adjust_resume_abort_and_safe_attention_errors(tmp_path) -> None:
    app = create_app(build_container(_settings(tmp_path, max_blast_radius=0)))

    with TestClient(app) as client:
        paused = _submit(client)
        assert paused["status"] == "paused"
        queue = client.get("/api/attention").json()
        assert len(queue) == 1
        assert queue[0]["run_id"] == paused["id"]
        request_id = queue[0]["request_id"]

        decision = client.post(
            f"/api/attention/{request_id}/decision",
            json={"decision": "adjust", "adjustment": "Continue with focused review."},
        )
        assert decision.status_code == 202
        assert decision.json()["status"] == "accepted"
        completed = client.get(f"/api/runs/{paused['id']}").json()
        assert completed["status"] == "completed"
        assert client.get("/api/attention").json() == []
        resolved = client.get("/api/attention", params={"status": "resolved"}).json()
        assert resolved[0]["adjustments"] == {"note": "Continue with focused review."}
        assert client.post(
            f"/api/attention/{request_id}/decision", json={"decision": "resume"}
        ).status_code == 409

        resume_paused = _submit(client, force=True)
        resume_request = client.get("/api/attention").json()[0]
        resumed = client.post(
            f"/api/attention/{resume_request['request_id']}/decision",
            json={"decision": "resume"},
        )
        assert resumed.status_code == 202
        assert client.get(f"/api/runs/{resume_paused['id']}").json()["status"] == "completed"

        abort_paused = _submit(client, force=True)
        assert abort_paused["status"] == "paused"
        abort_request = client.get("/api/attention").json()[0]
        aborted = client.post(
            f"/api/attention/{abort_request['request_id']}/decision",
            json={"decision": "abort"},
        )
        assert aborted.status_code == 202
        assert client.get(f"/api/runs/{abort_paused['id']}").json()["status"] == "failed"

        unknown = client.post(
            "/api/attention/not-a-request/decision", json={"decision": "resume"}
        )
        assert unknown.status_code == 404
        assert client.get("/api/attention", params={"status": "unsafe"}).status_code == 422


def test_submit_host_allowlist_default_denies_before_admission(tmp_path) -> None:
    settings = _settings(tmp_path).model_copy(update={"allowed_pr_hosts": ()})
    container = build_container(settings)
    with TestClient(create_app(container)) as client:
        health = client.get("/api/health").json()
        assert health["review_ready"] is False
        assert "PR host allowlist" in health["unavailability_reason"]
        response = client.post("/api/runs", json={"pr_url": DEMO_PR_URL})
        assert response.status_code == 422
        assert container.event_store.read_all() == []
        assert health["pr_host_allowlist"] == {"source": "none", "hosts": []}


def test_submit_host_allowlist_derives_the_configured_provider_host(tmp_path) -> None:
    settings = Settings(
        database_url=migrated_url(tmp_path / 'api.sqlite'),
        knowledge_vault_path=tmp_path / "knowledge",
        demo_mode=False,
        bitbucket_base_url="https://bitbucket.example.test",
        bitbucket_token="bb-token",
        azure_foundry_base_url="http://127.0.0.1:8765/claude",
        azure_foundry_auth_mode="azure_cli",
    )
    assert settings.allowed_pr_hosts == ()
    container = build_container(settings)
    with TestClient(create_app(container)) as client:
        health = client.get("/api/health").json()
        assert health["review_ready"] is True
        assert health["pr_host_allowlist"] == {
            "source": "derived",
            "hosts": ["bitbucket.example.test"],
        }
        # Any other host is still refused before admission, with no event recorded.
        elsewhere = client.post(
            "/api/runs",
            json={"pr_url": "https://evil.example.test/projects/P/repos/r/pull-requests/1"},
        )
        assert elsewhere.status_code == 422
        assert container.event_store.read_all() == []


def test_submit_host_allowlist_defaults_to_exact_hosts_for_both_providers(tmp_path) -> None:
    for provider in ("bitbucket", "github"):
        settings = _settings(tmp_path / provider)
        settings = settings.model_copy(update={"vcs_provider": provider})
        container = build_container(settings)
        with TestClient(create_app(container)) as client:
            denied = client.post(
                "/api/runs",
                json={"pr_url": "https://unapproved.example.test/pull/1"},
            )
            assert denied.status_code == 422
            assert denied.json() == {"detail": "Pull request URL is not allowed."}
            assert container.event_store.read_all() == []

            allowed = client.post("/api/runs", json={"pr_url": DEMO_PR_URL})
            assert allowed.status_code == 202


def test_invalid_urls_create_no_events_and_missing_production_config_is_safe(tmp_path) -> None:
    demo_container = build_container(_settings(tmp_path / "demo"))
    demo_app = create_app(demo_container)

    with TestClient(demo_app) as client:
        for invalid in (
            "not-a-url",
            "https://user:password@demo.local/pull/1",
            f"{DEMO_PR_URL}?credential=unsafe",
            f"{DEMO_PR_URL}#fragment",
        ):
            response = client.post("/api/runs", json={"pr_url": invalid})
            assert response.status_code == 422
            assert "password" not in json.dumps(response.json()).casefold()
        assert demo_container.event_store.read_all() == []

    production = build_container(_settings(tmp_path / "production", demo_mode=False))
    production_app = create_app(production)
    with TestClient(production_app) as client:
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["review_ready"] is False
        unavailable = client.post("/api/runs", json={"pr_url": DEMO_PR_URL})
        assert unavailable.status_code == 503
        body = json.dumps(unavailable.json()).casefold()
        assert "token" not in body
        assert "key" not in body
        assert production.event_store.read_all() == []


def test_azure_cli_auth_mode_is_ready_without_api_key(tmp_path) -> None:
    settings = Settings(
        database_url=migrated_url(tmp_path / 'api.sqlite'),
        knowledge_vault_path=tmp_path / "knowledge",
        demo_mode=False,
        allowed_pr_hosts=("bitbucket.example.test",),
        bitbucket_base_url="https://bitbucket.example.test",
        bitbucket_token="bb-token",
        azure_foundry_base_url="http://127.0.0.1:8765/claude",
        azure_foundry_auth_mode="azure_cli",
    )
    container = build_container(settings)
    app = create_app(container)
    with TestClient(app) as client:
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["review_ready"] is True


def test_api_key_auth_mode_requires_key(tmp_path) -> None:
    settings = Settings(
        database_url=migrated_url(tmp_path / 'api.sqlite'),
        knowledge_vault_path=tmp_path / "knowledge",
        demo_mode=False,
        bitbucket_base_url="https://bitbucket.example.test",
        bitbucket_token="bb-token",
        azure_foundry_base_url="http://127.0.0.1:8765/claude",
        azure_foundry_auth_mode="api_key",
    )
    container = build_container(settings)
    app = create_app(container)
    with TestClient(app) as client:
        assert client.get("/api/health").json()["review_ready"] is False


def test_projection_rebuild_preserves_endpoint_results(tmp_path) -> None:
    container = build_container(_settings(tmp_path))
    app = create_app(container)

    with TestClient(app) as client:
        detail = _submit(client)
        before_list = client.get("/api/runs").json()
        before_detail = client.get(f"/api/runs/{detail['id']}").json()
        before_cost = client.get("/api/cost").json()

        event_count = len(container.event_store.read_all())
        assert container.projections.rebuild(container.event_store) == event_count

        assert client.get("/api/runs").json() == before_list
        assert client.get(f"/api/runs/{detail['id']}").json() == before_detail
        assert client.get("/api/cost").json() == before_cost


def test_github_configuration_makes_the_review_service_ready(tmp_path) -> None:
    settings = Settings(
        database_url=migrated_url(tmp_path / 'api.sqlite'),
        knowledge_vault_path=tmp_path / "knowledge",
        demo_mode=False,
        vcs_provider="github",
        allowed_pr_hosts=("github.com",),
        github_token="gh-token",
        azure_foundry_base_url="http://127.0.0.1:8765/claude",
        azure_foundry_auth_mode="azure_cli",
    )
    container = build_container(settings)
    try:
        assert container.review_ready is True
    finally:
        container.close()


def test_missing_github_token_names_github_not_bitbucket(tmp_path) -> None:
    """Bitbucket credentials must not make a GitHub deployment look configured."""

    settings = Settings(
        database_url=migrated_url(tmp_path / 'api.sqlite'),
        knowledge_vault_path=tmp_path / "knowledge",
        demo_mode=False,
        vcs_provider="github",
        bitbucket_base_url="https://stash.example.test/bitbucket",
        bitbucket_token="bb-token",
        azure_foundry_base_url="http://127.0.0.1:8765/claude",
        azure_foundry_auth_mode="azure_cli",
    )
    container = build_container(settings)
    try:
        assert container.review_ready is False
        assert "GitHub configuration" in (container.unavailability_reason or "")
        assert "bb-token" not in (container.unavailability_reason or "")
    finally:
        container.close()


def test_review_profiles_are_listed_and_picked_when_submitting(tmp_path) -> None:
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "demo.toml").write_text(
        'description = "Demo repos"\nmatch = ["demo.local/DEMO/*"]\ndepth = "fast"\n',
        encoding="utf-8",
    )
    (profiles / "careful.toml").write_text('extends = "demo"\ndepth = "thorough"\n')
    settings = _settings(tmp_path).model_copy(update={"review_profiles_dir": profiles})
    app = create_app(build_container(settings))
    with TestClient(app) as client:
        listing = client.get("/api/review-profiles").json()
        assert listing["error"] is None
        assert [profile["name"] for profile in listing["profiles"]] == ["careful", "demo"]
        assert listing["profiles"][1]["match"] == ["demo.local/DEMO/*"]

        assert (
            client.post(
                "/api/runs", json={"pr_url": DEMO_PR_URL, "review_profile": "missing"}
            ).status_code
            == 422
        )
        matched = _submit(client)
        picked = client.post(
            "/api/runs", json={"pr_url": DEMO_PR_URL, "review_profile": "careful"}
        )
        assert picked.status_code == 202
        # A different profile is a different review, not a duplicate of the matched one.
        assert picked.json()["id"] != matched["id"]
        events = client.get(f"/api/runs/{picked.json()['id']}/events").json()
        resolved = [event for event in events if event["type"] == "review_profile_resolved"]
        assert resolved[-1]["payload"]["summary"]["name"] == "careful"
        assert resolved[-1]["payload"]["summary"]["depth"] == "thorough"
        matched_events = client.get(f"/api/runs/{matched['id']}/events").json()
        assert [
            event["payload"]["summary"]["name"]
            for event in matched_events
            if event["type"] == "review_profile_resolved"
        ] == ["demo"]

    (profiles / "broken.toml").write_text("depth = [\n")
    with TestClient(create_app(build_container(settings))) as client:
        broken = client.get("/api/review-profiles").json()
        assert broken["profiles"] == []
        assert "broken.toml" in broken["error"]
