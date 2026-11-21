"""Deterministic SQLite schema fingerprints and content inventories.

A fingerprint covers every application object in ``sqlite_master`` (tables, indexes,
triggers, views) by type, name, owning table, and DDL with whitespace normalized. SQLite's
own objects (``sqlite_*``) and Alembic's ``alembic_version`` bookkeeping are excluded, so a
database built by the pre-migration stores and one built by revision ``0001`` compare equal.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from typing import Any

VERSION_TABLE = "alembic_version"
_PUNCTUATION_SPACE = re.compile(r"\s*([(),])\s*")


def normalize_sql(sql: str) -> str:
    """Collapse whitespace so indentation in a migration never changes a fingerprint."""

    collapsed = " ".join(sql.split())
    return _PUNCTUATION_SPACE.sub(r"\1", collapsed)


@dataclass(frozen=True, slots=True)
class SchemaObject:
    type: str
    name: str
    table: str
    sql: str

    def as_json(self) -> dict[str, str]:
        return {"type": self.type, "name": self.name, "table": self.table, "sql": self.sql}


def schema_objects(connection: sqlite3.Connection) -> tuple[SchemaObject, ...]:
    """Return normalized application objects, sorted by type and name."""

    rows = connection.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master"
        " WHERE name NOT LIKE 'sqlite\\_%' ESCAPE '\\'"
        " AND name != ? AND tbl_name != ?"
        " ORDER BY type, name",
        (VERSION_TABLE, VERSION_TABLE),
    ).fetchall()
    return tuple(
        SchemaObject(
            type=str(row[0]),
            name=str(row[1]),
            table=str(row[2]),
            sql="" if row[3] is None else normalize_sql(str(row[3])),
        )
        for row in rows
    )


def fingerprint_objects(objects: tuple[SchemaObject, ...]) -> str:
    payload = json.dumps(
        [item.as_json() for item in objects],
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def schema_fingerprint(connection: sqlite3.Connection) -> str:
    """Return the SHA-256 fingerprint of the normalized application schema."""

    return fingerprint_objects(schema_objects(connection))


def application_tables(connection: sqlite3.Connection) -> tuple[str, ...]:
    return tuple(item.name for item in schema_objects(connection) if item.type == "table")


def row_counts(connection: sqlite3.Connection) -> dict[str, int]:
    """Row count per application table (Alembic bookkeeping excluded)."""

    return {
        table: int(connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
        for table in application_tables(connection)
    }


def _encode(value: Any) -> Any:
    if isinstance(value, bytes):
        return {"$bytes": value.hex()}
    return value


def table_content_digests(connection: sqlite3.Connection) -> dict[str, str]:
    """over every row of every application table, in rowid order.

    Used to prove a migration leaves pre-existing content byte-identical. Only digests
    leave this function; row content never does.
    """

    digests: dict[str, str] = {}
    for table in application_tables(connection):
        hasher = hashlib.sha256()
        cursor = connection.execute(f'SELECT * FROM "{table}" ORDER BY rowid')
        for row in cursor:
            hasher.update(
                json.dumps(
                    [_encode(value) for value in row],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            )
            hasher.update(b"\n")
        digests[table] = hasher.hexdigest()
    return digests


__all__ = [
    "VERSION_TABLE",
    "SchemaObject",
    "application_tables",
    "fingerprint_objects",
    "normalize_sql",
    "row_counts",
    "schema_fingerprint",
    "schema_objects",
    "table_content_digests",
]
