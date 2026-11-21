"""Coordinated whole-run hard deletion for trusted maintenance operators."""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import os
import sqlite3
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from speccircuit_adapters.migrations import MigrationError, require_head
from speccircuit_adapters.program import withdraw_run
from speccircuit_core.sqlite import connect_sqlite, sqlite_path

from .about import add_version_argument
from .config import Settings

_HEADER_PREFIX = "<!-- speccircuit-knowledge: "
_HEADER_SUFFIX = " -->"
_RUN_TABLES = (
    "events",
    "projection_runs",
    "projection_steps",
    "projection_findings",
    "projection_attention_queue",
    "projection_cost_rollup",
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
    "prompt_bodies",
    "verification_requests",
    "verification_attempts",
    "verification_evidence",
    "verification_claim_assessments",
    "verification_gate_decisions",
    "verification_gate_selection",
    "verification_change_provenance",
)
# The global ``verification_policy_versions`` audit is deliberately absent: it is not
# attributable to one run and must survive whole-run deletion.
_DELETE_ORDER = (
    "verification_gate_selection",
    "verification_gate_decisions",
    "verification_claim_assessments",
    "verification_evidence",
    "verification_attempts",
    "verification_change_provenance",
    "verification_requests",
    "pr_review_feedback",
    "pr_review_behavior_comparisons",
    "pr_review_revision_sources",
    "pr_review_blast_seeds",
    "pr_review_conventions",
    "pr_review_sources",
    "pr_review_diffs",
    "pr_review_metadata",
    "source_snapshots",
    "graph_snapshots",
    "prompt_bodies",
    "projection_attention_queue",
    "projection_cost_rollup",
    "projection_findings",
    "projection_steps",
    "projection_runs",
)


class RunNotFoundError(LookupError):
    """Raised when no SQLite row can establish that a run exists."""


@dataclass(frozen=True)
class RunDeletionResult:
    """Non-sensitive counts from one completed deletion."""

    run_id: str
    deleted_rows: dict[str, int]
    deleted_knowledge_notes: int
    expired_cache_rows: int
    deleted_artifact_files: int = 0
    # Evidence pinned by promotions survives as ``withdrawn`` tombstones (ID, digest,
    # status); promoted revisions themselves are never touched by run deletion.
    withdrawn_evidence_pins: int = 0

    @property
    def total_deleted_rows(self) -> int:
        return sum(self.deleted_rows.values())


@dataclass(frozen=True)
class _NoteBackup:
    path: Path
    content: bytes
    mode: int


class RunDeletionService:
    """Delete one entire run while preserving shared/global state.

    SQLite deletion is one immediate transaction. Matching Markdown notes and the run's
    verification artifact directory are removed immediately before commit and restored
    atomically if any in-process failure rolls the transaction back.
    """

    def __init__(
        self,
        database: str | Path | sqlite3.Connection,
        knowledge_vault_path: str | Path,
        *,
        artifact_root: str | Path | None = None,
        clock: Callable[[], float] = time.time,
        failure_injector: Callable[[], None] | None = None,
    ) -> None:
        self._owns_connection = not isinstance(database, sqlite3.Connection)
        self._connection = (
            database
            if isinstance(database, sqlite3.Connection)
            else connect_sqlite(database)
        )
        self._vault = Path(knowledge_vault_path).expanduser()
        self._artifact_root = None if artifact_root is None else Path(artifact_root)
        self._clock = clock
        self._failure_injector = failure_injector

    def delete_run(self, run_id: str) -> RunDeletionResult:
        """Irreversibly delete exactly one whole run, or raise if it is unknown."""

        if not isinstance(run_id, str) or not run_id.strip():
            if self._owns_connection:
                self._connection.close()
            raise ValueError("run_id must not be empty")
        if self._connection.in_transaction:
            if self._owns_connection:
                self._connection.close()
            raise RuntimeError("whole-run deletion requires an idle SQLite connection")

        deleted_notes: list[_NoteBackup] = []
        deleted_artifacts: list[_NoteBackup] = []
        artifact_directories: list[Path] = []
        try:
            self._connection.execute("BEGIN IMMEDIATE")
            tables = self._existing_tables()
            if not self._run_exists(run_id, tables):
                self._connection.execute("ROLLBACK")
                raise RunNotFoundError(f"run does not exist: {run_id}")

            # The idempotency ledger has no run_id. Capture IDs before events go away.
            event_ids = self._event_ids(run_id, tables)
            note_backups = self._matching_note_backups(run_id)
            artifact_backups, artifact_directories = self._artifact_backups(run_id)
            counts: dict[str, int] = {}

            if "projection_applied_events" in tables and event_ids:
                counts["projection_applied_events"] = self._delete_applied_events(event_ids)

            for table in _DELETE_ORDER:
                if table in tables:
                    counts[table] = self._delete_by_run_id(table, run_id)

            if "events" in tables:
                counts["events"] = self._delete_by_run_id("events", run_id)

            # Persistent program references: promotions and reconciliations keep their
            # bodies but lose the run ID, pins turn withdrawn, run coverage is deleted.
            withdrawn_pins = withdraw_run(self._connection, run_id)

            expired_cache_rows = 0
            if "runtime_cache" in tables:
                cursor = self._connection.execute(
                    "DELETE FROM runtime_cache WHERE expires_at <= ?", (self._clock(),)
                )
                expired_cache_rows = int(cursor.rowcount or 0)

            for backup in note_backups:
                backup.path.unlink()
                deleted_notes.append(backup)
            for backup in artifact_backups:
                backup.path.unlink()
                deleted_artifacts.append(backup)

            if self._failure_injector is not None:
                self._failure_injector()
            self._connection.execute("COMMIT")
        except Exception:
            if self._connection.in_transaction:
                self._connection.execute("ROLLBACK")
            self._restore_notes(deleted_notes)
            self._restore_notes(deleted_artifacts)
            raise
        finally:
            if self._owns_connection:
                self._connection.close()

        # Empty directories carry no data; remove them only after the commit succeeded.
        for directory in artifact_directories:
            with contextlib.suppress(OSError):
                directory.rmdir()

        return RunDeletionResult(
            run_id=run_id,
            deleted_rows=counts,
            deleted_knowledge_notes=len(deleted_notes),
            expired_cache_rows=expired_cache_rows,
            deleted_artifact_files=len(deleted_artifacts),
            withdrawn_evidence_pins=withdrawn_pins,
        )

    def _existing_tables(self) -> set[str]:
        rows = self._connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
        return {str(row[0]) for row in rows}

    def _run_exists(self, run_id: str, tables: set[str]) -> bool:
        for table in _RUN_TABLES:
            if table not in tables:
                continue
            row = self._connection.execute(
                f"SELECT 1 FROM {table} WHERE run_id = ? LIMIT 1", (run_id,)
            ).fetchone()
            if row is not None:
                return True
        return False

    def _event_ids(self, run_id: str, tables: set[str]) -> tuple[int, ...]:
        if "events" not in tables:
            return ()
        rows = self._connection.execute(
            "SELECT id FROM events WHERE run_id = ? ORDER BY id", (run_id,)
        ).fetchall()
        return tuple(int(row[0]) for row in rows)

    def _delete_applied_events(self, event_ids: tuple[int, ...]) -> int:
        deleted = 0
        for start in range(0, len(event_ids), 500):
            batch = event_ids[start : start + 500]
            placeholders = ",".join("?" for _ in batch)
            cursor = self._connection.execute(
                f"DELETE FROM projection_applied_events WHERE event_id IN ({placeholders})",
                batch,
            )
            deleted += int(cursor.rowcount or 0)
        return deleted

    def _delete_by_run_id(self, table: str, run_id: str) -> int:
        cursor = self._connection.execute(
            f"DELETE FROM {table} WHERE run_id = ?", (run_id,)
        )
        return int(cursor.rowcount or 0)

    def _matching_note_backups(self, run_id: str) -> list[_NoteBackup]:
        if not self._vault.exists():
            return []
        root = self._vault.resolve(strict=True)
        if not root.is_dir():
            raise ValueError("knowledge vault path must be a directory")
        backups: list[_NoteBackup] = []
        for directory, directories, files in os.walk(root, followlinks=False):
            base = Path(directory)
            directories[:] = [
                name for name in directories if not (base / name).is_symlink()
            ]
            for name in files:
                path = base / name
                if not name.endswith(".md") or path.is_symlink():
                    continue
                if not path.resolve(strict=True).is_relative_to(root):
                    continue
                content = path.read_bytes()
                if self._note_run_id(content) == run_id:
                    backups.append(
                        _NoteBackup(
                            path=path,
                            content=content,
                            mode=path.stat().st_mode,
                        )
                    )
        return sorted(backups, key=lambda item: item.path.as_posix())

    def _artifact_backups(self, run_id: str) -> tuple[list[_NoteBackup], list[Path]]:
        """Back up every regular file under ``<artifact_root>/<run_id>``.

        The run directory must be a real directory directly under a real root. Any
        symlink on the way or inside it aborts deletion rather than following it.
        Returns the file backups and the directories (deepest first) to remove.
        """

        if self._artifact_root is None:
            return [], []
        root = self._artifact_root
        if not root.is_absolute():
            raise ValueError("verification artifact root must be absolute")
        if root.is_symlink() or not root.is_dir():
            return [], []
        directory = root / run_id
        if directory.is_symlink():
            raise ValueError("run artifact directory must not be a symlink")
        if not directory.is_dir():
            return [], []
        resolved_root = root.resolve(strict=True)
        if not directory.resolve(strict=True).is_relative_to(resolved_root):
            raise ValueError("run artifact directory escapes the artifact root")
        backups: list[_NoteBackup] = []
        directories: list[Path] = []
        for current, names, files in os.walk(directory, topdown=False, followlinks=False):
            base = Path(current)
            for name in names:
                if (base / name).is_symlink():
                    raise ValueError("run artifact directory contains a symlink")
            for name in files:
                path = base / name
                if path.is_symlink() or not path.is_file():
                    raise ValueError("run artifact directory contains a non-regular file")
                backups.append(
                    _NoteBackup(path=path, content=path.read_bytes(), mode=path.stat().st_mode)
                )
            directories.append(base)
        return sorted(backups, key=lambda item: item.path.as_posix()), directories

    @staticmethod
    def _note_run_id(content: bytes) -> str | None:
        try:
            first = content.decode("utf-8").partition("\n")[0]
            if not (first.startswith(_HEADER_PREFIX) and first.endswith(_HEADER_SUFFIX)):
                return None
            encoded = first[len(_HEADER_PREFIX) : -len(_HEADER_SUFFIX)]
            header = json.loads(base64.urlsafe_b64decode(encoded.encode("ascii")))
        except (UnicodeError, ValueError):
            return None
        if not isinstance(header, dict) or not isinstance(header.get("metadata"), dict):
            return None
        value = header["metadata"].get("run_id")
        return value if isinstance(value, str) else None

    @staticmethod
    def _restore_notes(backups: list[_NoteBackup]) -> None:
        for backup in backups:
            backup.path.parent.mkdir(parents=True, exist_ok=True)
            temporary: str | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=backup.path.parent,
                    prefix=f".{backup.path.name}.",
                    suffix=".tmp",
                    delete=False,
                ) as handle:
                    temporary = handle.name
                    handle.write(backup.content)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.chmod(temporary, backup.mode)
                os.replace(temporary, backup.path)
                temporary = None
            finally:
                if temporary is not None:
                    Path(temporary).unlink(missing_ok=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="speccircuit-delete-run",
        description="Irreversibly delete one complete run and its attributable local data.",
    )
    add_version_argument(parser)
    parser.add_argument("run_id", help="Exact run ID; partial deletion is not supported")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    settings_factory: Callable[[], Settings] = Settings,
) -> int:
    """Maintenance CLI with fixed-schema, non-sensitive JSON output."""

    args = _parser().parse_args(argv)
    try:
        settings = settings_factory()
        artifact_root = getattr(settings, "verification_artifact_root", None)
        database = sqlite_path(settings.database_url)
        # Deletion's table inventory is written against the head schema.
        require_head(database)
        result = RunDeletionService(
            database,
            settings.knowledge_vault_path,
            artifact_root=artifact_root,
        ).delete_run(args.run_id)
    except RunNotFoundError:
        print(json.dumps({"status": "not_found", "run_id": args.run_id}, sort_keys=True))
        return 3
    except MigrationError as error:
        print(json.dumps({"status": "failed", "category": error.code}, sort_keys=True))
        return 4
    except ValueError:
        print(json.dumps({"status": "failed", "category": "invalid_request"}, sort_keys=True))
        return 2
    except Exception:
        print(json.dumps({"status": "failed", "category": "deletion_failed"}, sort_keys=True))
        return 1
    print(
        json.dumps(
            {
                "status": "deleted",
                "run_id": result.run_id,
                "deleted_rows": result.total_deleted_rows,
                "deleted_knowledge_notes": result.deleted_knowledge_notes,
                "deleted_artifact_files": result.deleted_artifact_files,
                "expired_cache_rows": result.expired_cache_rows,
                "withdrawn_evidence_pins": result.withdrawn_evidence_pins,
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
