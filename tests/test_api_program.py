"""The headless program API — every operation, strict 4xx, boundaries, attribution."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from speccircuit_api.bootstrap import build_container
from speccircuit_api.config import Settings
from speccircuit_api.demo import DEMO_PR_URL
from speccircuit_api.main import create_app
from support.program_api import (
    DEMO_HOST,
    DEMO_REPOSITORY,
    OPERATOR,
    program_settings,
    seed_renamed_review,
)

PROJECT = "prj_api"
OTHER = "prj_other"


def _review(client: TestClient, *, force: bool = False) -> dict:
    response = client.post("/api/runs", json={"pr_url": DEMO_PR_URL, "force": force})
    assert response.status_code == 202, response.text
    return client.get(f"/api/runs/{response.json()['id']}").json()


def _setup(client: TestClient, project: str = PROJECT, attachment: str = "att_api") -> None:
    assert (
        client.post("/api/projects", json={"projectId": project, "name": "API"}).status_code == 201
    )
    attached = client.post(
        f"/api/projects/{project}/attachments",
        json={
            "attachmentId": attachment,
            "providerKind": "bitbucket_dc",
            "host": DEMO_HOST,
            "repositoryKey": DEMO_REPOSITORY,
            "readGrantRef": "bitbucket-read",
        },
    )
    assert attached.status_code == 201, attached.text


def _promote(
    client: TestClient,
    run: dict,
    *,
    side: str = "before",
    project: str = PROJECT,
    attachment: str = "att_api",
) -> dict:
    comparison = client.get(f"/api/runs/{run['id']}/behavior-comparison").json()["comparison"]
    response = client.post(
        f"/api/projects/{project}/promotions",
        json={
            "promotionId": f"prm_{project}",
            "attachmentId": attachment,
            "runId": run["id"],
            "comparisonContentSha": run["behavior_comparison"]["content_sha"],
            "comparisonItemId": comparison["behaviors"][0]["id"],
            "side": side,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


@pytest.fixture
def client(tmp_path):
    container = build_container(program_settings(tmp_path))
    with TestClient(create_app(container)) as client:
        client.container = container
        yield client


def test_every_headless_operation_succeeds_and_text_formats_are_served(client) -> None:
    _setup(client)
    assert client.get("/api/projects").json()[0]["projectId"] == PROJECT
    run = _review(client)
    record = _promote(client, run)
    behavior_id = record["projectBehaviorId"]
    behaviors = client.get(f"/api/projects/{PROJECT}/behaviors").json()
    assert [b["projectBehaviorId"] for b in behaviors] == [behavior_id]
    current = behaviors[0]["pointers"]["current"]["revision"]

    history = client.get(f"/api/projects/{PROJECT}/behaviors/{behavior_id}/history")
    assert history.status_code == 200 and len(history.json()["revisions"]) == 1
    text = client.get(f"/api/projects/{PROJECT}/behaviors/{behavior_id}/history?format=text")
    assert text.text.startswith("behavior_history_text_v1\n")
    drakon = client.get(
        f"/api/projects/{PROJECT}/behaviors/{behavior_id}/revisions/{current}?format=text"
    )
    assert drakon.status_code == 200 and "DRAKON" in drakon.text

    model = client.get(
        f"/api/projects/{PROJECT}/behaviors/{behavior_id}/revisions/{current}"
    ).json()
    step_id = model["body"]["body"][0]["id"]
    submission = {
        "transactionId": "tx_api_1",
        "baseRevision": current,
        "targetPointer": "desired",
        "commands": [
            {
                "type": "update_step",
                "commandId": "c1",
                "stepId": step_id,
                "patch": {"stepType": "action", "title": "Return the stored total"},
            }
        ],
    }
    validated = client.post(
        f"/api/projects/{PROJECT}/behaviors/{behavior_id}/transactions:validate", json=submission
    )
    assert validated.status_code == 200 and validated.json()["outcome"]["status"] == "valid"
    applied = client.post(
        f"/api/projects/{PROJECT}/behaviors/{behavior_id}/transactions?format=text",
        json=submission,
        headers={"X-SpecCircuit-Surface": "drakon"},
    )
    assert applied.status_code == 200
    assert applied.text.startswith("behavior_transaction_text_v1\n")
    assert f"actor={OPERATOR}/drakon" in applied.text
    desired = client.get(f"/api/projects/{PROJECT}/behaviors").json()[0]["pointers"]["desired"]

    comparison = client.get(
        f"/api/projects/{PROJECT}/behaviors/{behavior_id}/comparisons?kind=current_vs_desired"
    )
    assert comparison.status_code == 200
    assert comparison.json()["diff"]["status"] == "modified"
    comparison_text = client.get(
        f"/api/projects/{PROJECT}/behaviors/{behavior_id}/comparisons"
        "?kind=current_vs_desired&format=text"
    )
    assert comparison_text.text.startswith("semantic_comparison_text_v1\n")

    undo = client.post(
        f"/api/projects/{PROJECT}/behaviors/{behavior_id}/transactions:undo",
        json={"transactionId": "tx_api_1"},
    )
    assert undo.status_code == 200 and undo.json()["exact"] is True
    inverse = undo.json()["transaction"]
    undone = client.post(
        f"/api/projects/{PROJECT}/behaviors/{behavior_id}/transactions", json=inverse
    )
    assert undone.json()["outcome"]["resultingRevision"] == current

    moved = client.post(
        f"/api/projects/{PROJECT}/behaviors/{behavior_id}/pointers/desired",
        json={
            "revision": desired["revision"],
            "expectedRevision": current,
            "expectedVersion": 2,
        },
    )
    assert moved.status_code == 200 and moved.json()["version"] == 3

    content_sha = seed_renamed_review(
        client.container.database_path,
        "run-synthetic",
        client.container.program.store().get_revision(PROJECT, behavior_id, current).body,
    )
    reconciliation = client.post(
        f"/api/projects/{PROJECT}/reconciliations",
        json={"attachmentId": "att_api", "runId": "run-synthetic", "contentSha": content_sha},
    )
    assert reconciliation.status_code == 201, reconciliation.text
    view = reconciliation.json()
    rename = next(c for c in view["candidates"] if c["kind"] == "rename")
    assert rename["status"] == "ambiguous"
    rid = view["reconciliation"]["reconciliationId"]
    text = client.get(f"/api/projects/{PROJECT}/reconciliations/{rid}?format=text")
    assert text.text.startswith("reconciliation_text_v1\n")
    resolved = client.post(
        f"/api/projects/{PROJECT}/reconciliations/{rid}/candidates/{rename['candidateId']}/resolution",
        json={"decision": "accept_candidate", "rationale": "Same behavior renamed"},
    )
    assert resolved.status_code == 201, resolved.text
    assert resolved.json()["promotion"]["projectBehaviorId"] == behavior_id

    preview = client.post(
        f"/api/projects/{PROJECT}/publications:preview",
        json={"attachmentId": "att_api", "runId": "run-synthetic", "contentSha": content_sha},
    )
    assert preview.status_code == 200 and preview.json()["planDigest"]
    refused = client.post(
        f"/api/projects/{PROJECT}/publications",
        json={"attachmentId": "att_api", "runId": "run-synthetic", "contentSha": content_sha},
    )
    assert {r["refusal"] for r in refused.json()["records"]} == {"writes_disabled"}
    events = client.get(f"/api/projects/{PROJECT}/events").json()
    assert {
        "promotion_recorded",
        "transaction_applied",
        "pointer_moved",
        "reconciliation_recorded",
        "ambiguity_resolved",
    } <= {e["eventType"] for e in events}


def test_malformed_stale_and_layout_requests_are_synchronous_4xx(client) -> None:
    _setup(client)
    record = _promote(client, _review(client))
    behavior_id = record["projectBehaviorId"]
    base = f"/api/projects/{PROJECT}/behaviors/{behavior_id}"
    current = record["behaviorRevision"]
    good = {
        "transactionId": "tx_1",
        "baseRevision": current,
        "targetPointer": "desired",
        "commands": [{"type": "remove_step", "commandId": "c", "stepId": "step_missing"}],
    }
    assert client.post(f"{base}/transactions", json=good).status_code == 422  # unknown target
    stale = {**good, "transactionId": "tx_2", "baseRevision": "0" * 64}
    response = client.post(f"{base}/transactions", json=stale)
    assert response.status_code == 409
    assert response.json()["outcome"]["rejectionCode"] == "stale_base"
    with_layout = {**good, "transactionId": "tx_3", "layout": {"x": 10, "y": 20}}
    assert client.post(f"{base}/transactions", json=with_layout).status_code == 422
    command_layout = {
        **good,
        "transactionId": "tx_4",
        "commands": [
            {"type": "remove_step", "commandId": "c", "stepId": "x", "viewport": {"zoom": 2}}
        ],
    }
    assert client.post(f"{base}/transactions", json=command_layout).status_code == 422
    assert client.post(f"{base}/transactions", json={"commands": []}).status_code == 422
    assert client.get(f"/api/projects/{PROJECT}/behaviors/nope/history").status_code == 404


def test_history_is_never_served_across_projects(client) -> None:
    _setup(client)
    _setup(client, OTHER, "att_other_unused") if False else None
    client.post("/api/projects", json={"projectId": OTHER, "name": "Other"})
    record = _promote(client, _review(client))
    behavior_id = record["projectBehaviorId"]
    revision = record["behaviorRevision"]
    for path in (
        f"/api/projects/{OTHER}/behaviors/{behavior_id}/history",
        f"/api/projects/{OTHER}/behaviors/{behavior_id}/revisions/{revision}",
        f"/api/projects/{OTHER}/behaviors/{behavior_id}/comparisons",
    ):
        assert client.get(path).status_code == 404, path
    assert client.get(f"/api/projects/{OTHER}/behaviors").json() == []
    foreign_attachment = client.post(
        f"/api/projects/{OTHER}/promotions",
        json={
            "attachmentId": "att_api",
            "runId": "x",
            "comparisonContentSha": "0" * 64,
            "comparisonItemId": "impact_x",
        },
    )
    assert foreign_attachment.status_code == 404


def test_access_loss_hides_history_until_reverified(client) -> None:
    _setup(client)
    record = _promote(client, _review(client))
    behavior_id = record["projectBehaviorId"]
    with client.container.program.store() as store:
        history = store.list_revisions(PROJECT, behavior_id)
        store.set_attachment_access("att_api", "access_lost")
    assert client.get(f"/api/projects/{PROJECT}/behaviors").json() == []
    assert client.get(f"/api/projects/{PROJECT}/behaviors/{behavior_id}/history").status_code == 404
    assert client.get(f"/api/projects/{PROJECT}").json()["hiddenAttachments"] == 1
    with client.container.program.store() as store:
        assert store.list_revisions(PROJECT, behavior_id) == history
    verified = client.post(
        f"/api/projects/{PROJECT}/attachments/att_api/access", json={"prUrl": DEMO_PR_URL}
    )
    assert verified.status_code == 200 and verified.json()["accessStatus"] == "verified"
    assert client.get(f"/api/projects/{PROJECT}/behaviors/{behavior_id}/history").status_code == 200


def test_writes_require_the_operator_and_settings_refuse_writes_without_one(tmp_path) -> None:
    with pytest.raises(ValueError, match="SPECCIRCUIT_OPERATOR_ID"):
        program_settings(tmp_path, operator_id="")
    container = build_container(
        program_settings(tmp_path, operator_id="", program_writes_enabled=False)
    )
    with TestClient(create_app(container)) as client:
        response = client.post("/api/projects", json={"name": "No operator"})
        assert response.status_code == 403
        assert response.json()["detail"]["code"] == "operator_required"


def test_disabled_writes_refuse_every_human_write_but_reads_continue(tmp_path) -> None:
    container = build_container(program_settings(tmp_path, program_writes_enabled=False))
    with TestClient(create_app(container)) as client:
        response = client.post("/api/projects", json={"name": "Read only"})
        assert response.status_code == 403
        assert response.json()["detail"]["code"] == "writes_disabled"
        assert client.get("/api/projects").status_code == 200
        assert client.get("/api/program").json()["writesEnabled"] is False


def test_graphics_disabled_changes_no_api_behavior(tmp_path) -> None:
    container = build_container(program_settings(tmp_path, graphical_drakon_enabled=False))
    with TestClient(create_app(container)) as client:
        assert client.get("/api/program").json()["graphicalEditorEnabled"] is False
        _setup(client)
        record = _promote(client, _review(client))
        history = client.get(
            f"/api/projects/{PROJECT}/behaviors/{record['projectBehaviorId']}/history?format=text"
        )
        assert history.status_code == 200


def test_blank_publication_key_path_from_env_file_is_unset() -> None:
    settings = Settings(_env_file=Path(__file__).resolve().parents[1] / ".env.example")

    assert settings.github_app_private_key_path is None


def test_publication_settings_validate_grants_synchronously(tmp_path) -> None:
    with pytest.raises(ValueError, match="publish credential"):
        program_settings(tmp_path, publication_enabled=True)
    with pytest.raises(ValueError, match="set together"):
        program_settings(tmp_path, github_app_id="123")
    with pytest.raises(ValueError, match="must differ"):
        Settings(
            database_url="sqlite:///x.db",
            bitbucket_token="same-token",
            bitbucket_publish_token="same-token",
        )
