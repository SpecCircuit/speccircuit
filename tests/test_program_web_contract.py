"""Real program API responses are the web wire contract.

The demo product produces every response the DRAKON editor consumes; they are captured to
``apps/web/tests/fixtures/program-api.json``, which the web tests parse with the strict zod
schemas. Run-specific values (run IDs, digests) vary between runs, so this test pins the
response *shape* (keys and value types, recursively); regenerate the fixture deliberately
with ``UPDATE_PROGRAM_GOLDEN=1`` after an intentional wire change.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from fastapi.testclient import TestClient

from speccircuit_api.bootstrap import build_container
from speccircuit_api.demo import DEMO_PR_URL
from speccircuit_api.main import create_app
from support.program_api import DEMO_HOST, DEMO_REPOSITORY, program_settings, seed_renamed_review

_FIXTURE = Path(__file__).parents[1] / "apps" / "web" / "tests" / "fixtures" / "program-api.json"
PROJECT = "prj_web"
ATTACHMENT = "att_web"


def _capture(tmp_path: Path) -> dict:
    container = build_container(program_settings(tmp_path))
    captured: dict = {}
    with TestClient(create_app(container)) as client:
        run = client.get(
            f"/api/runs/{client.post('/api/runs', json={'pr_url': DEMO_PR_URL}).json()['id']}"
        ).json()
        comparison = client.get(f"/api/runs/{run['id']}/behavior-comparison").json()["comparison"]
        content_sha = run["behavior_comparison"]["content_sha"]
        client.post("/api/projects", json={"projectId": PROJECT, "name": "Web contract"})
        client.post(
            f"/api/projects/{PROJECT}/attachments",
            json={
                "attachmentId": ATTACHMENT,
                "providerKind": "bitbucket_dc",
                "host": DEMO_HOST,
                "repositoryKey": DEMO_REPOSITORY,
            },
        )
        promotion = client.post(
            f"/api/projects/{PROJECT}/promotions",
            json={
                "promotionId": "prm_web",
                "attachmentId": ATTACHMENT,
                "runId": run["id"],
                "comparisonContentSha": content_sha,
                "comparisonItemId": comparison["behaviors"][0]["id"],
                "side": "before",
            },
        ).json()
        behavior = promotion["projectBehaviorId"]
        base = f"/api/projects/{PROJECT}/behaviors/{behavior}"
        revision = client.get(f"{base}/revisions/{promotion['behaviorRevision']}").json()
        step = revision["body"]["body"][0]
        submission = {
            "transactionId": "tx_web",
            "baseRevision": promotion["behaviorRevision"],
            "targetPointer": "desired",
            "commands": [
                {
                    "type": "update_step",
                    "commandId": "gesture-1",
                    "stepId": step["id"],
                    "patch": {"stepType": step["type"], "title": "Return the stored total"},
                }
            ],
        }
        headers = {"X-SpecCircuit-Surface": "drakon"}
        captured["validate"] = client.post(
            f"{base}/transactions:validate", json=submission, headers=headers
        ).json()
        captured["apply"] = client.post(
            f"{base}/transactions", json=submission, headers=headers
        ).json()
        stale = client.post(
            f"{base}/transactions",
            json={**submission, "transactionId": "tx_web_stale"},
            headers=headers,
        )
        assert stale.status_code == 409
        captured["staleRejection"] = stale.json()
        captured["undo"] = client.post(
            f"{base}/transactions:undo", json={"transactionId": "tx_web"}, headers=headers
        ).json()
        synthetic = seed_renamed_review(
            container.database_path,
            "run-synthetic",
            container.program.store()
            .get_revision(PROJECT, behavior, promotion["behaviorRevision"])
            .body,
        )
        client.post(
            f"/api/projects/{PROJECT}/reconciliations",
            json={"attachmentId": ATTACHMENT, "runId": "run-synthetic", "contentSha": synthetic},
        )
        captured["capabilities"] = client.get("/api/program").json()
        captured["projects"] = client.get("/api/projects").json()
        captured["project"] = client.get(f"/api/projects/{PROJECT}").json()
        captured["behaviors"] = client.get(f"/api/projects/{PROJECT}/behaviors").json()
        captured["history"] = client.get(f"{base}/history").json()
        captured["revision"] = revision
        captured["comparison"] = client.get(f"{base}/comparisons?kind=current_vs_desired").json()
        captured["reconciliations"] = client.get(f"/api/projects/{PROJECT}/reconciliations").json()
        captured["preview"] = client.post(
            f"/api/projects/{PROJECT}/publications:preview",
            json={"attachmentId": ATTACHMENT, "runId": "run-synthetic", "contentSha": synthetic},
        ).json()
        captured["publish"] = client.post(
            f"/api/projects/{PROJECT}/publications",
            json={"attachmentId": ATTACHMENT, "runId": "run-synthetic", "contentSha": synthetic},
        ).json()
        captured["publications"] = client.get(f"/api/projects/{PROJECT}/publications").json()
        rename = next(
            c for c in captured["reconciliations"][0]["candidates"] if c["kind"] == "rename"
        )
        captured["resolution"] = client.post(
            f"/api/projects/{PROJECT}/reconciliations/"
            f"{captured['reconciliations'][0]['reconciliation']['reconciliationId']}"
            f"/candidates/{rename['candidateId']}/resolution",
            json={"decision": "accept_candidate", "rationale": "Renamed"},
        ).json()
    return captured


def _shape(value: object) -> object:
    if isinstance(value, dict):
        return {key: _shape(item) for key, item in sorted(value.items())}
    if isinstance(value, list):
        shapes = {json.dumps(_shape(item), sort_keys=True) for item in value}
        return ["list", sorted(shapes)[:1]]
    return type(value).__name__


def test_program_api_responses_match_the_web_fixture_shape(tmp_path) -> None:
    captured = _capture(tmp_path)
    if os.environ.get("UPDATE_PROGRAM_GOLDEN") == "1" or not _FIXTURE.exists():
        _FIXTURE.parent.mkdir(parents=True, exist_ok=True)
        _FIXTURE.write_text(json.dumps(captured, indent=2, sort_keys=True) + "\n")
    stored = json.loads(_FIXTURE.read_text())
    assert set(stored) == set(captured)
    for key in captured:
        assert _shape(stored[key]) == _shape(captured[key]), key


def test_web_gesture_goldens_are_valid_corrective_commands_on_the_server() -> None:
    """Every golden command the web builders emit applies through the real command path."""

    from speccircuit_core.behavior import BehaviorModel, apply_corrective_commands

    fixtures = Path(__file__).parents[1]
    for path in (
        fixtures / "apps" / "web" / "tests" / "fixtures" / "gesture-commands.json",
        fixtures / "tests" / "fixtures" / "program" / "parity" / "gestures.json",
    ):
        data = json.loads(path.read_text())
        model = BehaviorModel.model_validate({**data["model"], "revision": ""})
        for command in data["commands"]:
            result = apply_corrective_commands(model, [command])
            assert result.target_revision != model.revision, command["commandId"]
