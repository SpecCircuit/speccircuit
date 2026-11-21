"""Opt-in, TTL'd side store for verbatim LLM request bodies.

The event log records only a content hash and byte count for each request, so a
timeline proves *what happened* without retaining *what was said*. That is the
property ``tests/test_transparency.py`` protects, and this module does not
weaken it: prompts live here, in a separate table, keyed by the same
``content_hash`` the ``data_egress`` event already carries.

The split is the point. The event log stays append-only and content-free, so it
can be replayed and shared. This store is opt-in, expires on a TTL, and can be
dropped wholesale without touching the audit spine — which is what makes it safe
to enable against real repositories while iterating on prompt quality.
"""

from __future__ import annotations

import time
from pathlib import Path

from speccircuit_core.events import EventType, Recorder
from speccircuit_core.sqlite import connect_sqlite, require_schema


class SQLitePromptStore:
    """TTL store mapping a request's content hash to its verbatim body."""

    def __init__(
        self,
        database: str | Path,
        *,
        ttl_seconds: float = 604_800,
        recorder: Recorder | None = None,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self._connection = connect_sqlite(database)
        self._ttl_seconds = float(ttl_seconds)
        self._recorder = recorder
        try:
            require_schema(self._connection, ("prompt_bodies",), store="prompt store")
        except Exception:
            self._connection.close()
            raise

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> SQLitePromptStore:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def put(
        self,
        content_hash: str,
        run_id: str,
        body: str,
        *,
        ttl_seconds: float | None = None,
    ) -> None:
        """Persist one request body under the hash its egress event recorded."""

        ttl = self._ttl_seconds if ttl_seconds is None else float(ttl_seconds)
        if ttl <= 0:
            raise ValueError("ttl_seconds must be positive")
        now = time.time()
        with self._connection:
            self._connection.execute(
                """
                INSERT INTO prompt_bodies(content_hash, run_id, recorded_at, expires_at, body)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(content_hash, run_id) DO UPDATE SET
                    recorded_at = excluded.recorded_at,
                    expires_at = excluded.expires_at,
                    body = excluded.body
                """,
                (content_hash, run_id, now, now + ttl, body),
            )
        if self._recorder is not None:
            self._recorder.record(
                EventType.PROMPT_RETAINED,
                {"content_hash": content_hash, "expires_at": now + ttl},
            )

    def get(self, content_hash: str, run_id: str) -> str | None:
        """Return one stored body, or ``None`` when absent or expired."""

        row = self._connection.execute(
            "SELECT body, expires_at FROM prompt_bodies WHERE content_hash = ? AND run_id = ?",
            (content_hash, run_id),
        ).fetchone()
        if row is None:
            return None
        if float(row[1]) <= time.time():
            self.purge_expired()
            return None
        return str(row[0])

    def list_for_run(self, run_id: str) -> tuple[dict[str, object], ...]:
        """Return every unexpired body for one run, oldest first."""

        rows = self._connection.execute(
            """
            SELECT content_hash, recorded_at, body FROM prompt_bodies
            WHERE run_id = ? AND expires_at > ?
            ORDER BY recorded_at, rowid
            """,
            (run_id, time.time()),
        ).fetchall()
        return tuple(
            {"content_hash": row[0], "recorded_at": row[1], "body": row[2]} for row in rows
        )

    def purge_expired(self) -> int:
        """Delete every expired body and report how many rows went."""

        with self._connection:
            cursor = self._connection.execute(
                "DELETE FROM prompt_bodies WHERE expires_at <= ?", (time.time(),)
            )
        return int(cursor.rowcount or 0)

    def purge_run(self, run_id: str) -> int:
        """Delete every retained body for one run, expired or not."""

        with self._connection:
            cursor = self._connection.execute(
                "DELETE FROM prompt_bodies WHERE run_id = ?", (run_id,)
            )
        return int(cursor.rowcount or 0)


PromptStore = SQLitePromptStore
