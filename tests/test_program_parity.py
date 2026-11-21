"""Parity harness: API, CLI, and the headless web command builders give identical digests.

One scenario — promotion → corrective transaction from DRAKON gestures → reconciliation with
ambiguity → resolution → comparison → publication dry run — runs through the HTTP API, the
``speccircuit-program`` CLI, and (via the shared gesture fixture the web builder tests assert)
the web command builders. Revision, diff, comparison, and publication-payload digests must
be identical, including with graphical DRAKON disabled. Text projections are golden.

Regenerate fixtures and goldens deliberately with ``UPDATE_PROGRAM_GOLDEN=1``.
"""

from __future__ import annotations

import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from speccircuit_api.bootstrap import build_container
from speccircuit_api.demo import DEMO_PR_URL
from speccircuit_api.main import create_app
from speccircuit_api.program_cli import main as cli_main
from speccircuit_core.program import program_digest
from support.program_api import DEMO_HOST, DEMO_REPOSITORY, program_settings, seed_renamed_review

_FIXTURES = Path(__file__).parent / "fixtures" / "program"
_GESTURES = _FIXTURES / "parity" / "gestures.json"
_GOLDEN = _FIXTURES / "text"
_UPDATE = os.environ.get("UPDATE_PROGRAM_GOLDEN") == "1"
PROJECT = "prj_parity"
ATTACHMENT = "att_parity"


def _gesture_fixture(model: dict) -> dict:
    """Gesture inputs and the exact commands the web builders must emit for them."""

    step = model["body"][0]
    fixture = {
        "description": (
            "DRAKON gesture inputs over the demo behavior and the BehaviorCommand[] the web "
            "gesture builders (apps/web/src/editor) must produce. The web tests assert the "
            "builders against this file; the Python parity harness submits the commands."
        ),
        "model": model,
        "gestures": [
            {
                "kind": "editStep",
                "target": {"stepId": step["id"]},
                "input": {"stepType": step["type"], "title": "Return the stored total"},
            },
            {
                "kind": "insertStep",
                "target": {"anchor": {"sequence": {"kind": "behavior_body"}, "index": 1}},
                "input": {"type": "outcome", "title": "Report the total", "outcomeKind": "return"},
            },
            {
                "kind": "editBehavior",
                "target": {},
                "input": {"title": "Calculate order total"},
            },
        ],
        "commands": [
            {
                "type": "update_step",
                "commandId": "gesture-1",
                "stepId": step["id"],
                "patch": {"stepType": step["type"], "title": "Return the stored total"},
            },
            {
                "type": "insert_step",
                "commandId": "gesture-2",
                "sequence": {"kind": "behavior_body"},
                "index": 1,
                "step": {"type": "outcome", "title": "Report the total", "outcomeKind": "return"},
            },
            {
                "type": "update_behavior",
                "commandId": "gesture-3",
                "patch": {"title": "Calculate order total"},
            },
        ],
    }
    if _UPDATE or not _GESTURES.exists():
        _GESTURES.parent.mkdir(parents=True, exist_ok=True)
        _GESTURES.write_text(json.dumps(fixture, indent=2, sort_keys=True) + "\n")
    stored = json.loads(_GESTURES.read_text())
    assert stored == fixture, "gesture fixture drifted; regenerate with UPDATE_PROGRAM_GOLDEN=1"
    return stored


class _Api:
    def __init__(self, client: TestClient) -> None:
        self.client = client

    def setup(self) -> None:
        assert (
            self.client.post(
                "/api/projects", json={"projectId": PROJECT, "name": "Parity"}
            ).status_code
            == 201
        )
        assert (
            self.client.post(
                f"/api/projects/{PROJECT}/attachments",
                json={
                    "attachmentId": ATTACHMENT,
                    "providerKind": "bitbucket_dc",
                    "host": DEMO_HOST,
                    "repositoryKey": DEMO_REPOSITORY,
                },
            ).status_code
            == 201
        )

    def promote(self, run_id: str, content_sha: str, item_id: str) -> dict:
        response = self.client.post(
            f"/api/projects/{PROJECT}/promotions",
            json={
                "promotionId": "prm_parity",
                "attachmentId": ATTACHMENT,
                "runId": run_id,
                "comparisonContentSha": content_sha,
                "comparisonItemId": item_id,
                "side": "before",
            },
        )
        assert response.status_code == 201, response.text
        return response.json()

    def transaction(self, behavior: str, submission: dict) -> dict:
        response = self.client.post(
            f"/api/projects/{PROJECT}/behaviors/{behavior}/transactions",
            json=submission,
            headers={"X-SpecCircuit-Surface": "drakon"},
        )
        assert response.status_code == 200, response.text
        return response.json()["outcome"]

    def reconcile(self, run_id: str, content_sha: str) -> dict:
        response = self.client.post(
            f"/api/projects/{PROJECT}/reconciliations",
            json={"attachmentId": ATTACHMENT, "runId": run_id, "contentSha": content_sha},
        )
        assert response.status_code == 201, response.text
        return response.json()["reconciliation"]

    def resolve(self, reconciliation: str, candidate: str) -> dict:
        response = self.client.post(
            f"/api/projects/{PROJECT}/reconciliations/{reconciliation}/candidates/{candidate}"
            "/resolution",
            json={
                "decision": "accept_candidate",
                "resolutionId": "res_parity",
                "promotionId": "prm_parity_resolution",
            },
        )
        assert response.status_code == 201, response.text
        return response.json()["promotion"]

    def compare(self, behavior: str) -> dict:
        response = self.client.get(
            f"/api/projects/{PROJECT}/behaviors/{behavior}/comparisons?kind=current_vs_desired"
        )
        assert response.status_code == 200, response.text
        return response.json()

    def preview(self, run_id: str, content_sha: str) -> dict:
        response = self.client.post(
            f"/api/projects/{PROJECT}/publications:preview",
            json={"attachmentId": ATTACHMENT, "runId": run_id, "contentSha": content_sha},
        )
        assert response.status_code == 200, response.text
        return response.json()

    def text(self, path: str) -> str:
        return self.client.get(path).text


class _Cli:
    def __init__(self, settings, tmp_path: Path) -> None:
        self.settings = settings
        self.tmp_path = tmp_path

    def run(self, *args: str) -> dict:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = cli_main(["--json", *args], settings_factory=lambda: self.settings)
        output = buffer.getvalue()
        assert code == 0, output
        return json.loads(output)

    def setup(self) -> None:
        self.run("project", "create", "--name", "Parity", "--id", PROJECT)
        self.run(
            "project",
            "attach",
            PROJECT,
            "--provider-kind",
            "bitbucket_dc",
            "--host",
            DEMO_HOST,
            "--repository-key",
            DEMO_REPOSITORY,
            "--id",
            ATTACHMENT,
        )

    def promote(self, run_id: str, content_sha: str, item_id: str) -> dict:
        return self.run(
            "promote",
            PROJECT,
            "--attachment",
            ATTACHMENT,
            "--run",
            run_id,
            "--content-sha",
            content_sha,
            "--item",
            item_id,
            "--side",
            "before",
            "--id",
            "prm_parity",
        )

    def transaction(self, behavior: str, submission: dict) -> dict:
        path = self.tmp_path / "transaction.json"
        path.write_text(json.dumps(submission))
        return self.run("tx", "apply", PROJECT, behavior, str(path))["outcome"]

    def reconcile(self, run_id: str, content_sha: str) -> dict:
        return self.run(
            "reconcile",
            PROJECT,
            "--attachment",
            ATTACHMENT,
            "--run",
            run_id,
            "--content-sha",
            content_sha,
        )

    def resolve(self, reconciliation: str, candidate: str) -> dict:
        return self.run(
            "resolve",
            PROJECT,
            reconciliation,
            candidate,
            "--decision",
            "accept_candidate",
            "--id",
            "res_parity",
            "--promotion-id",
            "prm_parity_resolution",
        )["promotion"]

    def compare(self, behavior: str) -> dict:
        return self.run("compare", PROJECT, behavior, "--kind", "current_vs_desired")

    def preview(self, run_id: str, content_sha: str) -> dict:
        return self.run(
            "publish",
            PROJECT,
            "--attachment",
            ATTACHMENT,
            "--run",
            run_id,
            "--content-sha",
            content_sha,
            "--dry-run",
        )


def _scenario(tmp_path: Path, surface: str, *, graphics: bool = True) -> tuple[dict, dict]:
    settings = program_settings(tmp_path, graphical_drakon_enabled=graphics)
    container = build_container(settings)
    texts: dict[str, str] = {}
    with TestClient(create_app(container)) as client:
        admitted = client.post("/api/runs", json={"pr_url": DEMO_PR_URL})
        run = client.get(f"/api/runs/{admitted.json()['id']}").json()
        comparison = client.get(f"/api/runs/{run['id']}/behavior-comparison").json()["comparison"]
        content_sha = run["behavior_comparison"]["content_sha"]
        item = comparison["behaviors"][0]
        fixture = _gesture_fixture(item["before"])
        driver = _Api(client) if surface == "api" else _Cli(settings, tmp_path)

        driver.setup()
        promotion = driver.promote(run["id"], content_sha, item["id"])
        behavior = promotion["projectBehaviorId"]
        outcome = driver.transaction(
            behavior,
            {
                "transactionId": "tx_parity",
                "baseRevision": promotion["behaviorRevision"],
                "targetPointer": "desired",
                "commands": fixture["commands"],
            },
        )
        with container.program.store() as store:
            promoted_body = store.get_revision(
                PROJECT, behavior, promotion["behaviorRevision"]
            ).body
        synthetic_sha = seed_renamed_review(container.database_path, "run-synthetic", promoted_body)
        reconciliation = driver.reconcile("run-synthetic", synthetic_sha)
        rename = next(c for c in reconciliation["candidates"] if c["kind"] == "rename")
        assert rename["status"] == "ambiguous"
        resolved = driver.resolve(reconciliation["reconciliationId"], rename["candidateId"])
        compared = driver.compare(behavior)
        preview = driver.preview("run-synthetic", synthetic_sha)

        if surface == "api":
            api = _Api(client)
            base = f"/api/projects/{PROJECT}/behaviors/{behavior}"
            texts = {
                "behavior_history_text_v1": api.text(f"{base}/history?format=text"),
                "reconciliation_text_v1": api.text(
                    f"/api/projects/{PROJECT}/reconciliations/"
                    f"{reconciliation['reconciliationId']}?format=text"
                ),
                "semantic_comparison_text_v1": api.text(
                    f"{base}/comparisons?kind=current_vs_desired&format=text"
                ),
                "behavior_transaction_text_v1": client.post(
                    f"{base}/transactions:validate?format=text",
                    json={
                        "transactionId": "tx_parity_text",
                        "baseRevision": outcome["resultingRevision"],
                        "targetPointer": "desired",
                        "commands": fixture["commands"][:1],
                    },
                    headers={"X-SpecCircuit-Surface": "drakon"},
                ).text,
            }
    digests = {
        "promoted_revision": promotion["behaviorRevision"],
        "desired_revision": outcome["resultingRevision"],
        "transaction_diff": program_digest(outcome["diff"]),
        "resolution_revision": resolved["behaviorRevision"],
        "comparison_id": compared["comparisonId"],
        "comparison_diff": program_digest(compared["diff"]),
        "publication_plan": preview["planDigest"],
        "publication_payloads": program_digest(
            sorted((a["artifactKind"], a["payloadDigest"]) for a in preview["artifacts"])
        ),
    }
    return digests, texts


def test_api_cli_and_web_builders_produce_identical_digests(tmp_path) -> None:
    api, texts = _scenario(tmp_path / "api", "api")
    cli, _ = _scenario(tmp_path / "cli", "cli")
    headless, _ = _scenario(tmp_path / "headless", "api", graphics=False)
    assert api == cli == headless
    assert api["desired_revision"] != api["promoted_revision"]
    assert texts


@pytest.mark.parametrize(
    "name",
    [
        "behavior_history_text_v1",
        "reconciliation_text_v1",
        "semantic_comparison_text_v1",
        "behavior_transaction_text_v1",
    ],
)
def test_text_projections_are_byte_stable_goldens(tmp_path, name) -> None:
    _digests, texts = _scenario(tmp_path, "api")
    golden = _GOLDEN / f"{name}.txt"
    if _UPDATE or not golden.exists():
        golden.parent.mkdir(parents=True, exist_ok=True)
        golden.write_text(texts[name])
    assert texts[name] == golden.read_text()
    again, texts_again = _scenario(tmp_path / "again", "api")
    assert texts_again[name] == texts[name]


def test_cli_lists_publication_records_and_unsettled_writes(tmp_path) -> None:
    cli = _Cli(program_settings(tmp_path), tmp_path)
    cli.run("project", "create", "--name", "Parity", "--id", PROJECT)

    assert cli.run("publications", PROJECT) == {"records": []}
    assert cli.run("publications", PROJECT, "--unsettled") == {"records": []}
