"""Start the demo API for the browser tests on a scratch database (tests only).

    uv run python e2e/serve_api.py --port 8765

Each start wipes and recreates its state directory (``apps/web/.e2e-state`` by default):
a database built by the real migrations, the deterministic demo providers, and program
writes attributed to a fixed test operator. It never reads a ``.env`` file or a database
it did not create. Before serving, it seeds through the API itself:

* one reviewed demo pull request and a reference project that promoted its behavior, so
  the tests can read the run and comparison identifiers they need over HTTP;
* one synthetic review whose only behavior is a fresh-ID rename of that behavior, which a
  single demo pull request cannot produce and which makes reconciliation report an
  ambiguous candidate.

The process then becomes ``uvicorn speccircuit_api.main:app``, exactly what an operator starts.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

WEB_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = WEB_ROOT.parents[1]
DEFAULT_STATE = WEB_ROOT / ".e2e-state"
# Written into a state directory this script created; only such a directory is ever wiped.
MARKER = ".speccircuit-e2e-state"
OPERATOR = "e2e.operator"
REFERENCE_PROJECT = "prj_e2e_reference"
REFERENCE_ATTACHMENT = "att_e2e_reference"
RENAME_RUN = "run_e2e_rename"
DEMO_HOST = "demo.local"
DEMO_REPOSITORY = "DEMO/sample"


def _environment(state: Path) -> dict[str, str]:
    """Every setting that decides where data goes or what the API may reach."""

    return {
        "SPECCIRCUIT_DATABASE_URL": f"sqlite:///{state / 'speccircuit.db'}",
        "SPECCIRCUIT_KNOWLEDGE_VAULT_PATH": str(state / "knowledge"),
        "SPECCIRCUIT_VERIFICATION_ARTIFACT_ROOT": str(state / "artifacts"),
        "SPECCIRCUIT_VERIFICATION_WORKSPACE_ROOT": str(state / "workspaces"),
        "SPECCIRCUIT_DEMO_MODE": "true",
        "SPECCIRCUIT_ALLOWED_PR_HOSTS": f'["{DEMO_HOST}"]',
        "SPECCIRCUIT_OPERATOR_ID": OPERATOR,
        "SPECCIRCUIT_PROGRAM_WRITES_ENABLED": "true",
        "SPECCIRCUIT_GRAPHICAL_DRAKON_ENABLED": "true",
        "SPECCIRCUIT_PUBLICATION_ENABLED": "false",
        "SPECCIRCUIT_VERIFICATION_MODE": "shadow",
    }


def _require(response, expected: int):
    if response.status_code != expected:
        raise SystemExit(
            f"seeding failed: {response.request.method} {response.request.url.path} "
            f"returned {response.status_code}"
        )
    return response.json()


def _seed(database: Path) -> None:
    from fastapi.testclient import TestClient

    from speccircuit_api.demo import DEMO_PR_URL
    from speccircuit_api.main import app
    from speccircuit_core.behavior import BehaviorModel
    from support.program_api import seed_renamed_review

    with TestClient(app) as client:
        run_id = _require(client.post("/api/runs", json={"pr_url": DEMO_PR_URL}), 202)["id"]
        run = _require(client.get(f"/api/runs/{run_id}"), 200)
        if run["status"] != "completed":
            raise SystemExit(f"seeding failed: the demo review ended as {run['status']}")
        comparison = _require(client.get(f"/api/runs/{run_id}/behavior-comparison"), 200)
        _require(
            client.post(
                "/api/projects",
                json={"projectId": REFERENCE_PROJECT, "name": "E2E reference (do not edit)"},
            ),
            201,
        )
        _require(
            client.post(
                f"/api/projects/{REFERENCE_PROJECT}/attachments",
                json={
                    "attachmentId": REFERENCE_ATTACHMENT,
                    "providerKind": "bitbucket_dc",
                    "host": DEMO_HOST,
                    "repositoryKey": DEMO_REPOSITORY,
                },
            ),
            201,
        )
        promotion = _require(
            client.post(
                f"/api/projects/{REFERENCE_PROJECT}/promotions",
                json={
                    "promotionId": "prm_e2e_reference",
                    "attachmentId": REFERENCE_ATTACHMENT,
                    "runId": run_id,
                    "comparisonContentSha": run["behavior_comparison"]["content_sha"],
                    "comparisonItemId": comparison["comparison"]["behaviors"][0]["id"],
                    "side": "before",
                    "rationale": "Baseline for the browser tests",
                },
            ),
            201,
        )
        behavior_id = promotion["projectBehaviorId"]
        revision = _require(
            client.get(
                f"/api/projects/{REFERENCE_PROJECT}/behaviors/{behavior_id}/revisions/"
                f"{promotion['behaviorRevision']}"
            ),
            200,
        )
        content_sha = seed_renamed_review(
            str(database), RENAME_RUN, BehaviorModel.model_validate(revision["body"])
        )
        # Recording it for the reference project makes its identifiers readable over HTTP.
        _require(
            client.post(
                f"/api/projects/{REFERENCE_PROJECT}/reconciliations",
                json={
                    "attachmentId": REFERENCE_ATTACHMENT,
                    "runId": RENAME_RUN,
                    "contentSha": content_sha,
                },
            ),
            201,
        )


def _fresh_state(state: Path) -> Path:
    state = state.resolve()
    if state.exists():
        if not (state / MARKER).is_file():
            raise SystemExit(f"refusing to wipe {state}: it was not created by this script")
        shutil.rmtree(state)
    state.mkdir(parents=True)
    (state / MARKER).write_text("scratch state of apps/web/e2e/serve_api.py\n", encoding="utf-8")
    return state


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE)
    arguments = parser.parse_args()

    state = _fresh_state(arguments.state_dir)
    os.environ.update(_environment(state))
    # Settings read ``.env`` from the working directory; the scratch directory has none.
    os.chdir(state)
    sys.path.insert(0, str(REPO_ROOT / "tests"))

    from speccircuit_adapters.migrations import upgrade

    database = state / "speccircuit.db"
    upgrade(database, backup_dir=state / "backups")
    _seed(database)

    sys.stdout.flush()
    os.execv(
        sys.executable,
        [
            sys.executable,
            "-m",
            "uvicorn",
            "speccircuit_api.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(arguments.port),
            "--log-level",
            "warning",
        ],
    )


if __name__ == "__main__":
    main()
