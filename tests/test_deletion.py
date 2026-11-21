from __future__ import annotations

import base64
import inspect
import json
import sqlite3
import time
from pathlib import Path

import pytest

from speccircuit_adapters.migrations import HEAD_REVISION
from speccircuit_adapters.program import PROGRAM_GLOBAL_TABLES, PROGRAM_TABLES
from speccircuit_adapters.verification import SQLiteVerificationStore
from speccircuit_api.config import Settings
from speccircuit_api.deletion import RunDeletionService, RunNotFoundError, main
from speccircuit_core.events import EventType, Recorder, SQLiteEventStore, replay_timeline
from speccircuit_core.graph import GraphStore
from speccircuit_core.projections import ProjectionStore
from speccircuit_core.runtime import SQLitePromptStore, SQLiteRequestCache
from speccircuit_pr_review import PrReviewArtifactStore
from support.db import migrated_path, migrated_url

VERIFICATION_RUN_TABLES = {
    "verification_requests",
    "verification_attempts",
    "verification_evidence",
    "verification_claim_assessments",
    "verification_gate_decisions",
    "verification_gate_selection",
    "verification_change_provenance",
}
APPLICATION_TABLES = {
    *VERIFICATION_RUN_TABLES,
    "verification_policy_versions",
    "events",
    "projection_runs",
    "projection_steps",
    "projection_findings",
    "projection_attention_queue",
    "projection_cost_rollup",
    "projection_applied_events",
    "projection_checkpoint",
    "graph_snapshots",
    "source_snapshots",
    "pr_review_metadata",
    "pr_review_diffs",
    "pr_review_sources",
    "pr_review_revision_sources",
    "pr_review_behavior_comparisons",
    "pr_review_feedback",
    "pr_review_blast_seeds",
    "pr_review_conventions",
    "runtime_cache",
    "prompt_bodies",
    # Persistent program (0002): project-scoped, plus the global deletion audit.
    *PROGRAM_TABLES,
    *PROGRAM_GLOBAL_TABLES,
}
# Alembic's revision bookkeeping is global migration state, never application data: it is
# outside the application table inventory and no deletion touches it.
MIGRATION_TABLES = {"alembic_version"}
# Program tables are project-scoped: run deletion tombstones their run references (see
# test_program_store.py) and deletes only the run's snapshot coverage.
RUN_TABLES = (
    APPLICATION_TABLES
    - {
        "projection_applied_events",
        "projection_checkpoint",
        "runtime_cache",
        "verification_policy_versions",
    }
    - set(PROGRAM_TABLES)
    - set(PROGRAM_GLOBAL_TABLES)
) | {"program_snapshot_coverage"}


def _create_schema(path: Path) -> None:
    url = migrated_url(path)
    event_store = SQLiteEventStore(url)
    projections = ProjectionStore(url)
    graph = GraphStore(migrated_path(path))
    artifacts = PrReviewArtifactStore(migrated_path(path))
    cache = SQLiteRequestCache(migrated_path(path))
    prompts = SQLitePromptStore(migrated_path(path))
    verification = SQLiteVerificationStore(migrated_path(path))
    verification.close()
    prompts.close()
    cache.close()
    artifacts.close()
    graph.close()
    projections.close()
    event_store.close()


def _seed_run(path: Path, run_id: str) -> tuple[int, ...]:
    event_store = SQLiteEventStore(migrated_url(path))
    recorder = Recorder(event_store, run_id, "deletion-test")
    recorder.record(
        EventType.RUN_STARTED,
        {
            "flow_name": "pr-review-speccircuit-v2",
            "inputs": {"pr_url": f"https://example.test/{run_id}"},
            "step_names": ["review"],
        },
    )
    recorder.record(EventType.RUN_COMPLETED, {})
    events = tuple(event_store.read(run_id))
    event_store.close()

    projections = ProjectionStore(migrated_url(path))
    for event in events:
        projections.apply(event)
    projections.close()

    connection = sqlite3.connect(path)
    event_id = events[-1].id
    connection.execute(
        """
        INSERT INTO projection_findings(
            source_event_id, finding_index, run_id, body, data
        ) VALUES (?, 0, ?, 'finding', '{}')
        """,
        (event_id, run_id),
    )
    connection.execute(
        """
        INSERT INTO projection_attention_queue(
            request_id, run_id, status, requested_at, adjustments
        ) VALUES (?, ?, 'resolved', '2026-01-01T00:00:00+00:00', '{}')
        """,
        (f"{run_id}-attention", run_id),
    )
    connection.execute(
        """
        INSERT INTO projection_cost_rollup(
            run_id, step, skill, tokens_in, tokens_out, cost
        ) VALUES (?, 1, 'review', 2, 1, 0.1)
        """,
        (run_id,),
    )
    connection.execute(
        "INSERT INTO graph_snapshots(run_id, graph_json) VALUES (?, '{}')", (run_id,)
    )
    connection.execute(
        "INSERT INTO source_snapshots(run_id, path, source) VALUES (?, 'src/a.py', 'x = 1')",
        (run_id,),
    )
    for table in (
        "pr_review_metadata",
        "pr_review_diffs",
        "pr_review_sources",
        "pr_review_blast_seeds",
        "pr_review_conventions",
    ):
        connection.execute(
            f"INSERT INTO {table}(run_id, value_json) VALUES (?, '{{}}')", (run_id,)
        )
    connection.execute(
        """
        INSERT INTO pr_review_revision_sources(run_id, side, revision, value_json)
        VALUES (?, 'base', ?, '{}')
        """,
        (run_id, "1" * 40),
    )
    connection.execute(
        """
        INSERT INTO pr_review_behavior_comparisons(run_id, content_sha, value_json)
        VALUES (?, ?, '{}')
        """,
        (run_id, "2" * 64),
    )
    connection.execute(
        """
        INSERT INTO pr_review_feedback(
            id, run_id, comparison_id, comparison_content_sha, base_sha, head_sha,
            created_at, schema_version, value_json
        ) VALUES (?, ?, 'comparison', ?, ?, ?, '2026-01-01T00:00:00+00:00', 1, '{}')
        """,
        (f"{run_id}-feedback", run_id, "2" * 64, "1" * 40, "2" * 40),
    )
    connection.execute(
        """
        INSERT INTO prompt_bodies(content_hash, run_id, recorded_at, expires_at, body)
        VALUES (?, ?, ?, ?, 'prompt')
        """,
        (f"prompt-{run_id}", run_id, time.time(), time.time() + 3600),
    )
    connection.execute(
        """
        INSERT INTO program_snapshot_coverage(run_id, digest, body_json, recorded_at)
        VALUES (?, ?, '{}', '2026-01-01T00:00:00+00:00')
        """,
        (run_id, "3" * 64),
    )
    _seed_verification_rows(connection, run_id)
    connection.commit()
    connection.close()
    return tuple(event.id for event in events)


def _seed_verification_rows(connection: sqlite3.Connection, run_id: str) -> None:
    """Insert one row per run-scoped verification table plus a global audit row."""

    digest = "3" * 64
    stamp = "2026-01-01T00:00:00+00:00"
    request_id = f"{run_id}-request"
    attempt_id = f"{run_id}-attempt"
    decision_id = f"{run_id}-decision"
    connection.execute(
        """
        INSERT INTO verification_requests(
            request_id, run_id, digest, schema_version, created_at, body_json
        ) VALUES (?, ?, ?, 1, ?, '{}')
        """,
        (request_id, run_id, digest, stamp),
    )
    connection.execute(
        """
        INSERT INTO verification_attempts(
            attempt_id, run_id, request_id, attempt_number, status,
            cancellation_requested, plan_digest, run_spec_digest, environment_digest,
            failure_code, created_at, updated_at, body_json
        ) VALUES (?, ?, ?, 1, 'completed', 0, ?, ?, ?, NULL, ?, ?, '{}')
        """,
        (attempt_id, run_id, request_id, digest, digest, digest, stamp, stamp),
    )
    connection.execute(
        """
        INSERT INTO verification_evidence(
            evidence_id, run_id, request_id, attempt_id, check_id, status, digest, body_json
        ) VALUES (?, ?, ?, ?, 'chk', 'passed', ?, '{}')
        """,
        (f"{run_id}-evidence", run_id, request_id, attempt_id, digest),
    )
    connection.execute(
        """
        INSERT INTO verification_claim_assessments(
            assessment_id, run_id, request_id, attempt_id, claim_id, status, digest, body_json
        ) VALUES (?, ?, ?, ?, 'claim', 'supported', ?, '{}')
        """,
        (f"{run_id}-assessment", run_id, request_id, attempt_id, digest),
    )
    connection.execute(
        """
        INSERT INTO verification_gate_decisions(
            decision_id, run_id, request_id, attempt_id, scope_key, status, digest, body_json
        ) VALUES (?, ?, ?, ?, 'publication', 'blocked', ?, '{}')
        """,
        (decision_id, run_id, request_id, attempt_id, digest),
    )
    connection.execute(
        """
        INSERT INTO verification_gate_selection(
            request_id, scope_key, decision_id, run_id, selected_at
        ) VALUES (?, 'publication', ?, ?, ?)
        """,
        (request_id, decision_id, run_id, stamp),
    )
    connection.execute(
        """
        INSERT INTO verification_change_provenance(
            provenance_id, run_id, comparison_id, digest, body_json
        ) VALUES (?, ?, 'comparison', ?, '{}')
        """,
        (f"{run_id}-provenance", run_id, digest),
    )
    connection.execute(
        """
        INSERT INTO verification_policy_versions(
            kind, resource_id, version, digest, actor, activated_at
        ) VALUES ('policy', 'pilot.python', 1, ?, 'operator', ?)
        """,
        (digest, stamp),
    )


def _write_artifacts(root: Path, run_id: str) -> dict[Path, bytes]:
    """Lay out ``<root>/<run_id>/<digest>`` files the way the artifact root does."""

    directory = root / run_id
    directory.mkdir(parents=True, exist_ok=True)
    written: dict[Path, bytes] = {}
    for index in range(2):
        path = directory / (str(index) * 64)
        content = f"artifact {index} of {run_id}".encode()
        path.write_bytes(content)
        path.chmod(0o600)
        written[path] = content
    return written


def _write_note(path: Path, run_id: str, *, body: str = "retained source") -> bytes:
    header = base64.urlsafe_b64encode(
        json.dumps(
            {
                "key": path.stem,
                "metadata": {"run_id": run_id},
                "tags": ["review-context"],
                "title": "Review context",
            },
            separators=(",", ":"),
            sort_keys=True,
        ).encode()
    ).decode("ascii")
    content = f"<!-- speccircuit-knowledge: {header} -->\n# Review context\n\n{body}".encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return content


def _counts_for_run(path: Path, run_id: str) -> dict[str, int]:
    connection = sqlite3.connect(path)
    counts = {
        table: int(
            connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE run_id = ?", (run_id,)
            ).fetchone()[0]
        )
        for table in RUN_TABLES
    }
    connection.close()
    return counts


def _database_snapshot(path: Path) -> dict[str, list[tuple[object, ...]]]:
    connection = sqlite3.connect(path)
    result = {
        table: connection.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
        for table in sorted(APPLICATION_TABLES)
    }
    connection.close()
    return result


def _fixture(tmp_path: Path) -> tuple[Path, Path, tuple[int, ...], tuple[int, ...]]:
    database = tmp_path / "deletion.db"
    vault = tmp_path / "knowledge"
    _create_schema(database)
    target_ids = _seed_run(database, "target-run")
    unrelated_ids = _seed_run(database, "unrelated-run")
    _write_artifacts(tmp_path / "artifacts", "target-run")
    _write_artifacts(tmp_path / "artifacts", "unrelated-run")
    connection = sqlite3.connect(database)
    connection.execute(
        "INSERT INTO runtime_cache VALUES ('live-shared', '{}', ?)",
        (time.time() + 3600,),
    )
    connection.execute(
        "INSERT INTO runtime_cache VALUES ('expired-shared', '{}', ?)",
        (time.time() - 1,),
    )
    connection.commit()
    connection.close()
    return database, vault, target_ids, unrelated_ids


def test_completed_run_deletion_leaves_no_attributable_residue_and_preserves_other_run(
    tmp_path: Path,
) -> None:
    database, vault, target_ids, unrelated_ids = _fixture(tmp_path)
    matching_note = vault / "review-context" / "repo" / "target.md"
    unrelated_note = vault / "review-context" / "repo" / "unrelated.md"
    _write_note(matching_note, "target-run")
    unrelated_content = _write_note(unrelated_note, "unrelated-run")

    before = sqlite3.connect(database)
    checkpoint = before.execute(
        "SELECT event_id FROM projection_checkpoint WHERE singleton = 1"
    ).fetchone()[0]
    table_names = {
        row[0]
        for row in before.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    policy_rows_before = before.execute(
        "SELECT COUNT(*) FROM verification_policy_versions"
    ).fetchone()[0]
    before.close()
    assert table_names == APPLICATION_TABLES | MIGRATION_TABLES
    artifact_root = tmp_path / "artifacts"
    unrelated_artifacts = {
        path: path.read_bytes() for path in (artifact_root / "unrelated-run").iterdir()
    }

    result = RunDeletionService(database, vault, artifact_root=artifact_root).delete_run(
        "target-run"
    )

    assert result.deleted_knowledge_notes == 1
    assert result.deleted_artifact_files == 2
    assert all(count == 0 for count in _counts_for_run(database, "target-run").values())
    assert all(count > 0 for count in _counts_for_run(database, "unrelated-run").values())
    assert not matching_note.exists()
    assert unrelated_note.read_bytes() == unrelated_content
    assert not (artifact_root / "target-run").exists()
    assert {p: p.read_bytes() for p in (artifact_root / "unrelated-run").iterdir()} == (
        unrelated_artifacts
    )

    event_store = SQLiteEventStore(migrated_url(database))
    with pytest.raises(ValueError, match="run does not exist"):
        replay_timeline(event_store, "target-run")
    assert len(replay_timeline(event_store, "unrelated-run")) == 2
    event_store.close()

    connection = sqlite3.connect(database)
    applied_ids = {
        row[0] for row in connection.execute("SELECT event_id FROM projection_applied_events")
    }
    assert not applied_ids.intersection(target_ids)
    assert applied_ids.issuperset(unrelated_ids)
    assert connection.execute(
        "SELECT event_id FROM projection_checkpoint WHERE singleton = 1"
    ).fetchone()[0] == checkpoint
    assert connection.execute(
        "SELECT cache_key FROM runtime_cache ORDER BY cache_key"
    ).fetchall() == [("live-shared",)]
    # The protected policy activation audit is global and survives one-run deletion.
    assert (
        connection.execute("SELECT COUNT(*) FROM verification_policy_versions").fetchone()[0]
        == policy_rows_before
        == 2
    )
    assert connection.execute("SELECT version_num FROM alembic_version").fetchall() == [
        (HEAD_REVISION,)
    ]
    connection.close()


def test_artifact_deletion_refuses_symlinked_run_directories(tmp_path: Path) -> None:
    database, vault, *_ = _fixture(tmp_path)
    artifact_root = tmp_path / "artifacts"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_bytes(b"not ours")
    linked = artifact_root / "target-run" / "escape"
    linked.symlink_to(outside)
    before = _database_snapshot(database)

    with pytest.raises(ValueError, match="symlink"):
        RunDeletionService(database, vault, artifact_root=artifact_root).delete_run(
            "target-run"
        )

    assert _database_snapshot(database) == before
    assert (outside / "keep").read_bytes() == b"not ours"
    assert (artifact_root / "target-run" / ("0" * 64)).exists()


def test_selective_deletion_is_not_an_interface(tmp_path: Path) -> None:
    database, vault, *_ = _fixture(tmp_path)
    connection = sqlite3.connect(database)
    service = RunDeletionService(connection, vault)

    assert tuple(inspect.signature(service.delete_run).parameters) == ("run_id",)
    with pytest.raises(TypeError):
        service.delete_run("target-run", after_seq=1)  # type: ignore[call-arg]
    connection.close()
    with pytest.raises(SystemExit) as rejected:
        main(["target-run", "--after-seq", "1"])
    assert rejected.value.code == 2


def test_unknown_run_is_explicit_and_does_not_sweep_cache(tmp_path: Path, capsys) -> None:
    database, vault, *_ = _fixture(tmp_path)

    with pytest.raises(RunNotFoundError, match="run does not exist"):
        RunDeletionService(database, vault).delete_run("missing-run")

    settings = Settings(
        database_url=migrated_url(database),
        knowledge_vault_path=vault,
        demo_mode=True,
    )
    assert main(["missing-run"], settings_factory=lambda: settings) == 3
    assert json.loads(capsys.readouterr().out) == {
        "run_id": "missing-run",
        "status": "not_found",
    }
    connection = sqlite3.connect(database)
    assert connection.execute(
        "SELECT COUNT(*) FROM runtime_cache WHERE cache_key = 'expired-shared'"
    ).fetchone()[0] == 1
    connection.close()


def test_knowledge_note_requires_matching_run_metadata(tmp_path: Path) -> None:
    database, vault, *_ = _fixture(tmp_path)
    note = vault / "review-context" / "repo" / "current.md"
    content = _write_note(note, "replacement-run")

    result = RunDeletionService(database, vault).delete_run("target-run")

    assert result.deleted_knowledge_notes == 0
    assert note.read_bytes() == content


def test_injected_failure_rolls_back_database_cache_and_knowledge(tmp_path: Path) -> None:
    database, vault, *_ = _fixture(tmp_path)
    note = vault / "review-context" / "repo" / "target.md"
    content = _write_note(note, "target-run")
    before = _database_snapshot(database)
    artifact_root = tmp_path / "artifacts"
    artifacts_before = {
        path: (path.read_bytes(), path.stat().st_mode)
        for path in (artifact_root / "target-run").iterdir()
    }

    def fail() -> None:
        raise RuntimeError("injected deletion failure")

    with pytest.raises(RuntimeError, match="injected deletion failure"):
        RunDeletionService(
            database, vault, artifact_root=artifact_root, failure_injector=fail
        ).delete_run("target-run")

    assert _database_snapshot(database) == before
    assert note.read_bytes() == content
    assert {
        path: (path.read_bytes(), path.stat().st_mode)
        for path in (artifact_root / "target-run").iterdir()
    } == artifacts_before
