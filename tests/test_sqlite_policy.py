from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

from speccircuit_core.events import EventType, Recorder, SQLiteEventStore
from speccircuit_core.graph import GraphStore
from speccircuit_core.projections import ProjectionStore
from speccircuit_core.runtime import SQLiteRequestCache
from speccircuit_core.sqlite import SQLITE_BUSY_TIMEOUT_MS, connect_sqlite
from speccircuit_pr_review import PrReviewArtifactStore
from support.db import migrated_path, migrated_url


def _policy(connection) -> tuple[str, int, int, int]:
    return (
        str(connection.execute("PRAGMA journal_mode").fetchone()[0]).casefold(),
        int(connection.execute("PRAGMA synchronous").fetchone()[0]),
        int(connection.execute("PRAGMA foreign_keys").fetchone()[0]),
        int(connection.execute("PRAGMA busy_timeout").fetchone()[0]),
    )


def test_all_owned_stores_share_sqlite_connection_policy(tmp_path) -> None:
    path = tmp_path / "policy.db"
    events = SQLiteEventStore(migrated_url(path))
    projections = ProjectionStore(migrated_url(path))
    graph = GraphStore(migrated_path(path))
    artifacts = PrReviewArtifactStore(migrated_path(path))
    cache = SQLiteRequestCache(migrated_path(path))
    stores = (events, projections, graph, artifacts, cache)
    try:
        for store in stores:
            assert _policy(store._connection) == (  # noqa: SLF001 - policy contract test
                "wal",
                1,  # SQLite's numeric value for NORMAL
                1,
                SQLITE_BUSY_TIMEOUT_MS,
            )
    finally:
        for store in reversed(stores):
            store.close()


def test_event_writer_waits_for_competing_writer_then_succeeds(tmp_path) -> None:
    path = tmp_path / "contention.db"
    event_store = SQLiteEventStore(migrated_url(path))
    blocker = connect_sqlite(path, autocommit=True)
    blocker.execute("BEGIN IMMEDIATE")
    started = threading.Event()

    def append() -> None:
        started.set()
        Recorder(event_store, "run", "test").record(EventType.RUN_STARTED)

    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(append)
            assert started.wait(timeout=1)
            time.sleep(0.05)
            assert not future.done()
            blocker.execute("COMMIT")
            future.result(timeout=2)
        assert [event.seq for event in event_store.read("run")] == [1]
    finally:
        if blocker.in_transaction:
            blocker.execute("ROLLBACK")
        blocker.close()
        event_store.close()
