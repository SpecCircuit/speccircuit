"""Offline whole-project deletion for trusted maintenance operators.

Removes every project-attributable row: the project, its attachments, behaviors,
revisions, pointers and pointer history, transactions, promotions and evidence pins,
reconciliations and resolutions, comparisons, publication targets/records/attempts, and
the project event stream. Provider-side objects (PR comments, check runs, Code Insights
reports) are *not* touched; they are listed in the result for manual cleanup. A minimal,
non-sensitive lineage row (project ID, time, operator ID, final event hash and count,
deleted row count) is kept in the global ``program_deletion_audit`` table. Runs and other
projects are never touched; run-scoped snapshot coverage stays with its run.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from speccircuit_adapters.migrations import MigrationError, require_head
from speccircuit_adapters.program import PROJECT_DELETE_ORDER
from speccircuit_core.program import PublicationRecord
from speccircuit_core.sqlite import connect_sqlite, sqlite_path

from .about import add_version_argument
from .config import Settings

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


class ProjectNotFoundError(LookupError):
    """No project row exists under the requested ID."""


@dataclass(frozen=True)
class ProviderObject:
    """A provider-side object this project published; deletion never removes it."""

    provider_kind: str
    host: str
    repository_key: str
    pull_request: int
    kind: str
    object_id: str
    state: str

    def as_dict(self) -> dict[str, object]:
        return {
            "provider_kind": self.provider_kind,
            "host": self.host,
            "repository_key": self.repository_key,
            "pull_request": self.pull_request,
            "kind": self.kind,
            "object_id": self.object_id,
            "state": self.state,
        }


@dataclass(frozen=True)
class ProjectDeletionResult:
    project_id: str
    deleted_rows: dict[str, int]
    event_count: int
    final_event_hash: str
    provider_objects: tuple[ProviderObject, ...] = field(default_factory=tuple)

    @property
    def total_deleted_rows(self) -> int:
        return sum(self.deleted_rows.values())


class ProjectDeletionService:
    def __init__(
        self,
        database: str | Path | sqlite3.Connection,
        *,
        clock: Callable[[], str] = lambda: datetime.now(UTC).isoformat(),
        failure_injector: Callable[[], None] | None = None,
    ) -> None:
        self._owns_connection = not isinstance(database, sqlite3.Connection)
        self._connection = (
            database if isinstance(database, sqlite3.Connection) else connect_sqlite(database)
        )
        self._clock = clock
        self._failure_injector = failure_injector

    def delete_project(self, project_id: str, *, operator_id: str) -> ProjectDeletionResult:
        try:
            if not _ID.fullmatch(project_id or ""):
                raise ValueError("project_id must be an identifier")
            if not _ID.fullmatch(operator_id or ""):
                raise ValueError("operator_id must be an identifier")
            if self._connection.in_transaction:
                raise RuntimeError("project deletion requires an idle SQLite connection")
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                result = self._delete(project_id, operator_id)
                if self._failure_injector is not None:
                    self._failure_injector()
                self._connection.execute("COMMIT")
            except BaseException:
                if self._connection.in_transaction:
                    self._connection.execute("ROLLBACK")
                raise
            return result
        finally:
            if self._owns_connection:
                self._connection.close()

    def _delete(self, project_id: str, operator_id: str) -> ProjectDeletionResult:
        exists = self._connection.execute(
            "SELECT 1 FROM program_projects WHERE project_id = ?", (project_id,)
        ).fetchone()
        if exists is None:
            raise ProjectNotFoundError(project_id)
        provider_objects = self._provider_objects(project_id)
        last = self._connection.execute(
            "SELECT sequence, event_hash FROM project_events WHERE project_id = ?"
            " ORDER BY sequence DESC LIMIT 1",
            (project_id,),
        ).fetchone()
        event_count = 0 if last is None else int(last[0])
        final_hash = "0" * 64 if last is None else str(last[1])
        counts: dict[str, int] = {}
        for table in PROJECT_DELETE_ORDER:
            cursor = self._connection.execute(
                f"DELETE FROM {table} WHERE project_id = ?", (project_id,)
            )
            counts[table] = int(cursor.rowcount or 0)
        self._connection.execute(
            "INSERT OR REPLACE INTO program_deletion_audit(project_id, deleted_at, operator_id,"
            " final_event_hash, event_count, deleted_rows) VALUES (?, ?, ?, ?, ?, ?)",
            (project_id, self._clock(), operator_id, final_hash, event_count, sum(counts.values())),
        )
        return ProjectDeletionResult(
            project_id=project_id,
            deleted_rows=counts,
            event_count=event_count,
            final_event_hash=final_hash,
            provider_objects=provider_objects,
        )

    def _provider_objects(self, project_id: str) -> tuple[ProviderObject, ...]:
        objects: list[ProviderObject] = []
        rows = self._connection.execute(
            "SELECT body_json FROM program_publication_records WHERE project_id = ?"
            " ORDER BY recorded_at, rowid",
            (project_id,),
        ).fetchall()
        for (body_json,) in rows:
            record = PublicationRecord.model_validate_json(body_json)
            if record.provider_object is None:
                continue
            repository = record.target.repository
            objects.append(
                ProviderObject(
                    provider_kind=repository.provider_kind,
                    host=repository.host,
                    repository_key=repository.repository_key,
                    pull_request=record.target.pull_request,
                    kind=record.provider_object.kind,
                    object_id=record.provider_object.object_id,
                    state=record.state,
                )
            )
        unique = {(o.kind, o.object_id, o.host, o.repository_key): o for o in objects}
        return tuple(unique[key] for key in sorted(unique))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="speccircuit-delete-project",
        description=(
            "Irreversibly delete one project and its persistent behavior history. "
            "Provider-side comments and checks are listed for manual cleanup, never deleted."
        ),
    )
    add_version_argument(parser)
    parser.add_argument("project_id", help="Exact project ID")
    parser.add_argument(
        "--operator",
        help="Operator principal recorded in the deletion audit (default SPECCIRCUIT_OPERATOR_ID)",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    settings_factory: Callable[[], Settings] = Settings,
) -> int:
    args = _parser().parse_args(argv)
    try:
        settings = settings_factory()
        operator_id = args.operator or settings.operator_id
        if not operator_id:
            print(json.dumps({"status": "failed", "category": "operator_required"}))
            return 2
        database = sqlite_path(settings.database_url)
        require_head(database)
        result = ProjectDeletionService(database).delete_project(
            args.project_id, operator_id=operator_id
        )
    except MigrationError as error:
        print(json.dumps({"status": "failed", "category": error.code}, sort_keys=True))
        return 4
    except ProjectNotFoundError:
        print(json.dumps({"status": "not_found", "project_id": args.project_id}, sort_keys=True))
        return 3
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
                "project_id": result.project_id,
                "deleted_rows": result.total_deleted_rows,
                "event_count": result.event_count,
                "final_event_hash": result.final_event_hash,
                "provider_objects_for_manual_cleanup": [
                    item.as_dict() for item in result.provider_objects
                ],
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
