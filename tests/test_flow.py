from __future__ import annotations

import pytest

from speccircuit_core.events import EventType, Recorder, SQLiteEventStore
from speccircuit_core.flow import FlowDefinition, FlowEngine, FlowStep, StepOutcome
from speccircuit_core.policy import AttentionPolicy
from speccircuit_core.projections import ProjectionStore
from speccircuit_core.runtime import ReviewFailedError
from support.db import migrated_url


def test_resume_can_re_run_completed_steps_and_a_retry_repeats_them(tmp_path) -> None:
    store = SQLiteEventStore(migrated_url(tmp_path / "rerun.db"))
    calls: list[str] = []
    failures = [False, True, False]

    def collect(context):
        calls.append("collect")
        if failures.pop(0):
            raise RuntimeError("provider dropped the connection")
        return {"call": len(calls)}

    def gated(context):
        context.policy.check(context.recorder, blast_radius=11, step=context.step)
        calls.append("gated")
        return {"seen": context.outputs["Collect PR Metadata"]["call"]}

    definition = FlowDefinition(
        "review",
        (FlowStep("Collect PR Metadata", collect), FlowStep("Blast Radius", gated)),
    )
    engine = FlowEngine(store, AttentionPolicy(max_blast_radius=10))
    paused = engine.start(definition, {}, run_id="rerun")
    assert engine.open_request("rerun") == paused.request_id

    with pytest.raises(ValueError, match="outside the flow definition"):
        engine.resume(definition, "rerun", decision="resume", rerun_steps=(3,))
    assert engine.resume(definition, "rerun", rerun_steps=(1,)).status == "paused"

    failed = engine.resume(definition, "rerun", decision="resume", rerun_steps=(1,))
    assert failed.status == "failed" and failed.failed_step == 1
    assert engine.open_request("rerun") is None

    # The re-run is recorded with the resume, so a retry repeats step 1 instead of
    # replaying the output it produced before the pause.
    completed = engine.retry(definition, "rerun")
    assert completed.status == "completed"
    assert calls == ["collect", "collect", "collect", "gated"]
    resumed = [e.payload for e in store.read("rerun") if str(e.type) == EventType.FLOW_RESUMED]
    assert resumed[0]["rerun_steps"] == [1]
    outputs = [
        e.payload["output"]
        for e in store.read("rerun")
        if str(e.type) == EventType.STEP_COMPLETED and e.payload["name"] == "Blast Radius"
    ]
    assert outputs == [{"seen": 3}]


def test_attention_pause_resume_and_skipped_steps_are_durable(tmp_path) -> None:
    store = SQLiteEventStore(migrated_url(tmp_path / 'flow.db'))
    calls: list[str] = []

    def collect(context):
        calls.append("collect")
        return {"metadata": "ready"}

    def gated(context):
        assert context.outputs["Collect PR Metadata"] == {"metadata": "ready"}
        context.policy.check(context.recorder, blast_radius=11, step=context.step)
        calls.append("gated")
        return {"reviewed": True}

    definition = FlowDefinition(
        "review",
        (
            FlowStep("Collect PR Metadata", collect),
            FlowStep("Fetch Diff", lambda context: {}),
            FlowStep("Blast Radius", gated),
            FlowStep("Jira check", skipped_reason="not configured"),
            FlowStep("Code review", lambda context: {}),
            FlowStep("Verification", run=lambda context: StepOutcome.skipped("not configured")),
            FlowStep("Complete", lambda context: {}),
        ),
    )
    engine = FlowEngine(store, AttentionPolicy(max_blast_radius=10))

    paused = engine.start(definition, {"pr_url": "fixture"}, run_id="run-1")
    assert paused.status == "paused"
    assert paused.request_id
    assert calls == ["collect"]
    assert engine.resume(definition, "run-1").status == "paused"

    completed = engine.resume(
        definition,
        "run-1",
        decision="adjust",
        adjustments={"scope": "review carefully"},
    )
    assert completed.status == "completed"
    assert calls == ["collect", "gated"]
    assert engine.resume(definition, "run-1").status == "completed"

    events = store.read("run-1")
    event_types = [str(event.type) for event in events]
    assert event_types.count(EventType.ATTENTION_REQUESTED) == 1
    assert event_types.count(EventType.HUMAN_DECISION) == 1
    assert event_types.count(EventType.RUN_COMPLETED) == 1
    skipped = [event for event in events if str(event.type) == EventType.STEP_SKIPPED]
    assert [event.payload["step"] for event in skipped] == [4, 6]

    projections = ProjectionStore(migrated_url(tmp_path / 'projections.db'))
    projections.rebuild(store)
    assert [step["status"] for step in projections.list_steps("run-1")] == [
        "completed",
        "completed",
        "completed",
        "skipped",
        "completed",
        "skipped",
        "completed",
    ]
    projections.close()
    store.close()


def test_admitted_flow_starts_once_and_recovers_interrupted_work(tmp_path) -> None:
    store = SQLiteEventStore(migrated_url(tmp_path / 'admitted.db'))
    inputs = {"pr_url": "fixture", "use_result_cache": True}
    Recorder(store, "run-admitted", "api").record(
        EventType.RUN_ADMITTED,
        {"flow_name": "review", "inputs": inputs},
    )
    calls: list[str] = []
    definition = FlowDefinition(
        "review",
        (
            FlowStep("collect", lambda context: calls.append("collect") or {}),
            FlowStep("complete", lambda context: calls.append("complete") or {}),
        ),
    )
    engine = FlowEngine(store)

    assert engine.start_admitted(
        definition, inputs, run_id="run-admitted"
    ).status == "completed"
    assert calls == ["collect", "complete"]
    assert [str(event.type) for event in store.read("run-admitted")].count(
        EventType.RUN_STARTED
    ) == 1
    with pytest.raises(ValueError, match="unstarted admission"):
        engine.start_admitted(definition, inputs, run_id="run-admitted")

    Recorder(store, "run-interrupted", "api").record(
        EventType.RUN_ADMITTED,
        {"flow_name": "review", "inputs": inputs},
    )
    Recorder(store, "run-interrupted", "flow").record(
        EventType.RUN_STARTED,
        {
            "flow_name": "review",
            "inputs": inputs,
            "step_names": ["collect", "complete"],
        },
    )
    Recorder(store, "run-interrupted", "flow").record(
        EventType.STEP_STARTED, {"step": 1, "name": "collect"}
    )

    changed_definition = FlowDefinition(
        "review",
        (
            FlowStep("complete", lambda context: {}),
            FlowStep("collect", lambda context: {}),
        ),
    )
    before_rejected_recovery = list(store.read("run-interrupted"))
    with pytest.raises(
        ValueError, match="^flow definition does not match persisted run manifest$"
    ):
        engine.begin_recovery("run-interrupted", definition=changed_definition)
    assert list(store.read("run-interrupted")) == before_rejected_recovery

    assert engine.begin_recovery("run-interrupted", definition=definition) == "running"
    assert engine.continue_run(definition, "run-interrupted").status == "completed"
    recovered = [str(event.type) for event in store.read("run-interrupted")]
    assert recovered.count(EventType.RUN_STARTED) == 1
    assert recovered.count(EventType.FLOW_RESUMED) == 1
    store.close()


def test_admitted_flow_rejects_mismatched_inputs(tmp_path) -> None:
    store = SQLiteEventStore(migrated_url(tmp_path / 'mismatch.db'))
    Recorder(store, "run", "api").record(
        EventType.RUN_ADMITTED,
        {"flow_name": "review", "inputs": {"pr_url": "expected"}},
    )
    definition = FlowDefinition("review", (FlowStep("one", lambda context: {}),))
    with pytest.raises(ValueError, match="inputs do not match"):
        FlowEngine(store).start_admitted(
            definition, {"pr_url": "different"}, run_id="run"
        )
    store.close()


@pytest.mark.parametrize(
    "changed_definition",
    (
        FlowDefinition(
            "review",
            (
                FlowStep("renamed", lambda context: {}),
                FlowStep("complete", lambda context: {}),
            ),
        ),
        FlowDefinition(
            "review",
            (
                FlowStep("complete", lambda context: {}),
                FlowStep("gate", lambda context: {}),
            ),
        ),
        FlowDefinition(
            "changed-review",
            (
                FlowStep("gate", lambda context: {}),
                FlowStep("complete", lambda context: {}),
            ),
        ),
    ),
    ids=("step-name", "step-order", "flow-name"),
)
def test_resume_rejects_incompatible_definition_without_appending_events(
    tmp_path, changed_definition
) -> None:
    store = SQLiteEventStore(migrated_url(tmp_path / 'resume-manifest.db'))

    def gated(context):
        context.policy.check(context.recorder, blast_radius=2, step=context.step)

    definition = FlowDefinition(
        "review",
        (
            FlowStep("gate", gated),
            FlowStep("complete", lambda context: {}),
        ),
    )
    engine = FlowEngine(store, AttentionPolicy(max_blast_radius=1))
    paused = engine.start(definition, run_id="run-paused")
    before = list(store.read("run-paused"))

    with pytest.raises(
        ValueError, match="^flow definition does not match persisted run manifest$"
    ):
        engine.resume(
            changed_definition,
            "run-paused",
            decision="resume",
            request_id=paused.request_id,
        )

    assert list(store.read("run-paused")) == before
    store.close()


def test_step_exception_fails_run_terminally(tmp_path) -> None:
    store = SQLiteEventStore(migrated_url(tmp_path / 'failure.db'))

    def fail(context):
        raise RuntimeError("sensitive implementation detail")

    definition = FlowDefinition("failure", (FlowStep("fail", fail),))
    result = FlowEngine(store).start(definition, run_id="run-failed")

    assert result.status == "failed"
    assert result.failed_step == 1
    events = store.read("run-failed")
    assert [str(event.type) for event in events][-2:] == [
        EventType.STEP_FAILED,
        EventType.RUN_FAILED,
    ]
    assert "sensitive implementation detail" not in str(events[-1].payload)
    assert "sensitive implementation detail" not in str(events[-2].payload)
    assert FlowEngine(store).resume(definition, "run-failed") == result
    store.close()


def test_step_failure_records_sanitized_category_and_issues(tmp_path) -> None:
    store = SQLiteEventStore(migrated_url(tmp_path / 'categorized.db'))

    def fail(context):
        raise ReviewFailedError(
            "sensitive implementation detail",
            category="invalid_final_response",
            issues=("findings.0.confidence: Field required",),
        )

    definition = FlowDefinition("failure", (FlowStep("fail", fail),))
    FlowEngine(store).start(definition, run_id="run-categorized")

    failed = store.read("run-categorized")[-2]
    assert failed.type == EventType.STEP_FAILED
    assert failed.payload == {
        "step": 1,
        "name": "fail",
        "error_type": "ReviewFailedError",
        "category": "invalid_final_response",
        "issues": ["findings.0.confidence: Field required"],
    }
    store.close()


def test_retry_reruns_only_from_failed_step_and_reuses_outputs(tmp_path) -> None:
    store = SQLiteEventStore(migrated_url(tmp_path / 'retry.db'))
    calls: list[str] = []
    attempts = {"review": 0}

    def collect(context):
        calls.append("collect")
        return {"metadata": "ready"}

    def review(context):
        calls.append("review")
        attempts["review"] += 1
        if attempts["review"] == 1:
            raise RuntimeError("tool budget exhausted")
        assert context.outputs["collect"] == {"metadata": "ready"}
        return {"reviewed": True}

    def complete(context):
        calls.append("complete")
        return {"done": True}

    definition = FlowDefinition(
        "review",
        (
            FlowStep("collect", collect),
            FlowStep("review", review),
            FlowStep("complete", complete),
        ),
    )
    engine = FlowEngine(store)

    failed = engine.start(definition, {"pr_url": "fixture"}, run_id="run-retry")
    assert failed.status == "failed"
    assert failed.failed_step == 2
    assert calls == ["collect", "review"]

    incompatible = FlowDefinition(
        "review",
        (
            FlowStep("collect", collect),
            FlowStep("replacement", review),
            FlowStep("complete", complete),
        ),
    )
    before_rejected_retry = list(store.read("run-retry"))
    with pytest.raises(
        ValueError, match="^flow definition does not match persisted run manifest$"
    ):
        engine.retry(incompatible, "run-retry")
    assert list(store.read("run-retry")) == before_rejected_retry

    completed = engine.retry(definition, "run-retry")
    assert completed.status == "completed"
    # collect (step 1) is NOT re-run; review re-runs and complete runs for the first time.
    assert calls == ["collect", "review", "review", "complete"]

    events = store.read("run-retry")
    event_types = [str(event.type) for event in events]
    assert event_types.count(EventType.RUN_FAILED) == 1
    assert event_types.count(EventType.RUN_COMPLETED) == 1
    assert event_types.count(EventType.FLOW_RESUMED) == 1
    # Step 1 recorded exactly one start/complete pair across the whole lifecycle.
    started_steps = [
        event.payload["step"] for event in events if str(event.type) == EventType.STEP_STARTED
    ]
    assert started_steps.count(1) == 1
    assert started_steps.count(2) == 2

    projections = ProjectionStore(migrated_url(tmp_path / 'retry-proj.db'))
    projections.rebuild(store)
    assert projections.get_run("run-retry")["status"] == "completed"
    real_steps = [step for step in projections.list_steps("run-retry") if step["step"] <= 3]
    assert [step["status"] for step in real_steps] == [
        "completed",
        "completed",
        "completed",
    ]
    projections.close()

    # A completed run cannot be retried again.
    try:
        engine.retry(definition, "run-retry")
    except ValueError as error:
        assert "completed" in str(error)
    else:
        raise AssertionError("retry of a completed run must raise")
    store.close()


def test_retry_rejects_unknown_run(tmp_path) -> None:
    store = SQLiteEventStore(migrated_url(tmp_path / 'retry-unknown.db'))
    definition = FlowDefinition("noop", (FlowStep("only", lambda context: {}),))
    try:
        FlowEngine(store).retry(definition, "missing")
    except ValueError as error:
        assert "unknown run" in str(error)
    else:
        raise AssertionError("retry of an unknown run must raise")
    store.close()


def _rerun_definition(calls: list[str]) -> FlowDefinition:
    def collect(context):
        calls.append("collect")
        return {"metadata": "ready"}

    def analyze(context):
        calls.append("analyze")
        # An artifact-level failure the engine cannot see: the callable returns normally,
        # so the run reads as completed while the work needs redoing.
        return {"status": "failed", "budget": context.adjustments.get("budget")}

    def complete(context):
        calls.append("complete")
        return {"analyzed": context.outputs["analyze"]}

    return FlowDefinition(
        "rerun",
        (
            FlowStep("collect", collect),
            FlowStep("analyze", analyze),
            FlowStep("complete", complete),
        ),
    )


def test_step_rerun_reexecutes_selected_steps_of_a_completed_run(tmp_path) -> None:
    store = SQLiteEventStore(migrated_url(tmp_path / 'step-rerun.db'))
    calls: list[str] = []
    definition = _rerun_definition(calls)
    engine = FlowEngine(store)

    finished = engine.start(definition, {"pr_url": "fixture"}, run_id="run-rerun")
    assert finished.status == "completed"
    assert calls == ["collect", "analyze", "complete"]

    selected = engine.begin_step_rerun(
        "run-rerun",
        steps=[2, 3],
        definition=definition,
        adjustments={"budget": 240_000},
    )
    assert selected == (2, 3)
    # FLOW_RESUMED flips the run out of its terminal state before any step executes.
    projections = ProjectionStore(migrated_url(tmp_path / 'rerun-running.db'))
    projections.rebuild(store)
    assert projections.get_run("run-rerun")["status"] == "running"
    projections.close()

    result = engine.continue_run(definition, "run-rerun", rerun_steps=selected)
    assert result.status == "completed"
    # collect is replayed from its stored output; only the selected steps re-execute.
    assert calls == ["collect", "analyze", "complete", "analyze", "complete"]

    events = list(store.read("run-rerun"))
    started = [
        event.payload["step"] for event in events if str(event.type) == EventType.STEP_STARTED
    ]
    assert started.count(1) == 1
    assert started.count(2) == 2
    assert started.count(3) == 2

    # The append-only log keeps both attempts; the projection converges on the newer row.
    projections = ProjectionStore(migrated_url(tmp_path / 'rerun-proj.db'))
    projections.rebuild(store)
    assert projections.get_run("run-rerun")["status"] == "completed"
    steps = {step["step"]: step for step in projections.list_steps("run-rerun")}
    assert steps[2]["payload"]["output"]["budget"] == 240_000
    projections.close()
    store.close()


def test_step_rerun_without_selection_replays_instead_of_reexecuting(tmp_path) -> None:
    """Without ``rerun_steps`` a resumed run replays everything — the bug being fixed."""

    store = SQLiteEventStore(migrated_url(tmp_path / 'step-rerun-replay.db'))
    calls: list[str] = []
    definition = _rerun_definition(calls)
    engine = FlowEngine(store)

    engine.start(definition, {"pr_url": "fixture"}, run_id="run-replay")
    calls.clear()
    engine.begin_step_rerun("run-replay", steps=[2], definition=definition)
    result = engine.continue_run(definition, "run-replay")

    assert result.status == "completed"
    assert calls == []
    store.close()


def test_step_rerun_rejects_aborted_paused_and_unknown_runs(tmp_path) -> None:
    store = SQLiteEventStore(migrated_url(tmp_path / 'step-rerun-guards.db'))

    def gated(context):
        context.policy.check(context.recorder, blast_radius=2, step=context.step)

    definition = FlowDefinition("abort", (FlowStep("gate", gated),))
    engine = FlowEngine(store, AttentionPolicy(max_blast_radius=1))

    with pytest.raises(ValueError, match="^unknown run: missing$"):
        engine.begin_step_rerun("missing", steps=[1])

    # A run waiting on a human has reached no terminal event at all.
    paused = engine.start(definition, run_id="run-paused")
    assert paused.status == "paused"
    with pytest.raises(ValueError, match="only a terminal run can re-run a step"):
        engine.begin_step_rerun("run-paused", steps=[1])

    with pytest.raises(ValueError, match="at least one step"):
        engine.begin_step_rerun("run-paused", steps=[])

    engine.resume(definition, "run-paused", request_id=paused.request_id, decision="abort")
    with pytest.raises(ValueError, match="cannot re-run a step of a aborted run"):
        engine.begin_step_rerun("run-paused", steps=[1])

    # A rejected re-run must not have mutated the log: the only FLOW_RESUMED here is the
    # abort path's own, never one this call wrote.
    resumed = [
        event for event in store.read("run-paused")
        if str(event.type) == EventType.FLOW_RESUMED
    ]
    assert resumed == []
    store.close()


def test_step_rerun_rejects_a_failed_run_holding_an_open_attention_request(tmp_path) -> None:
    """A crash after a pause leaves both a RUN_FAILED and an unresolved request."""

    store = SQLiteEventStore(migrated_url(tmp_path / 'step-rerun-open.db'))

    def gated(context):
        context.policy.check(context.recorder, blast_radius=2, step=context.step)

    definition = FlowDefinition("gate", (FlowStep("gate", gated),))
    engine = FlowEngine(store, AttentionPolicy(max_blast_radius=1))
    paused = engine.start(definition, run_id="run-open")
    assert paused.request_id is not None
    # What the API's _safe_failure records when a background task dies mid-pause.
    Recorder(store, "run-open", "api").record(
        EventType.RUN_FAILED, {"error": "orchestrator_failed"}
    )

    with pytest.raises(ValueError, match="attention workflow"):
        engine.begin_step_rerun("run-open", steps=[1])
    assert not any(
        str(event.type) == EventType.FLOW_RESUMED for event in store.read("run-open")
    )
    store.close()


def test_step_rerun_rejects_a_step_outside_the_definition(tmp_path) -> None:
    store = SQLiteEventStore(migrated_url(tmp_path / 'step-rerun-range.db'))
    calls: list[str] = []
    definition = _rerun_definition(calls)
    engine = FlowEngine(store)
    engine.start(definition, {"pr_url": "fixture"}, run_id="run-range")

    for out_of_range in ([0], [4]):
        with pytest.raises(ValueError, match="outside the flow definition"):
            engine.begin_step_rerun("run-range", steps=out_of_range, definition=definition)
    assert not any(
        str(event.type) == EventType.FLOW_RESUMED for event in store.read("run-range")
    )
    store.close()


def test_abort_is_idempotent_and_does_not_continue(tmp_path) -> None:
    store = SQLiteEventStore(migrated_url(tmp_path / 'abort.db'))

    def gated(context):
        context.policy.check(context.recorder, blast_radius=2, step=context.step)

    definition = FlowDefinition("abort", (FlowStep("gate", gated),))
    engine = FlowEngine(store, AttentionPolicy(max_blast_radius=1))
    paused = engine.start(definition, run_id="run-abort")
    aborted = engine.resume(
        definition,
        "run-abort",
        request_id=paused.request_id,
        decision="abort",
    )

    assert aborted.status == "aborted"
    assert engine.resume(definition, "run-abort") == aborted
    decisions = sum(
        str(event.type) == EventType.HUMAN_DECISION for event in store.read("run-abort")
    )
    assert decisions == 1
    store.close()
