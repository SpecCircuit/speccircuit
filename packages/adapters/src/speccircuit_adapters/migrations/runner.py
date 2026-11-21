"""Inspect, back up, upgrade, verify, and restore the application SQLite database.

Rules:

* Revisions are hand-written; the as-built schema is revision ``0001``.
* An unmanaged database is stamped ``0001`` only when its schema fingerprint equals the
  frozen ``0001`` fingerprint. Optionally (``adopt_partial_baseline``) a database whose
  every object equals the corresponding ``0001`` object may have the missing ``0001``
  objects created before stamping. Any other shape is refused.
* ``upgrade`` takes a verified online backup first, holds an exclusive lock, runs each
  revision in its own ``BEGIN IMMEDIATE`` transaction (so an interrupted run leaves no
  partial revision and a re-run resumes), then checks the frozen fingerprint, foreign
  keys, preserved pre-existing content, and every registered body digest.
* Rollback is restore-from-verified-backup. Downgrades are not offered.
* Nothing here ever runs implicitly: the API refuses to start below head
  (``require_head``) and the operator upgrades with ``speccircuit-db upgrade``.
"""

from __future__ import annotations

import fcntl
import hashlib
import importlib.util
import json
import os
import sqlite3
import tempfile
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Literal

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, event
from sqlalchemy.engine import URL, Engine
from sqlalchemy.pool import NullPool

from .digests import DigestCheckResult, run_digest_verifiers
from .fingerprint import (
    VERSION_TABLE,
    SchemaObject,
    fingerprint_objects,
    row_counts,
    schema_fingerprint,
    schema_objects,
    table_content_digests,
)

SCRIPT_DIRECTORY = Path(__file__).resolve().parent
BASELINE_REVISION = "0001"
# Ordered revision chain; a test asserts it equals the Alembic script directory.
REVISIONS: tuple[str, ...] = ("0001", "0002")
HEAD_REVISION = REVISIONS[-1]
# Schema fingerprint of a database at each revision. A new revision adds its entry; the
# value is produced by migrating a fresh database and is asserted by tests/test_migrations.
FROZEN_FINGERPRINTS: dict[str, str] = {
    "0001": "415c7d8c71606482db2940b7ef58a865b21a430320210ad4555b7fadca849043",
    "0002": "6aeff1fbbdd570848d957f0de85722c2ebf853497c5a66bf64c72ca31d617bc4",
}
BACKUP_FORMAT = "speccircuit-db-backup-v1"
_Reference = tuple[tuple[SchemaObject, ...], tuple[tuple[str, str, str], ...]]
_PostCheck = tuple[str, dict[str, int], dict[str, str], tuple[DigestCheckResult, ...]]
_VERSION_TABLE_DDL = (
    "CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL, "
    "CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num))"
)

SchemaStatus = Literal[
    "empty",
    "unmanaged_baseline",
    "unmanaged_partial_baseline",
    "unmanaged_unknown",
    "at_revision",
    "at_head",
    "drifted",
    "ahead_unknown",
]


class MigrationError(RuntimeError):
    """Base class; ``code`` is a stable, non-sensitive category for CLI output."""

    code = "migration_failed"


class UnknownSchemaError(MigrationError):
    code = "unknown_schema"


class SchemaBehindHeadError(MigrationError):
    code = "schema_behind_head"


class SchemaAheadError(MigrationError):
    code = "schema_ahead"


class BackupVerificationError(MigrationError):
    code = "backup_verification_failed"


class DigestVerificationError(MigrationError):
    code = "digest_verification_failed"


class MigrationIntegrityError(MigrationError):
    code = "post_migration_integrity_failed"


class MigrationLockedError(MigrationError):
    code = "migration_locked"


@dataclass(frozen=True, slots=True)
class SchemaInspection:
    status: SchemaStatus
    revision: str | None
    fingerprint: str | None
    expected_fingerprint: str | None
    head: str = HEAD_REVISION

    def as_json(self) -> dict[str, object]:
        return {
            "status": self.status,
            "revision": self.revision,
            "head": self.head,
            "fingerprint": self.fingerprint,
            "expected_fingerprint": self.expected_fingerprint,
        }


@dataclass(frozen=True, slots=True)
class BackupRecord:
    path: Path
    sha256: str
    fingerprint: str
    revision: str | None
    created_at: str
    row_counts: dict[str, int]
    table_digests: dict[str, str]

    def as_json(self) -> dict[str, object]:
        return {
            "format": BACKUP_FORMAT,
            "sha256": self.sha256,
            "fingerprint": self.fingerprint,
            "revision": self.revision,
            "created_at": self.created_at,
            "row_counts": self.row_counts,
            "table_digests": self.table_digests,
        }


@dataclass(frozen=True, slots=True)
class UpgradeReport:
    status: Literal["upgraded", "noop"]
    from_status: SchemaStatus
    from_revision: str | None
    to_revision: str
    applied: tuple[str, ...]
    stamped: bool
    adopted_objects: tuple[str, ...]
    backup: BackupRecord | None
    fingerprint: str
    row_counts: dict[str, int]
    digest_checks: tuple[DigestCheckResult, ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class VerificationReport:
    inspection: SchemaInspection
    integrity_ok: bool
    foreign_keys_ok: bool
    row_counts: dict[str, int]
    digest_checks: tuple[DigestCheckResult, ...]

    @property
    def ok(self) -> bool:
        return (
            self.inspection.status == "at_head"
            and self.integrity_ok
            and self.foreign_keys_ok
            and all(check.ok for check in self.digest_checks)
        )


@dataclass(frozen=True, slots=True)
class RestoreReport:
    backup: BackupRecord
    pre_restore_backup: BackupRecord | None
    fingerprint: str
    revision: str | None
    row_counts: dict[str, int]


# --- connections -------------------------------------------------------------------------


def _resolve(path: str | Path) -> Path:
    if str(path) == ":memory:":
        raise UnknownSchemaError("in-memory databases cannot be migrated or verified")
    return Path(path).expanduser().resolve()


def _open_read_only(path: Path, *, immutable: bool = False) -> sqlite3.Connection:
    suffix = "?mode=ro&immutable=1" if immutable else "?mode=ro"
    return sqlite3.connect(f"{path.as_uri()}{suffix}", uri=True)


def _is_empty_file(path: Path) -> bool:
    return not path.exists() or path.stat().st_size == 0


def _version(connection: sqlite3.Connection) -> str | None:
    present = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (VERSION_TABLE,)
    ).fetchone()
    if present is None:
        return None
    rows = connection.execute(f"SELECT version_num FROM {VERSION_TABLE}").fetchall()
    if len(rows) != 1:
        raise UnknownSchemaError("alembic_version must hold exactly one revision")
    return str(rows[0][0])


def _engine(path: Path) -> Engine:
    engine = create_engine(URL.create("sqlite", database=str(path)), poolclass=NullPool)

    @event.listens_for(engine, "connect")
    def _connect(dbapi_connection, _record) -> None:
        # pysqlite's implicit transaction handling never wraps DDL; take control so every
        # revision really is one SQLite transaction.
        dbapi_connection.isolation_level = None
        dbapi_connection.execute("PRAGMA busy_timeout = 30000")
        dbapi_connection.execute("PRAGMA journal_mode = WAL")
        dbapi_connection.execute("PRAGMA foreign_keys = OFF")

    @event.listens_for(engine, "begin")
    def _begin(connection) -> None:
        connection.exec_driver_sql("BEGIN IMMEDIATE")

    return engine


def _alembic_config() -> Config:
    config = Config()
    config.set_main_option("script_location", str(SCRIPT_DIRECTORY))
    return config


def script_revisions() -> tuple[str, ...]:
    """Revision chain as Alembic sees it, base first."""

    script = ScriptDirectory.from_config(_alembic_config())
    return tuple(reversed([item.revision for item in script.walk_revisions()]))


def _run_alembic(
    path: Path,
    target: str,
    *,
    after_revision: Callable[[str], None] | None = None,
) -> None:
    config = _alembic_config()
    engine = _engine(path)
    try:
        with engine.connect() as connection:
            config.attributes["connection"] = connection
            config.attributes["after_revision"] = after_revision
            command.upgrade(config, target)
    finally:
        engine.dispose()


@lru_cache(maxsize=8)
def _reference(revision: str) -> _Reference:
    """Normalized objects and raw DDL (creation order) of a fresh database at ``revision``."""

    with tempfile.TemporaryDirectory(prefix="speccircuit-schema-reference-") as directory:
        path = Path(directory) / "reference.sqlite"
        _run_alembic(path, revision)
        with closing(sqlite3.connect(path)) as connection:
            objects = schema_objects(connection)
            raw = tuple(
                (str(row[0]), str(row[1]), str(row[2]))
                for row in connection.execute(
                    "SELECT type, name, sql FROM sqlite_master"
                    " WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\'"
                    " AND name != ? AND tbl_name != ? ORDER BY rowid",
                    (VERSION_TABLE, VERSION_TABLE),
                )
            )
    return objects, raw


def reference_fingerprint(revision: str = HEAD_REVISION) -> str:
    """Fingerprint of a database freshly migrated to ``revision`` (used by tests)."""

    return fingerprint_objects(_reference(revision)[0])


def _baseline_seeds() -> tuple[str, ...]:
    candidates = sorted((SCRIPT_DIRECTORY / "versions").glob(f"{BASELINE_REVISION}_*.py"))
    if len(candidates) != 1:
        raise MigrationError("baseline revision file not found")
    spec = importlib.util.spec_from_file_location("_speccircuit_baseline_revision", candidates[0])
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return tuple(module.SEEDS)


def _adoptable_missing(objects: tuple[SchemaObject, ...]) -> tuple[str, ...] | None:
    """Names of baseline objects to create, or None when the shape is not a strict subset."""

    if not objects:
        return None
    reference = {(item.type, item.name): item for item in _reference(BASELINE_REVISION)[0]}
    for item in objects:
        if reference.get((item.type, item.name)) != item:
            return None
    present = {(item.type, item.name) for item in objects}
    return tuple(
        name for (kind, name) in sorted(reference) if (kind, name) not in present
    )


# --- inspection --------------------------------------------------------------------------


def current_revision(path: str | Path) -> str | None:
    resolved = _resolve(path)
    if _is_empty_file(resolved):
        return None
    with closing(_open_read_only(resolved)) as connection:
        return _version(connection)


def inspect(path: str | Path) -> SchemaInspection:
    """Classify a database without writing to it."""

    resolved = _resolve(path)
    if _is_empty_file(resolved):
        return SchemaInspection("empty", None, None, None)
    with closing(_open_read_only(resolved)) as connection:
        objects = schema_objects(connection)
        revision = _version(connection)
    fingerprint = fingerprint_objects(objects)
    if revision is None:
        if not objects:
            return SchemaInspection("empty", None, fingerprint, None)
        expected = FROZEN_FINGERPRINTS[BASELINE_REVISION]
        if fingerprint == expected:
            return SchemaInspection("unmanaged_baseline", None, fingerprint, expected)
        if _adoptable_missing(objects) is not None:
            return SchemaInspection("unmanaged_partial_baseline", None, fingerprint, expected)
        return SchemaInspection("unmanaged_unknown", None, fingerprint, expected)
    if revision not in REVISIONS:
        return SchemaInspection("ahead_unknown", revision, fingerprint, None)
    expected = FROZEN_FINGERPRINTS[revision]
    if fingerprint != expected:
        return SchemaInspection("drifted", revision, fingerprint, expected)
    status: SchemaStatus = "at_head" if revision == HEAD_REVISION else "at_revision"
    return SchemaInspection(status, revision, fingerprint, expected)


def require_head(path: str | Path) -> SchemaInspection:
    """Raise unless the database is exactly at head with the frozen head fingerprint."""

    inspection = inspect(path)
    if inspection.status == "at_head":
        return inspection
    if inspection.status in {
        "empty",
        "at_revision",
        "unmanaged_baseline",
        "unmanaged_partial_baseline",
    }:
        raise SchemaBehindHeadError(
            f"database schema is {inspection.status} (revision {inspection.revision},"
            f" head {HEAD_REVISION}); stop the service and run `speccircuit-db upgrade`"
        )
    if inspection.status == "ahead_unknown":
        raise SchemaAheadError(
            f"database revision {inspection.revision} is unknown to this release"
            f" (head {HEAD_REVISION}); install the release that created it"
        )
    raise UnknownSchemaError(
        f"database schema is {inspection.status}; refusing to open it."
        " See docs/migration-runbook.md"
    )


# --- locking -----------------------------------------------------------------------------


@contextmanager
def _exclusive_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f"{path.name}.migrate-lock")
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise MigrationLockedError(
                "another speccircuit-db operation holds the migration lock"
            ) from None
        try:
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


# --- backup and restore ------------------------------------------------------------------


def _file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _sidecar(path: Path) -> Path:
    return path.with_name(f"{path.name}.json")


def _snapshot(connection: sqlite3.Connection) -> tuple[str, dict[str, int], dict[str, str]]:
    return schema_fingerprint(connection), row_counts(connection), table_content_digests(
        connection
    )


def _backup_unlocked(path: Path, destination: Path) -> BackupRecord:
    if _is_empty_file(path):
        raise BackupVerificationError("there is no database to back up")
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    created = datetime.now(UTC)
    with closing(sqlite3.connect(path)) as source:
        revision = _version(source)
        stamp = created.strftime("%Y%m%dT%H%M%S%fZ")
        final = destination / f"{path.stem}-{revision or 'unmanaged'}-{stamp}.sqlite3"
        partial = destination / f".{final.name}.partial"
        partial.unlink(missing_ok=True)
        with closing(sqlite3.connect(partial)) as target:
            source.backup(target)
            target.execute("PRAGMA journal_mode = DELETE")
        source_fingerprint = schema_fingerprint(source)
    os.chmod(partial, 0o600)
    os.replace(partial, final)
    digest = _file_sha256(final)
    with closing(_open_read_only(final, immutable=True)) as copy:
        if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise BackupVerificationError("backup failed SQLite integrity check")
        fingerprint, counts, digests = _snapshot(copy)
    if fingerprint != source_fingerprint:
        raise BackupVerificationError("backup schema does not match the source")
    record = BackupRecord(
        path=final,
        sha256=digest,
        fingerprint=fingerprint,
        revision=revision,
        created_at=created.isoformat(),
        row_counts=counts,
        table_digests=digests,
    )
    sidecar = _sidecar(final)
    temporary = sidecar.with_name(f".{sidecar.name}.partial")
    temporary.write_text(
        json.dumps(record.as_json(), sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    os.chmod(temporary, 0o600)
    os.replace(temporary, sidecar)
    return record


def backup(path: str | Path, destination: str | Path) -> BackupRecord:
    """Online backup (SQLite backup API) plus a SHA-256 sidecar, verified after writing."""

    resolved = _resolve(path)
    with _exclusive_lock(resolved):
        return _backup_unlocked(resolved, Path(destination).expanduser().resolve())


def load_backup(path: str | Path) -> BackupRecord:
    """Read and fully verify a backup against its sidecar (digest, schema, content)."""

    resolved = Path(path).expanduser().resolve()
    try:
        meta = json.loads(_sidecar(resolved).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise BackupVerificationError("backup sidecar is missing or unreadable") from None
    if not isinstance(meta, dict) or meta.get("format") != BACKUP_FORMAT:
        raise BackupVerificationError("backup sidecar has an unknown format")
    if not resolved.is_file() or _file_sha256(resolved) != meta.get("sha256"):
        raise BackupVerificationError("backup file digest does not match its sidecar")
    with closing(_open_read_only(resolved, immutable=True)) as copy:
        if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise BackupVerificationError("backup failed SQLite integrity check")
        fingerprint, counts, digests = _snapshot(copy)
        revision = _version(copy)
    if (
        fingerprint != meta.get("fingerprint")
        or counts != meta.get("row_counts")
        or digests != meta.get("table_digests")
        or revision != meta.get("revision")
    ):
        raise BackupVerificationError("backup content does not match its sidecar")
    return BackupRecord(
        path=resolved,
        sha256=str(meta["sha256"]),
        fingerprint=fingerprint,
        revision=revision,
        created_at=str(meta.get("created_at", "")),
        row_counts=counts,
        table_digests=digests,
    )


def restore(
    backup_path: str | Path,
    database: str | Path,
    *,
    pre_restore_backup_dir: str | Path | None = None,
) -> RestoreReport:
    """Replace ``database`` with a verified backup; the only supported rollback."""

    record = load_backup(backup_path)
    target = _resolve(database)
    with _exclusive_lock(target):
        pre = None
        if pre_restore_backup_dir is not None and not _is_empty_file(target):
            pre = _backup_unlocked(target, Path(pre_restore_backup_dir).expanduser().resolve())
        with (
            closing(_open_read_only(record.path, immutable=True)) as source,
            closing(sqlite3.connect(target)) as destination,
        ):
            source.backup(destination)
        with closing(sqlite3.connect(target)) as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            fingerprint, counts, digests = _snapshot(connection)
            revision = _version(connection)
    if (
        fingerprint != record.fingerprint
        or counts != record.row_counts
        or digests != record.table_digests
    ):
        raise BackupVerificationError("restored database does not match the backup")
    return RestoreReport(
        backup=record,
        pre_restore_backup=pre,
        fingerprint=fingerprint,
        revision=revision,
        row_counts=counts,
    )


# --- upgrade -----------------------------------------------------------------------------


def _stamp_baseline(path: Path, *, adopt: bool) -> tuple[str, ...]:
    """Stamp ``0001`` (creating missing baseline objects when adopting) in one transaction."""

    created: list[str] = []
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute("BEGIN IMMEDIATE")
        try:
            if _version(connection) is not None:
                raise UnknownSchemaError("database became managed during stamping")
            objects = schema_objects(connection)
            if adopt:
                missing = _adoptable_missing(objects)
                if missing is None:
                    raise UnknownSchemaError("database is not a strict subset of the baseline")
                wanted = set(missing)
                for _kind, name, sql in _reference(BASELINE_REVISION)[1]:
                    if name in wanted:
                        connection.execute(sql)
                        created.append(name)
                for seed in _baseline_seeds():
                    connection.execute(seed)
            if schema_fingerprint(connection) != FROZEN_FINGERPRINTS[BASELINE_REVISION]:
                raise UnknownSchemaError("database does not match the frozen baseline schema")
            connection.execute(_VERSION_TABLE_DDL)
            connection.execute(
                f"INSERT INTO {VERSION_TABLE}(version_num) VALUES (?)", (BASELINE_REVISION,)
            )
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
    return tuple(created)


def _post_checks(path: Path) -> _PostCheck:
    with closing(sqlite3.connect(path)) as connection:
        fingerprint, counts, digests = _snapshot(connection)
        if fingerprint != FROZEN_FINGERPRINTS[HEAD_REVISION]:
            raise MigrationIntegrityError(
                "post-upgrade schema does not match the frozen head fingerprint;"
                " restore the pre-upgrade backup"
            )
        if _version(connection) != HEAD_REVISION:
            raise MigrationIntegrityError("post-upgrade revision is not head")
        if connection.execute("PRAGMA foreign_key_check").fetchall():
            raise MigrationIntegrityError("post-upgrade foreign key check failed")
        checks = run_digest_verifiers(connection)
    if not all(check.ok for check in checks):
        raise MigrationIntegrityError("post-upgrade body digest verification failed")
    return fingerprint, counts, digests, checks


def upgrade(
    path: str | Path,
    *,
    backup_dir: str | Path,
    adopt_partial_baseline: bool = False,
    after_revision: Callable[[str], None] | None = None,
) -> UpgradeReport:
    """Back up, then bring the database to head; idempotent and resumable.

    ``after_revision`` is a test hook called inside each revision's transaction after its
    DDL ran and before it commits; raising (or killing the process) there proves that an
    interrupted revision leaves nothing behind.
    """

    resolved = _resolve(path)
    with _exclusive_lock(resolved):
        before = inspect(resolved)
        if before.status == "ahead_unknown":
            raise SchemaAheadError(
                f"database revision {before.revision} is unknown to this release"
            )
        if before.status in {"unmanaged_unknown", "drifted"}:
            raise UnknownSchemaError(
                f"refusing to upgrade a database whose schema is {before.status}"
            )
        if before.status == "unmanaged_partial_baseline" and not adopt_partial_baseline:
            raise UnknownSchemaError(
                "database holds only part of the baseline schema; re-run with"
                " --adopt-partial-baseline after reading the migration runbook"
            )
        if before.status == "at_head":
            fingerprint, counts, _digests, checks = _post_checks(resolved)
            return UpgradeReport(
                status="noop",
                from_status=before.status,
                from_revision=before.revision,
                to_revision=HEAD_REVISION,
                applied=(),
                stamped=False,
                adopted_objects=(),
                backup=None,
                fingerprint=fingerprint,
                row_counts=counts,
                digest_checks=checks,
            )

        record: BackupRecord | None = None
        if before.status != "empty":
            with closing(sqlite3.connect(resolved)) as connection:
                pre_checks = run_digest_verifiers(connection)
            if not all(check.ok for check in pre_checks):
                raise DigestVerificationError(
                    "stored bodies fail digest verification; refusing to migrate"
                )
            record = _backup_unlocked(resolved, Path(backup_dir).expanduser().resolve())

        stamped = False
        adopted: tuple[str, ...] = ()
        if before.status == "unmanaged_baseline":
            _stamp_baseline(resolved, adopt=False)
            stamped = True
        elif before.status == "unmanaged_partial_baseline":
            adopted = _stamp_baseline(resolved, adopt=True)
            stamped = True

        applied: list[str] = []

        def _after(revision: str) -> None:
            applied.append(revision)
            if after_revision is not None:
                after_revision(revision)

        _run_alembic(resolved, "head", after_revision=_after)
        fingerprint, counts, digests, checks = _post_checks(resolved)
        if record is not None:
            for table, digest in record.table_digests.items():
                if digests.get(table) != digest or counts.get(table) != record.row_counts[table]:
                    raise MigrationIntegrityError(
                        f"pre-existing table {table} changed during upgrade;"
                        " restore the pre-upgrade backup"
                    )
        return UpgradeReport(
            status="upgraded",
            from_status=before.status,
            from_revision=before.revision,
            to_revision=HEAD_REVISION,
            applied=tuple(applied),
            stamped=stamped,
            adopted_objects=adopted,
            backup=record,
            fingerprint=fingerprint,
            row_counts=counts,
            digest_checks=checks,
        )


def verify(path: str | Path) -> VerificationReport:
    """Read-only full verification: schema at head, integrity, foreign keys, digests."""

    inspection = inspect(path)
    resolved = _resolve(path)
    if _is_empty_file(resolved):
        return VerificationReport(inspection, False, False, {}, ())
    with closing(_open_read_only(resolved)) as connection:
        integrity_ok = connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        foreign_keys_ok = not connection.execute("PRAGMA foreign_key_check").fetchall()
        counts = row_counts(connection)
        checks = run_digest_verifiers(connection)
    return VerificationReport(inspection, integrity_ok, foreign_keys_ok, counts, checks)
