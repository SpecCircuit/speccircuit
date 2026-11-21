"""Migration foundation: frozen baseline, stamping, upgrade, backup, and restore.

Covered: a fresh schema equals the frozen fingerprint and stores create nothing; only an
exact baseline is stamped and unknown shapes are refused; row counts, content, and every
stored digest are preserved; upgrades are idempotent and resumable; a verified backup comes
first and restore returns the exact prior state.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from speccircuit_adapters.migrations import (
    BASELINE_REVISION,
    FROZEN_FINGERPRINTS,
    HEAD_REVISION,
    REVISIONS,
    BackupVerificationError,
    DigestVerificationError,
    MigrationLockedError,
    SchemaAheadError,
    SchemaBehindHeadError,
    UnknownSchemaError,
    backup,
    current_revision,
    inspect,
    load_backup,
    reference_fingerprint,
    registered_verifiers,
    require_head,
    restore,
    row_counts,
    schema_fingerprint,
    script_revisions,
    table_content_digests,
    upgrade,
    verify,
)
from speccircuit_adapters.verification import SQLiteVerificationStore
from speccircuit_api.db_cli import main as db_main
from speccircuit_core.events import SQLiteEventStore
from speccircuit_core.graph import GraphStore
from speccircuit_core.projections import ProjectionStore
from speccircuit_core.runtime import SQLitePromptStore, SQLiteRequestCache
from speccircuit_core.sqlite import SchemaNotInitializedError
from speccircuit_pr_review import PrReviewArtifactStore
from support.baseline_fixture import RETIRED_MANIFEST, BaselineFixture, build_baseline_database

_ROOT = Path(__file__).parents[1]
_AS_BUILT_SQL = _ROOT / "tests" / "fixtures" / "migrations" / "as_built_baseline_schema.sql"
_VERSIONS = (
    _ROOT / "packages" / "adapters" / "src" / "speccircuit_adapters" / "migrations" / "versions"
)
_STORE_MODULES = (
    "packages/core/src/speccircuit_core/events/store.py",
    "packages/core/src/speccircuit_core/projections/__init__.py",
    "packages/core/src/speccircuit_core/graph/graph_store.py",
    "packages/core/src/speccircuit_core/runtime/cache.py",
    "packages/core/src/speccircuit_core/runtime/prompt_store.py",
    "packages/adapters/src/speccircuit_adapters/verification/sqlite_store.py",
    "packages/verticals/pr-review/src/speccircuit_pr_review/artifacts.py",
)
_DIGEST_TABLES = {
    "events",
    "pr_review_behavior_comparisons",
    "verification_requests",
    "verification_attempts",
    "verification_evidence",
    "verification_claim_assessments",
    "verification_gate_decisions",
}


@pytest.fixture(scope="module")
def baseline(tmp_path_factory: pytest.TempPathFactory) -> BaselineFixture:
    return build_baseline_database(tmp_path_factory.mktemp("baseline-fixture"))


def _copy(fixture: BaselineFixture, target: Path) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(fixture.database, target)
    return target


def _as_built(path: Path) -> Path:
    with closing(sqlite3.connect(path)) as connection:
        connection.executescript(_AS_BUILT_SQL.read_text(encoding="utf-8"))
        connection.execute(
            "INSERT OR IGNORE INTO projection_checkpoint(singleton, event_id) VALUES (1, 0)"
        )
        connection.commit()
    return path


def _fingerprint(path: Path) -> str:
    with closing(sqlite3.connect(path)) as connection:
        return schema_fingerprint(connection)


def _content(path: Path) -> tuple[dict[str, int], dict[str, str]]:
    with closing(sqlite3.connect(path)) as connection:
        return row_counts(connection), table_content_digests(connection)


# --- Fresh schema ------------------------------------------------------------------------


def test_revision_chain_and_frozen_fingerprints_are_complete() -> None:
    assert script_revisions() == REVISIONS
    assert REVISIONS[0] == BASELINE_REVISION
    assert BASELINE_REVISION == "0001"
    assert REVISIONS[-1] == HEAD_REVISION
    assert set(FROZEN_FINGERPRINTS) == set(REVISIONS)
    for revision in REVISIONS:
        assert reference_fingerprint(revision) == FROZEN_FINGERPRINTS[revision]
    files = sorted(path.name for path in _VERSIONS.glob("*.py"))
    assert [name.split("_", 1)[0] for name in files] == list(REVISIONS)


def test_fresh_migrated_database_equals_the_frozen_as_built_baseline(tmp_path: Path) -> None:
    as_built = _as_built(tmp_path / "as-built.sqlite")
    fresh = tmp_path / "fresh.sqlite"
    report = upgrade(fresh, backup_dir=tmp_path / "backups")

    assert report.status == "upgraded"
    assert report.from_status == "empty"
    assert report.backup is None  # nothing existed to back up
    assert report.applied == REVISIONS
    assert _fingerprint(as_built) == FROZEN_FINGERPRINTS[BASELINE_REVISION]
    assert _fingerprint(fresh) == FROZEN_FINGERPRINTS[HEAD_REVISION] == report.fingerprint
    assert current_revision(fresh) == HEAD_REVISION
    assert inspect(fresh).status == "at_head"
    with closing(sqlite3.connect(fresh)) as connection:
        assert connection.execute("SELECT * FROM projection_checkpoint").fetchall() == [(1, 0)]


def test_stores_never_create_tables(tmp_path: Path) -> None:
    for module in _STORE_MODULES:
        source = (_ROOT / module).read_text(encoding="utf-8")
        assert "CREATE TABLE" not in source and "CREATE INDEX" not in source, module

    database = tmp_path / "unmigrated.sqlite"
    url = f"sqlite:///{database}"
    for factory in (
        lambda: SQLiteEventStore(url),
        lambda: ProjectionStore(url),
        lambda: GraphStore(database),
        lambda: PrReviewArtifactStore(database),
        lambda: SQLiteRequestCache(database),
        lambda: SQLitePromptStore(database),
        lambda: SQLiteVerificationStore(database),
    ):
        with pytest.raises(SchemaNotInitializedError, match="speccircuit-db upgrade"):
            factory()
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] == 0


# --- Stamping and preservation -----------------------------------------------------------


def _assert_preserved(after: tuple[dict, dict], before: tuple[dict, dict]) -> None:
    """Every pre-existing table keeps its rows and digest; tables later revisions add are
    created empty."""

    after_counts, after_digests = after
    before_counts, before_digests = before
    assert {table: after_counts[table] for table in before_counts} == before_counts
    assert {table: after_digests[table] for table in before_digests} == before_digests
    assert all(count == 0 for table, count in after_counts.items() if table not in before_counts)


def test_representative_phase1_database_is_stamped_and_preserved(
    baseline: BaselineFixture, tmp_path: Path
) -> None:
    database = _copy(baseline, tmp_path / "db" / "baseline.sqlite")
    before_counts, before_digests = _content(database)
    assert inspect(database).status == "unmanaged_baseline"
    assert _fingerprint(database) == FROZEN_FINGERPRINTS[BASELINE_REVISION]
    with closing(sqlite3.connect(database)) as connection:
        runs = dict(connection.execute("SELECT run_id, flow_name FROM projection_runs"))
        assert runs[baseline.retired_run_id] == RETIRED_MANIFEST
        assert baseline.deleted_run_id not in runs
        assert baseline.pr_run_id in runs and baseline.local_run_id in runs
    # The fixture really holds every hash-carrying kind of body.
    for table in _DIGEST_TABLES | {"pr_review_feedback", "verification_policy_versions"}:
        assert before_counts[table] > 0, table

    report = upgrade(database, backup_dir=tmp_path / "backups")

    assert report.status == "upgraded"
    assert report.stamped is True
    assert report.from_status == "unmanaged_baseline"
    assert report.backup is not None
    assert report.backup.row_counts == before_counts
    assert report.backup.table_digests == before_digests
    after_counts, after_digests = _content(database)
    _assert_preserved((after_counts, after_digests), (before_counts, before_digests))
    assert report.fingerprint == FROZEN_FINGERPRINTS[HEAD_REVISION]
    checked = {check.table: check for check in report.digest_checks}
    for table in _DIGEST_TABLES:
        assert checked[table].rows_checked == before_counts[table]
        assert checked[table].ok
    assert {check.name for check in report.digest_checks} <= {
        verifier.name for verifier in registered_verifiers()
    }
    assert verify(database).ok


def test_upgrade_is_idempotent(baseline: BaselineFixture, tmp_path: Path) -> None:
    database = _copy(baseline, tmp_path / "baseline.sqlite")
    upgrade(database, backup_dir=tmp_path / "backups")
    content = _content(database)
    backups = sorted((tmp_path / "backups").iterdir())

    again = upgrade(database, backup_dir=tmp_path / "backups")

    assert again.status == "noop"
    assert again.applied == ()
    assert again.backup is None
    assert _content(database) == content
    assert sorted((tmp_path / "backups").iterdir()) == backups


def test_unknown_newer_drifted_and_partial_shapes_are_refused(tmp_path: Path) -> None:
    extra = _as_built(tmp_path / "extra.sqlite")
    with closing(sqlite3.connect(extra)) as connection:
        connection.execute("CREATE TABLE operator_notes (id INTEGER PRIMARY KEY)")
    assert inspect(extra).status == "unmanaged_unknown"
    with pytest.raises(UnknownSchemaError):
        upgrade(extra, backup_dir=tmp_path / "backups")
    assert inspect(extra).status == "unmanaged_unknown"

    newer = tmp_path / "newer.sqlite"
    upgrade(newer, backup_dir=tmp_path / "backups")
    with closing(sqlite3.connect(newer)) as connection:
        connection.execute("UPDATE alembic_version SET version_num = '9999'")
        connection.commit()
    assert inspect(newer).status == "ahead_unknown"
    with pytest.raises(SchemaAheadError):
        upgrade(newer, backup_dir=tmp_path / "backups")
    with pytest.raises(SchemaAheadError):
        require_head(newer)

    drifted = tmp_path / "drifted.sqlite"
    upgrade(drifted, backup_dir=tmp_path / "backups")
    with closing(sqlite3.connect(drifted)) as connection:
        connection.execute("CREATE INDEX operator_index ON events(actor)")
    assert inspect(drifted).status == "drifted"
    with pytest.raises(UnknownSchemaError):
        upgrade(drifted, backup_dir=tmp_path / "backups")
    with pytest.raises(UnknownSchemaError):
        require_head(drifted)

    # A table whose DDL differs from the baseline is never a partial baseline.
    altered = tmp_path / "altered.sqlite"
    with closing(sqlite3.connect(altered)) as connection:
        connection.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, run_id TEXT)")
    assert inspect(altered).status == "unmanaged_unknown"
    with pytest.raises(UnknownSchemaError):
        upgrade(altered, backup_dir=tmp_path / "backups", adopt_partial_baseline=True)


def test_partial_baseline_is_adopted_only_on_request(tmp_path: Path) -> None:
    partial = tmp_path / "partial.sqlite"
    sql = "".join(
        line
        for line in _AS_BUILT_SQL.read_text(encoding="utf-8").splitlines(keepends=True)
        if not line.startswith("--")
    )
    statements = [
        statement
        for statement in sql.split(";\n")
        if statement.startswith(("CREATE TABLE events", "CREATE INDEX events_run_seq"))
    ]
    assert len(statements) == 2
    with closing(sqlite3.connect(partial)) as connection:
        for statement in statements:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO events(run_id, seq, timestamp, type, actor, payload,"
            " schema_version, content_hash) VALUES ('r', 1, 't', 'x', 'a', '{}', 1, 'h')"
        )
        connection.commit()
    assert inspect(partial).status == "unmanaged_partial_baseline"
    with pytest.raises(UnknownSchemaError, match="adopt-partial-baseline"):
        upgrade(partial, backup_dir=tmp_path / "backups")
    assert current_revision(partial) is None

    # A deliberately invalid stored event body must not be silently migrated either.
    with pytest.raises(DigestVerificationError):
        upgrade(partial, backup_dir=tmp_path / "backups", adopt_partial_baseline=True)
    with closing(sqlite3.connect(partial)) as connection:
        connection.execute("DELETE FROM events")
        connection.commit()

    report = upgrade(partial, backup_dir=tmp_path / "backups", adopt_partial_baseline=True)
    assert report.stamped is True
    assert "projection_runs" in report.adopted_objects
    assert "events" not in report.adopted_objects
    assert _fingerprint(partial) == FROZEN_FINGERPRINTS[HEAD_REVISION]
    with closing(sqlite3.connect(partial)) as connection:
        assert connection.execute("SELECT * FROM projection_checkpoint").fetchall() == [(1, 0)]


def test_tampered_body_blocks_upgrade_and_fails_verify(
    baseline: BaselineFixture, tmp_path: Path
) -> None:
    database = _copy(baseline, tmp_path / "baseline.sqlite")
    with closing(sqlite3.connect(database)) as connection:
        event_id = connection.execute("SELECT MIN(id) FROM events").fetchone()[0]
        connection.execute("UPDATE events SET actor = 'tampered' WHERE id = ?", (event_id,))
        connection.commit()
    before = _content(database)

    with pytest.raises(DigestVerificationError):
        upgrade(database, backup_dir=tmp_path / "backups")
    assert _content(database) == before
    assert current_revision(database) is None

    managed = _copy(baseline, tmp_path / "managed.sqlite")
    upgrade(managed, backup_dir=tmp_path / "backups")
    with closing(sqlite3.connect(managed)) as connection:
        connection.execute(
            "UPDATE pr_review_behavior_comparisons SET content_sha = ?", ("0" * 64,)
        )
        connection.commit()
    result = verify(managed)
    assert not result.ok
    failing = {check.name: check for check in result.digest_checks if not check.ok}
    assert set(failing) == {"pr_review_behavior_comparisons.content_sha"}
    assert failing["pr_review_behavior_comparisons.content_sha"].failing_keys


# --- Idempotence and resumption ----------------------------------------------------------


def test_interrupted_revision_rolls_back_and_rerun_completes(tmp_path: Path) -> None:
    database = tmp_path / "interrupted.sqlite"

    def interrupt(revision: str) -> None:
        if revision == HEAD_REVISION:
            raise RuntimeError("interrupted inside the head revision")

    with pytest.raises(RuntimeError, match="interrupted"):
        upgrade(database, backup_dir=tmp_path / "backups", after_revision=interrupt)
    expected = REVISIONS[-2] if len(REVISIONS) > 1 else None
    assert current_revision(database) == expected
    if expected is None:
        with closing(sqlite3.connect(database)) as connection:
            assert connection.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] == 0
    else:
        assert inspect(database).status == "at_revision"

    report = upgrade(database, backup_dir=tmp_path / "backups")
    assert report.status == "upgraded"
    assert _fingerprint(database) == FROZEN_FINGERPRINTS[HEAD_REVISION]


def test_killed_process_mid_revision_leaves_a_resumable_database(tmp_path: Path) -> None:
    database = tmp_path / "killed.sqlite"
    script = (
        "import os, sys\n"
        "from speccircuit_adapters.migrations import HEAD_REVISION, upgrade\n"
        "def kill(revision):\n"
        "    if revision == HEAD_REVISION:\n"
        "        os._exit(9)\n"
        "upgrade(sys.argv[1], backup_dir=sys.argv[2], after_revision=kill)\n"
    )
    result = subprocess.run(
        (sys.executable, "-c", script, str(database), str(tmp_path / "backups")),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 9, result.stderr
    assert current_revision(database) == (REVISIONS[-2] if len(REVISIONS) > 1 else None)

    upgrade(database, backup_dir=tmp_path / "backups")
    assert inspect(database).status == "at_head"
    assert verify(database).ok


def test_concurrent_upgrade_is_refused_by_the_migration_lock(tmp_path: Path) -> None:
    database = tmp_path / "locked.sqlite"
    lock = os.open(tmp_path / "locked.sqlite.migrate-lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(MigrationLockedError):
            upgrade(database, backup_dir=tmp_path / "backups")
    finally:
        os.close(lock)
    assert upgrade(database, backup_dir=tmp_path / "backups").status == "upgraded"


# --- Backup and restore ------------------------------------------------------------------


def test_backup_is_verified_and_restore_returns_the_exact_prior_state(
    baseline: BaselineFixture, tmp_path: Path
) -> None:
    database = _copy(baseline, tmp_path / "baseline.sqlite")
    prior_fingerprint = _fingerprint(database)
    prior_content = _content(database)

    report = upgrade(database, backup_dir=tmp_path / "backups")
    record = report.backup
    assert record is not None
    assert record.revision is None
    assert record.fingerprint == prior_fingerprint
    assert stat_mode(record.path) == 0o600
    sidecar = json.loads(Path(f"{record.path}.json").read_text(encoding="utf-8"))
    assert sidecar["sha256"] == record.sha256
    assert load_backup(record.path) == record

    # Later writes after the upgrade are discarded by the restore.
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("DELETE FROM pr_review_feedback")
        connection.commit()

    restored = restore(record.path, database, pre_restore_backup_dir=tmp_path / "pre")
    assert restored.pre_restore_backup is not None
    assert restored.revision is None
    assert _fingerprint(database) == prior_fingerprint
    assert _content(database) == prior_content
    assert inspect(database).status == "unmanaged_baseline"
    with pytest.raises(SchemaBehindHeadError):
        require_head(database)

    # A restored database upgrades again to the same result.
    again = upgrade(database, backup_dir=tmp_path / "backups")
    assert again.status == "upgraded"
    _assert_preserved(_content(database), prior_content)


def test_tampered_or_unlabelled_backups_are_refused(tmp_path: Path) -> None:
    database = tmp_path / "source.sqlite"
    upgrade(database, backup_dir=tmp_path / "backups")
    record = backup(database, tmp_path / "manual")

    tampered = tmp_path / "tampered.sqlite3"
    shutil.copyfile(record.path, tampered)
    shutil.copyfile(f"{record.path}.json", f"{tampered}.json")
    with tampered.open("r+b") as handle:
        handle.seek(-1, os.SEEK_END)
        last = handle.read(1)
        handle.seek(-1, os.SEEK_END)
        handle.write(bytes([last[0] ^ 0xFF]))
    with pytest.raises(BackupVerificationError):
        load_backup(tampered)
    with pytest.raises(BackupVerificationError):
        restore(tampered, database)

    unlabelled = tmp_path / "unlabelled.sqlite3"
    shutil.copyfile(record.path, unlabelled)
    with pytest.raises(BackupVerificationError):
        restore(unlabelled, database)
    assert inspect(database).status == "at_head"


def test_require_head_refuses_every_state_but_head(tmp_path: Path) -> None:
    with pytest.raises(SchemaBehindHeadError):
        require_head(tmp_path / "missing.sqlite")
    with pytest.raises(SchemaBehindHeadError):
        require_head(_as_built(tmp_path / "baseline.sqlite"))
    with pytest.raises(UnknownSchemaError):
        require_head(":memory:")
    head = tmp_path / "head.sqlite"
    upgrade(head, backup_dir=tmp_path / "backups")
    assert require_head(head).status == "at_head"


# --- speccircuit-db -----------------------------------------------------------------------------


def _cli(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict[str, object]]:
    code = db_main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def test_db_cli_reports_upgrades_verifies_and_restores_without_row_content(
    baseline: BaselineFixture, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    database = _copy(baseline, tmp_path / "baseline.sqlite")
    with closing(sqlite3.connect(database)) as connection:
        canary = connection.execute("SELECT value_json FROM pr_review_feedback").fetchone()[0]
    assert "Fixture feedback." in canary

    code, status = _cli(capsys, "--database", str(database), "status")
    assert code == 0 and status["schema"]["status"] == "unmanaged_baseline"

    code, upgraded = _cli(
        capsys, "--database", str(database), "upgrade", "--backup-dir", str(tmp_path / "b")
    )
    assert code == 0
    assert upgraded["status"] == "upgraded" and upgraded["stamped"] is True
    assert upgraded["fingerprint"] == FROZEN_FINGERPRINTS[HEAD_REVISION]
    backup_path = upgraded["backup"]["path"]

    code, verified = _cli(capsys, "--database", str(database), "verify")
    assert code == 0 and verified["status"] == "verified"

    code, restored = _cli(capsys, "--database", str(database), "restore", backup_path)
    assert code == 0 and restored["revision"] is None

    extra = _as_built(tmp_path / "extra.sqlite")
    with closing(sqlite3.connect(extra)) as connection:
        connection.execute("CREATE TABLE operator_notes (id INTEGER PRIMARY KEY)")
    code, refused = _cli(
        capsys, "--database", str(extra), "upgrade", "--backup-dir", str(tmp_path / "b")
    )
    assert code == 2 and refused["category"] == "unknown_schema"

    printed = json.dumps([status, upgraded, verified, restored, refused])
    assert "Fixture feedback." not in printed
    assert "fixture correction" not in printed.casefold()


def stat_mode(path: Path) -> int:
    return path.stat().st_mode & 0o777
