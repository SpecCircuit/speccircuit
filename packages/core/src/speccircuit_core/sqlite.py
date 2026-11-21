"""Shared SQLite URL parsing and writable connection policy."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from pathlib import Path

SQLITE_TIMEOUT_SECONDS = 30.0
SQLITE_BUSY_TIMEOUT_MS = 30_000


def sqlite_path(url: str) -> str:
    """Translate a SQLAlchemy-style SQLite URL to a sqlite3 path."""

    prefix = "sqlite:///"
    if not url.startswith(prefix):
        raise ValueError("SQLite URL must start with sqlite:///")
    path = url[len(prefix) :]
    if not path:
        raise ValueError("SQLite URL must include a database path")
    if "?" in path or "#" in path:
        raise ValueError("SQLite URL query and fragment syntax is not supported")
    return path


def connect_sqlite(
    database: str | Path,
    *,
    cross_thread: bool = False,
    autocommit: bool = False,
    row_factory: bool = False,
) -> sqlite3.Connection:
    """Open an owned writable connection with the repository-wide local policy."""

    path = str(database)
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(
        path,
        timeout=SQLITE_TIMEOUT_SECONDS,
        isolation_level=None if autocommit else "DEFERRED",
        check_same_thread=not cross_thread,
    )
    try:
        if row_factory:
            connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
        connection.execute("PRAGMA foreign_keys = ON")
        if path != ":memory:":
            journal_mode = str(connection.execute("PRAGMA journal_mode").fetchone()[0])
            if journal_mode.casefold() != "wal":
                connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = NORMAL")
        if int(connection.execute("PRAGMA foreign_keys").fetchone()[0]) != 1:
            raise RuntimeError("SQLite foreign key enforcement could not be enabled")
        return connection
    except Exception:
        connection.close()
        raise


SCHEMA_VERSION_TABLE = "alembic_version"


class SchemaNotInitializedError(RuntimeError):
    """A store was opened over a database that migrations have not created."""


def require_schema(
    connection: sqlite3.Connection,
    tables: Iterable[str],
    *,
    store: str,
) -> None:
    """Fail unless the database is migration-managed and holds every table a store needs.

    Stores never create tables: ``speccircuit-db upgrade`` owns the schema. This check is the
    store-side guard; the composition root additionally requires the exact head revision
    and fingerprint before it opens any store.
    """

    present = {
        str(row[0])
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    if SCHEMA_VERSION_TABLE not in present:
        raise SchemaNotInitializedError(
            f"{store}: database schema is not initialized; run `speccircuit-db upgrade` first"
        )
    missing = sorted(set(tables) - present)
    if missing:
        raise SchemaNotInitializedError(
            f"{store}: database is missing tables {missing}; run `speccircuit-db upgrade`"
        )


__all__ = [
    "SCHEMA_VERSION_TABLE",
    "SQLITE_BUSY_TIMEOUT_MS",
    "SQLITE_TIMEOUT_SECONDS",
    "SchemaNotInitializedError",
    "connect_sqlite",
    "require_schema",
    "sqlite_path",
]
