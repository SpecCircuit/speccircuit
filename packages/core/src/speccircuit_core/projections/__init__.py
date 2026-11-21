"""Replayable SQLite read models derived exclusively from events."""

from __future__ import annotations

import json
import threading
from typing import Any

from speccircuit_core.events import Event, EventStore, EventType
from speccircuit_core.pricing import RateCard
from speccircuit_core.sqlite import connect_sqlite, require_schema, sqlite_path

PROJECTION_TABLES: tuple[str, ...] = (
    "projection_runs",
    "projection_steps",
    "projection_findings",
    "projection_attention_queue",
    "projection_cost_rollup",
    "projection_applied_events",
    "projection_checkpoint",
)


def _fallback_step_name(step: int) -> str:
    """Name a step whose event carried none.

    Core deliberately holds no list of a vertical's phases. It used to, and the copy
    drifted from the flow it described -- naming a step "Jira check" long after that
    slot became the behavior comparison. Every run records its own ``step_names`` on
    ``run_started``, so this is only reached by a malformed or truncated event.
    """

    return f"Step {step}"


class ProjectionStore:
    """Idempotent projections with a durable global event checkpoint."""

    def __init__(self, url: str, *, rate_card: RateCard | None = None) -> None:
        path = sqlite_path(url)
        self._connection = connect_sqlite(
            path,
            cross_thread=True,
            row_factory=True,
        )
        self._rate_card = rate_card or RateCard({})
        self._lock = threading.RLock()
        try:
            require_schema(self._connection, PROJECTION_TABLES, store="projection store")
        except Exception:
            self._connection.close()
            raise

    @property
    def checkpoint(self) -> int:
        row = self._connection.execute(
            "SELECT event_id FROM projection_checkpoint WHERE singleton = 1"
        ).fetchone()
        return int(row["event_id"])

    def apply(self, event: Event) -> bool:
        """Apply an event once. Returns false when it was already applied."""

        with self._lock, self._connection:
            inserted = self._connection.execute(
                "INSERT OR IGNORE INTO projection_applied_events(event_id) VALUES (?)",
                (event.id,),
            )
            if inserted.rowcount == 0:
                return False
            self._apply_event(event)
            self._connection.execute(
                "UPDATE projection_checkpoint SET event_id = MAX(event_id, ?) WHERE singleton = 1",
                (event.id,),
            )
        return True

    def _apply_event(self, event: Event) -> None:
        event_type = str(event.type)
        payload = event.payload
        timestamp = event.timestamp.isoformat()
        if event_type == EventType.RUN_ADMITTED:
            self._connection.execute(
                """
                INSERT OR IGNORE INTO projection_runs
                    (run_id, flow_name, status, inputs, started_at)
                VALUES (?, ?, 'queued', ?, ?)
                """,
                (
                    event.run_id,
                    payload.get("flow_name"),
                    self._json(payload.get("inputs", {})),
                    timestamp,
                ),
            )
        elif event_type == EventType.RUN_STARTED:
            self._connection.execute(
                """
                INSERT INTO projection_runs
                    (run_id, flow_name, status, inputs, started_at)
                VALUES (?, ?, 'running', ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    flow_name = excluded.flow_name,
                    status = 'running',
                    inputs = excluded.inputs,
                    started_at = COALESCE(projection_runs.started_at, excluded.started_at),
                    completed_at = NULL,
                    error = NULL
                """,
                (
                    event.run_id,
                    payload.get("flow_name"),
                    self._json(payload.get("inputs", {})),
                    timestamp,
                ),
            )
            # The flow declares how many steps it has; seeding a fixed count would
            # invent rows for shorter flows and truncate longer ones.
            names = payload.get("step_names") or ()
            for step in range(1, len(names) + 1):
                name = str(names[step - 1])
                self._connection.execute(
                    """
                    INSERT OR IGNORE INTO projection_steps
                        (run_id, step, name, status, payload)
                    VALUES (?, ?, ?, 'pending', '{}')
                    """,
                    (event.run_id, step, name),
                )
        elif event_type == EventType.RUN_INTERRUPTED:
            self._set_run_status(event.run_id, "interrupted")
        elif event_type == EventType.RUN_COMPLETED:
            self._terminal_run(event, "completed", None)
        elif event_type == EventType.RUN_FAILED:
            self._terminal_run(event, "failed", str(payload.get("error", "flow failed")))
        elif event_type == EventType.FLOW_PAUSED:
            self._set_run_status(event.run_id, "paused")
        elif event_type == EventType.FLOW_RESUMED:
            self._set_run_status(event.run_id, "running")
        elif event_type in {
            EventType.STEP_STARTED,
            EventType.STEP_COMPLETED,
            EventType.STEP_SKIPPED,
            EventType.STEP_FAILED,
        }:
            self._apply_step(event)
        elif event_type == EventType.REVIEW_RESULT:
            self._apply_findings(event)
        elif event_type == EventType.ATTENTION_REQUESTED:
            request_id = str(payload.get("request_id") or event.id)
            self._connection.execute(
                """
                INSERT OR IGNORE INTO projection_attention_queue
                    (request_id, run_id, status, reason, rationale, requested_at, adjustments)
                VALUES (?, ?, 'open', ?, ?, ?, '{}')
                """,
                (
                    request_id,
                    event.run_id,
                    payload.get("reason"),
                    payload.get("rationale"),
                    timestamp,
                ),
            )
        elif event_type == EventType.ATTENTION_RESOLVED:
            request_id = str(payload.get("request_id") or "")
            self._connection.execute(
                """
                UPDATE projection_attention_queue
                SET status = 'resolved', resolved_at = ?, decision = ?, adjustments = ?
                WHERE request_id = ? AND status = 'open'
                """,
                (
                    timestamp,
                    payload.get("decision"),
                    self._json(payload.get("adjustments", {})),
                    request_id,
                ),
            )
        elif event_type == EventType.TOKENS_USED:
            self._apply_cost(event)

    def _terminal_run(self, event: Event, status: str, error: str | None) -> None:
        self._connection.execute(
            """
            UPDATE projection_runs SET status = ?, completed_at = ?, error = ?
            WHERE run_id = ?
            """,
            (status, event.timestamp.isoformat(), error, event.run_id),
        )

    def _set_run_status(self, run_id: str, status: str) -> None:
        self._connection.execute(
            """
            UPDATE projection_runs
            SET status = ?,
                completed_at = CASE WHEN ? = 'running' THEN NULL ELSE completed_at END,
                error = CASE WHEN ? = 'running' THEN NULL ELSE error END
            WHERE run_id = ?
            """,
            (status, status, status, run_id),
        )

    def _apply_step(self, event: Event) -> None:
        payload = event.payload
        step = int(payload["step"])
        name = str(payload.get("name") or _fallback_step_name(step))
        statuses = {
            EventType.STEP_STARTED: "running",
            EventType.STEP_COMPLETED: "completed",
            EventType.STEP_SKIPPED: "skipped",
            EventType.STEP_FAILED: "failed",
        }
        status = statuses[str(event.type)]
        started_at = event.timestamp.isoformat() if status == "running" else None
        ended_at = event.timestamp.isoformat() if status != "running" else None
        self._connection.execute(
            """
            INSERT INTO projection_steps
                (run_id, step, name, status, started_at, ended_at, payload)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id, step) DO UPDATE SET
                name = excluded.name, status = excluded.status,
                started_at = COALESCE(projection_steps.started_at, excluded.started_at),
                ended_at = COALESCE(excluded.ended_at, projection_steps.ended_at),
                payload = excluded.payload
            """,
            (
                event.run_id,
                step,
                name,
                status,
                started_at,
                ended_at,
                self._json(payload),
            ),
        )

    def _apply_findings(self, event: Event) -> None:
        # Each review result is the run's whole review, so a re-run replaces the last one.
        self._connection.execute(
            "DELETE FROM projection_findings WHERE run_id = ? AND source_event_id <> ?",
            (event.run_id, event.id),
        )
        for index, raw in enumerate(event.payload.get("findings", [])):
            finding = dict(raw)
            self._connection.execute(
                """
                INSERT OR IGNORE INTO projection_findings
                    (source_event_id, finding_index, run_id, category, severity,
                     file, lines, body, confidence, data)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.id,
                    index,
                    event.run_id,
                    finding.get("category"),
                    finding.get("severity"),
                    finding.get("file"),
                    self._json(finding.get("lines")),
                    finding.get("body") or finding.get("explanation"),
                    finding.get("confidence"),
                    self._json(finding),
                ),
            )

    def _reprice(self, event: Event, cache_read: int, cache_write: int) -> tuple[float, str] | None:
        """Cost an event the meter left unpriced, at the rates of its own date.

        Events are immutable, so a rate card configured after a run cannot change
        what was recorded. Pricing during replay recovers the spend without
        touching the log, and dating it by the event keeps a later price change
        from being applied retroactively to older turns.
        """

        rates = self._rate_card.rates_for(event.payload.get("model"), event.timestamp.date())
        if rates is None:
            return None
        cost = rates.cost_for(
            tokens_in=event.tokens_in,
            tokens_out=event.tokens_out,
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
        )
        return cost, "repriced"

    def _apply_cost(self, event: Event) -> None:
        step = int(event.payload.get("step") or 0)
        skill = str(event.payload.get("skill") or "")
        cache_read = self._nonnegative(event.payload.get("cache_read_tokens"))
        cache_write = self._nonnegative(event.payload.get("cache_write_tokens"))
        source = event.payload.get("cost_source")
        cost_source = str(source) if source is not None else None
        cost = event.cost
        if cost_source == "unavailable" and self._rate_card:
            repriced = self._reprice(event, cache_read, cache_write)
            if repriced is not None:
                cost, cost_source = repriced
        self._connection.execute(
            """
            INSERT INTO projection_cost_rollup
                (run_id, step, skill, tokens_in, tokens_out, cost,
                 cache_read_tokens, cache_write_tokens, cost_source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id, step, skill) DO UPDATE SET
                tokens_in = tokens_in + excluded.tokens_in,
                tokens_out = tokens_out + excluded.tokens_out,
                cost = cost + excluded.cost,
                cache_read_tokens = cache_read_tokens + excluded.cache_read_tokens,
                cache_write_tokens = cache_write_tokens + excluded.cache_write_tokens,
                cost_source = CASE
                    WHEN 'provider' IN (excluded.cost_source, projection_cost_rollup.cost_source)
                        THEN 'provider'
                    WHEN 'configured' IN (excluded.cost_source, projection_cost_rollup.cost_source)
                        THEN 'configured'
                    WHEN 'repriced' IN (excluded.cost_source, projection_cost_rollup.cost_source)
                        THEN 'repriced'
                    ELSE COALESCE(excluded.cost_source, projection_cost_rollup.cost_source)
                END
            """,
            (
                event.run_id,
                step,
                skill,
                event.tokens_in,
                event.tokens_out,
                cost,
                cache_read,
                cache_write,
                cost_source,
            ),
        )
        self._connection.execute(
            """
            UPDATE projection_runs SET
                tokens_in = tokens_in + ?, tokens_out = tokens_out + ?, cost = cost + ?,
                cache_read_tokens = cache_read_tokens + ?,
                cache_write_tokens = cache_write_tokens + ?,
                cost_source = CASE
                    WHEN 'provider' IN (?, cost_source) THEN 'provider'
                    WHEN 'configured' IN (?, cost_source) THEN 'configured'
                    WHEN 'repriced' IN (?, cost_source) THEN 'repriced'
                    ELSE COALESCE(?, cost_source)
                END
            WHERE run_id = ?
            """,
            (
                event.tokens_in,
                event.tokens_out,
                cost,
                cache_read,
                cache_write,
                cost_source,
                cost_source,
                cost_source,
                cost_source,
                event.run_id,
            ),
        )

    @staticmethod
    def _nonnegative(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 0
        return max(0, int(value))

    def catch_up(self, event_store: EventStore) -> int:
        applied = 0
        for event in event_store.read_all(self.checkpoint):
            applied += self.apply(event)
        return applied

    def reset(self) -> None:
        with self._lock, self._connection:
            for table in (
                "projection_runs",
                "projection_steps",
                "projection_findings",
                "projection_attention_queue",
                "projection_cost_rollup",
                "projection_applied_events",
            ):
                self._connection.execute(f"DELETE FROM {table}")
            self._connection.execute(
                "UPDATE projection_checkpoint SET event_id = 0 WHERE singleton = 1"
            )

    def rebuild(self, event_store: EventStore) -> int:
        self.reset()
        return self.catch_up(event_store)

    def list_runs(self) -> list[dict[str, Any]]:
        return self._rows("SELECT * FROM projection_runs ORDER BY started_at DESC")

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        rows = self._rows("SELECT * FROM projection_runs WHERE run_id = ?", (run_id,))
        return rows[0] if rows else None

    def list_steps(self, run_id: str) -> list[dict[str, Any]]:
        return self._rows(
            "SELECT * FROM projection_steps WHERE run_id = ? ORDER BY step", (run_id,)
        )

    def get_step(self, run_id: str, step: int) -> dict[str, Any] | None:
        rows = self._rows(
            "SELECT * FROM projection_steps WHERE run_id = ? AND step = ?",
            (run_id, step),
        )
        return rows[0] if rows else None

    def list_findings(self, run_id: str) -> list[dict[str, Any]]:
        return self._rows(
            """
            SELECT run_id, category, severity, file, lines, body, confidence,
                   source_event_id, finding_index, data
            FROM projection_findings WHERE run_id = ?
            ORDER BY source_event_id, finding_index
            """,
            (run_id,),
        )

    def get_finding(self, source_event_id: int, finding_index: int) -> dict[str, Any] | None:
        rows = self._rows(
            """
            SELECT run_id, category, severity, file, lines, body, confidence,
                   source_event_id, finding_index, data
            FROM projection_findings
            WHERE source_event_id = ? AND finding_index = ?
            """,
            (source_event_id, finding_index),
        )
        return rows[0] if rows else None

    def list_attention(self, *, status: str | None = None) -> list[dict[str, Any]]:
        if status is None:
            return self._rows(
                "SELECT * FROM projection_attention_queue ORDER BY requested_at"
            )
        return self._rows(
            "SELECT * FROM projection_attention_queue WHERE status = ? ORDER BY requested_at",
            (status,),
        )

    def get_attention(self, request_id: str) -> dict[str, Any] | None:
        rows = self._rows(
            "SELECT * FROM projection_attention_queue WHERE request_id = ?", (request_id,)
        )
        return rows[0] if rows else None

    def list_costs(self, run_id: str) -> list[dict[str, Any]]:
        rows = self._rows(
            """
            SELECT * FROM projection_cost_rollup
            WHERE run_id = ? ORDER BY step, skill
            """,
            (run_id,),
        )
        for row in rows:
            row["step"] = row["step"] or None
            row["skill"] = row["skill"] or None
        return rows

    def _rows(self, sql: str, parameters: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            rows = [dict(row) for row in self._connection.execute(sql, parameters).fetchall()]
        for row in rows:
            for key in ("inputs", "payload", "lines", "data", "adjustments"):
                if key in row and row[key] is not None:
                    row[key] = json.loads(row[key])
        return rows

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def close(self) -> None:
        with self._lock:
            self._connection.close()


__all__ = ["ProjectionStore"]
