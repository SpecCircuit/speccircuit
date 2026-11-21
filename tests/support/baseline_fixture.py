"""Build a representative pre-migration (shape) database for migration tests.

The data is produced by the real product in demo mode, not hand-written rows: a completed
PR review with verification records and reviewer feedback, a forced re-review that is
then deleted with ``RunDeletionService``, a local Git review, and a run recorded under the
retired ``pr-review-speccircuit-v2`` manifest. Finally Alembic's bookkeeping table is dropped, so
the file is byte-for-byte the shape a pre-migration install has (fingerprint ``0001``,
no ``alembic_version``). It is rebuilt per test session rather than committed, because a
committed SQLite file would be large and opaque to review.
"""

from __future__ import annotations

import sqlite3
import subprocess
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from speccircuit_adapters.verification import SQLiteVerificationStore
from speccircuit_api.bootstrap import build_container
from speccircuit_api.config import Settings
from speccircuit_api.deletion import RunDeletionService
from speccircuit_api.demo import DEMO_PR_URL
from speccircuit_api.main import create_app
from speccircuit_core.events import EventType, Recorder, SQLiteEventStore
from speccircuit_core.projections import ProjectionStore
from speccircuit_verification import ProtectedRegistry
from speccircuit_verification.ports import PolicyActivationRecord
from support.db import migrated_path

RETIRED_MANIFEST = "pr-review-speccircuit-v2"


@dataclass(frozen=True)
class BaselineFixture:
    database: Path
    pr_run_id: str
    deleted_run_id: str
    local_run_id: str
    retired_run_id: str


def _git(repository: Path, *arguments: str) -> str:
    result = subprocess.run(
        ("git", "-C", str(repository), *arguments),
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _repository(root: Path) -> Path:
    repository = root / "service"
    (repository / "src").mkdir(parents=True)
    _git(repository, "init", "-b", "main")
    _git(repository, "config", "user.email", "fixture@example.test")
    _git(repository, "config", "user.name", "Fixture")
    (repository / "src" / "service.ts").write_text(
        "export function total(value: number): number {\n  return value;\n}\n",
        encoding="utf-8",
    )
    _git(repository, "add", ".")
    _git(repository, "commit", "-m", "base")
    _git(repository, "checkout", "-b", "feature")
    (repository / "src" / "service.ts").write_text(
        "export function total(value: number): number {\n  return value + 1;\n}\n",
        encoding="utf-8",
    )
    _git(repository, "add", ".")
    _git(repository, "commit", "-m", "change")
    return repository


def _seed_retired_manifest_run(database: Path, run_id: str) -> None:
    url = f"sqlite:///{database}"
    events = SQLiteEventStore(url)
    recorder = Recorder(events, run_id, "fixture")
    recorder.record(
        EventType.RUN_STARTED,
        {
            "flow_name": RETIRED_MANIFEST,
            "inputs": {"pr_url": "https://demo.local/retired/1"},
            "step_names": ["review"],
        },
    )
    recorder.record(EventType.RUN_COMPLETED, {})
    projections = ProjectionStore(url)
    projections.catch_up(events)
    projections.close()
    events.close()


def build_baseline_database(directory: Path) -> BaselineFixture:
    directory.mkdir(parents=True, exist_ok=True)
    database = migrated_path(directory / "baseline.sqlite")
    approved = directory / "approved"
    repository = _repository(approved)
    settings = Settings(
        database_url=f"sqlite:///{database}",
        knowledge_vault_path=directory / "knowledge",
        demo_mode=True,
        allowed_pr_hosts=("demo.local",),
        allowed_local_repository_roots=(approved,),
        max_source_files=10,
        max_turns=4,
        tool_call_budget=4,
    )
    with TestClient(create_app(build_container(settings))) as client:
        first = client.post("/api/runs", json={"pr_url": DEMO_PR_URL})
        assert first.status_code == 202, first.text
        pr_run_id = first.json()["id"]
        detail = client.get(f"/api/runs/{pr_run_id}").json()
        comparison = client.get(f"/api/runs/{pr_run_id}/behavior-comparison").json()[
            "comparison"
        ]
        feedback = client.post(
            f"/api/runs/{pr_run_id}/behavior-comparison/feedback",
            json={
                "schemaVersion": 1,
                "comparisonId": comparison["id"],
                "comparisonContentSha": detail["behavior_comparison"]["content_sha"],
                "baseSha": comparison["baseSha"],
                "headSha": comparison["headSha"],
                "behaviorReviewId": comparison["behaviors"][0]["id"],
                "verdict": "partially_correct",
                "correction": "The fixture correction.",
                "comment": "Fixture feedback.",
            },
        )
        assert feedback.status_code == 201, feedback.text

        forced = client.post("/api/runs", json={"pr_url": DEMO_PR_URL, "force": True})
        assert forced.status_code == 202, forced.text
        deleted_run_id = forced.json()["id"]

        local = client.post(
            "/api/local-reviews",
            json={
                "repositoryPath": str(repository),
                "baseRef": "main",
                "headRef": "feature",
                "useMergeBase": True,
            },
        )
        assert local.status_code == 202, local.text
        local_run_id = local.json()["runId"]

    # The global protected-policy activation audit (never run-attributable).
    registry = ProtectedRegistry.installed()
    policy = registry.policy(settings.verification_policy_id, settings.verification_policy_version)
    store = SQLiteVerificationStore(database)
    store.record_policy_activation(
        PolicyActivationRecord(
            kind="policy",
            resource_id=policy.policy_id,
            version=policy.version,
            digest=policy.digest(),
            actor="fixture-operator",
            activated_at=datetime(2026, 9, 8, 12, 0, tzinfo=UTC),
        )
    )
    store.close()

    retired_run_id = "retired-run"
    _seed_retired_manifest_run(database, retired_run_id)
    RunDeletionService(
        database,
        directory / "knowledge",
        artifact_root=settings.verification_artifact_root,
    ).delete_run(deleted_run_id)

    with closing(sqlite3.connect(database)) as connection:
        # Return to the exact pre-migration shape: no version table and none of
        # the tables later revisions add (0002: the persistent program). A later revision
        # that alters a 0001 table must also undo that change here.
        later_tables = [
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
                " AND (name LIKE 'program\\_%' ESCAPE '\\' OR name = 'project_events')"
            )
        ]
        for table in later_tables:
            connection.execute(f"DROP TABLE {table}")
        connection.execute("DROP TABLE alembic_version")
        connection.commit()
        connection.execute("PRAGMA journal_mode = DELETE")
    return BaselineFixture(
        database=database,
        pr_run_id=pr_run_id,
        deleted_run_id=deleted_run_id,
        local_run_id=local_run_id,
        retired_run_id=retired_run_id,
    )
