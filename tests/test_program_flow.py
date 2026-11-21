"""The v3 review flows reconcile and optionally publish, but never change project state."""

from __future__ import annotations

from fastapi.testclient import TestClient

from speccircuit_api.bootstrap import build_container
from speccircuit_api.config import Settings
from speccircuit_api.demo import DEMO_PR_URL
from speccircuit_api.main import create_app
from speccircuit_api.program_binding import repository_identity
from speccircuit_core.events import EventType, Recorder
from speccircuit_core.program import (
    ProjectRef,
    PromotionRequest,
    RepositoryAttachment,
)
from speccircuit_pr_review import PR_REVIEW_FLOW_NAME, StageReport
from support.db import migrated_url
from support.program_fixtures import actor

PROJECT = "prj_demo"
ATTACHMENT = "att_demo"


def _settings(tmp_path, **fields) -> Settings:
    return Settings(
        database_url=migrated_url(tmp_path / "flow.sqlite"),
        knowledge_vault_path=tmp_path / "knowledge",
        demo_mode=True,
        allowed_pr_hosts=("demo.local",),
        max_source_files=10,
        max_turns=4,
        tool_call_budget=4,
        **fields,
    )


def _submit(client: TestClient, *, force: bool = False) -> dict:
    response = client.post("/api/runs", json={"pr_url": DEMO_PR_URL, "force": force})
    assert response.status_code == 202, response.text
    return client.get(f"/api/runs/{response.json()['id']}").json()


def _step(container, run_id: str, name: str) -> dict:
    for event in container.event_store.read(run_id):
        if str(event.type) in {EventType.STEP_COMPLETED, EventType.STEP_SKIPPED} and (
            event.payload.get("name") == name or event.payload.get("step_name") == name
        ):
            return event.payload
    raise AssertionError(f"step {name} not recorded")


def _attach(container) -> None:
    with container.program.store() as store:
        store.create_project(ProjectRef(project_id=PROJECT, name="Demo"))
        from speccircuit_core.models import PRMetadata

        identity = repository_identity(
            container.settings,
            PRMetadata(
                url=DEMO_PR_URL,
                repository="DEMO/sample",
                pull_request_id="1",
                title="t",
                author="a",
                source_branch="s",
                target_branch="t",
            ),
            None,
        )
        store.add_attachment(
            RepositoryAttachment(
                attachment_id=ATTACHMENT,
                project_id=PROJECT,
                repository=identity,
                access_status="verified",
            )
        )


def test_without_an_attachment_v3_is_v2_plus_two_explicitly_skipped_stages(tmp_path) -> None:
    container = build_container(_settings(tmp_path))
    with TestClient(create_app(container)) as client:
        detail = _submit(client)
    assert detail["status"] == "completed"
    names = [step["name"] for step in detail["steps"]]
    assert names[6:8] == ["Reconciliation", "Publication"]
    assert [step["status"] for step in detail["steps"]][6:8] == ["skipped", "skipped"]
    with container.program.store() as store:
        assert store.list_projects() == ()


def test_attached_review_records_reconciliation_but_changes_no_pointer(tmp_path) -> None:
    container = build_container(
        _settings(tmp_path, operator_id="operator.alice", program_writes_enabled=True)
    )
    _attach(container)
    with TestClient(create_app(container)) as client:
        first = _submit(client)
    assert first["status"] == "completed"
    steps = {step["name"]: step for step in first["steps"]}
    assert steps["Reconciliation"]["status"] == "completed"
    assert steps["Publication"]["status"] == "skipped"
    with container.program.store() as store:
        runs = store.list_reconciliations(PROJECT)
        assert len(runs) == 1
        # A first review of an attached repository with no history: everything is new and
        # stays ambiguous until a human promotes or resolves; no behavior was created.
        assert {c.kind for c in runs[0].candidates} == {"new"}
        assert store.list_behaviors(PROJECT) == ()
        assert [e.event_type for e in store.list_events(PROJECT)] == ["reconciliation_recorded"]


def test_promotion_then_a_later_review_is_identity_seeded_and_moves_no_pointer(tmp_path) -> None:
    container = build_container(
        _settings(tmp_path, operator_id="operator.alice", program_writes_enabled=True)
    )
    with container.program.store() as store:
        store.create_project(ProjectRef(project_id=PROJECT, name="Demo"))
    with TestClient(create_app(container)) as client:
        first = _submit(client)
        run_id = first["id"]
        comparison = first["behavior_comparison"]
        identity = container.program.reviews.identity(run_id)
        with container.program.store() as store:
            store.add_attachment(
                RepositoryAttachment(
                    attachment_id=ATTACHMENT,
                    project_id=PROJECT,
                    repository=identity,
                    access_status="verified",
                )
            )
        reviewed = container.program.reviews.load(run_id, comparison["content_sha"])
        item = reviewed.comparison.behaviors[0]
        with container.program.services() as services:
            record = services.promotion.promote(
                PromotionRequest(
                    promotion_id="prm_demo",
                    project_id=PROJECT,
                    attachment_id=ATTACHMENT,
                    run_id=run_id,
                    comparison_content_sha=comparison["content_sha"],
                    comparison_item_id=item.id,
                    side="before",
                    actor=actor(),
                )
            )
        with container.program.store() as store:
            history_before = store.pointer_history(PROJECT, record.project_behavior_id)

        second = _submit(client, force=True)
        behavior = _step(container, second["id"], "Behavior comparison")

    assert second["status"] == "completed"
    assert list(behavior["output"]["seeding"].values()) == ["seeded"]
    with container.program.store() as store:
        assert store.pointer_history(PROJECT, record.project_behavior_id) == history_before
        runs = store.list_reconciliations(PROJECT)
        latest = runs[-1]
        assert [c.kind for c in latest.candidates] == ["exact"]
        assert latest.candidates[0].status == "reconciled"
        assert len(store.list_promotions(PROJECT)) == 1


class _Exploding:
    def seeds(self, run_id):
        raise RuntimeError("seed lookup failed")

    def reconcile(self, run_id, comparison, content_sha):
        raise RuntimeError("store unavailable")

    def publish(self, run_id, content_sha):
        return StageReport("failed", "publication_failed", {"states": {"failed": 2}})

    def report_access_failure(self, run_id, pr_url, category):
        raise RuntimeError("must not mask the provider error")


def test_program_stage_failures_are_recorded_and_do_not_fail_the_analysis(
    tmp_path, monkeypatch
) -> None:
    container = build_container(_settings(tmp_path))
    monkeypatch.setattr(container.program, "integration", lambda: _Exploding())
    with TestClient(create_app(container)) as client:
        detail = _submit(client)
        reconciliation = _step(container, detail["id"], "Reconciliation")
        publication = _step(container, detail["id"], "Publication")
    assert detail["status"] == "completed"
    assert reconciliation["output"] == {"status": "failed", "reason": "reconciliation_failed"}
    assert publication["output"]["status"] == "failed"


def test_v2_runs_stay_readable_and_cannot_be_retried_under_v3(tmp_path) -> None:
    container = build_container(_settings(tmp_path))
    recorder = Recorder(container.event_store, "legacy-v2", "api")
    recorder.record(
        EventType.RUN_ADMITTED,
        {"flow_name": "pr-review-speccircuit-v2", "inputs": {"pr_url": DEMO_PR_URL}},
    )
    recorder.record(EventType.RUN_FAILED, {"error": "orchestrator_setup_failed"})
    container.catch_up()
    assert PR_REVIEW_FLOW_NAME == "pr-review-speccircuit-v3"
    with TestClient(create_app(container)) as client:
        assert client.get("/api/runs/legacy-v2").status_code == 200
        refused = client.post("/api/runs/legacy-v2/retry")
        assert refused.status_code == 409


def test_a_refused_repository_read_marks_attachments_access_lost(tmp_path, monkeypatch) -> None:
    from speccircuit_api import demo
    from speccircuit_core.ports import ProviderPermissionError

    container = build_container(
        _settings(tmp_path, operator_id="operator.alice", program_writes_enabled=True)
    )
    _attach(container)
    with TestClient(create_app(container)) as client:
        first = _submit(client)
        assert first["status"] == "completed"

        def refuse(self, url, context):
            raise ProviderPermissionError("forbidden")

        monkeypatch.setattr(demo.DemoVcsProvider, "get_pull_request", refuse)
        refused = _submit(client, force=True)
        assert refused["status"] == "failed"
        with container.program.store() as store:
            attachment = store.get_attachment(ATTACHMENT)
            events = [e.event_type for e in store.list_events(PROJECT)]
        assert attachment.access_status == "access_lost"
        assert "attachment_access_changed" in events
        assert client.get(f"/api/projects/{PROJECT}").json()["hiddenAttachments"] == 1
