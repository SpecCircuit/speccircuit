"""Append-only SQLite event storage."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from speccircuit_core.sqlite import connect_sqlite, require_schema, sqlite_path

from .models import Event, NewEvent, compute_content_hash


@runtime_checkable
class EventStore(Protocol):
    """Minimal append-only event-store contract."""

    def append(self, event: NewEvent) -> Event: ...

    def read(self, run_id: str, after_seq: int = 0) -> Sequence[Event]: ...

    def read_all(self, after_id: int = 0) -> Sequence[Event]: ...

    def close(self) -> None: ...


class SQLiteEventStore:
    """SQLite event store with serialized writes and database-level locking."""

    def __init__(self, url: str) -> None:
        path = sqlite_path(url)
        self._connection = connect_sqlite(
            path,
            cross_thread=True,
            autocommit=True,
            row_factory=True,
        )
        self._lock = threading.RLock()
        try:
            require_schema(self._connection, ("events",), store="event store")
        except Exception:
            self._connection.close()
            raise

    def append(self, event: NewEvent) -> Event:
        """Append one event, allocating its run sequence in the transaction."""

        with self._lock:
            cursor = self._connection.cursor()
            try:
                cursor.execute("BEGIN IMMEDIATE")
                row = cursor.execute(
                    "SELECT COALESCE(MAX(seq), 0) + 1 AS seq FROM events WHERE run_id = ?",
                    (event.run_id,),
                ).fetchone()
                seq = int(row["seq"])
                content_hash = compute_content_hash(event, seq=seq)
                if event.content_hash is not None and event.content_hash != content_hash:
                    raise ValueError("provided content_hash does not match canonical event content")
                payload = json.dumps(
                    event.payload,
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                )
                cursor.execute(
                    """
                    INSERT INTO events (
                        run_id, seq, timestamp, type, actor, payload, parent_id,
                        tokens_in, tokens_out, cost, schema_version, content_hash
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event.run_id,
                        seq,
                        event.timestamp.isoformat(),
                        str(event.type),
                        event.actor,
                        payload,
                        event.parent_id,
                        event.tokens_in,
                        event.tokens_out,
                        event.cost,
                        event.schema_version,
                        content_hash,
                    ),
                )
                event_id = int(cursor.lastrowid)
                cursor.execute("COMMIT")
            except Exception:
                if self._connection.in_transaction:
                    cursor.execute("ROLLBACK")
                raise
        return Event(
            **event.model_dump(exclude={"seq", "content_hash"}),
            id=event_id,
            seq=seq,
            content_hash=content_hash,
        )

    def read(self, run_id: str, after_seq: int = 0) -> list[Event]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM events WHERE run_id = ? AND seq > ? ORDER BY seq",
                (run_id, after_seq),
            ).fetchall()
        return [self._from_row(row) for row in rows]

    def read_all(self, after_id: int = 0) -> list[Event]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM events WHERE id > ? ORDER BY id", (after_id,)
            ).fetchall()
        return [self._from_row(row) for row in rows]

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    @staticmethod
    def _from_row(row: sqlite3.Row) -> Event:
        return Event(
            id=row["id"],
            run_id=row["run_id"],
            seq=row["seq"],
            timestamp=row["timestamp"],
            type=row["type"],
            actor=row["actor"],
            payload=json.loads(row["payload"]),
            parent_id=row["parent_id"],
            tokens_in=row["tokens_in"],
            tokens_out=row["tokens_out"],
            cost=row["cost"],
            schema_version=row["schema_version"],
            content_hash=row["content_hash"],
        )
