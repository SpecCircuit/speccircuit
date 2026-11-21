from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from speccircuit_core.events import (
    Event,
    EventReplayError,
    EventType,
    NewEvent,
    Recorder,
    SQLiteEventStore,
    compute_content_hash,
    replay_timeline,
    timeline_summary,
)
from support.db import migrated_url, scratch_url


class FakeEventStore:
    """Read-only event copies for integrity failure tests."""

    def __init__(self, events: list[Event]) -> None:
        self.events = events

    def append(self, event: NewEvent) -> Event:
        raise AssertionError(f"replay must not append {event.type}")

    def read(self, run_id: str, after_seq: int = 0) -> list[Event]:
        del run_id
        return [event for event in self.events if event.seq > after_seq]

    def read_all(self, after_id: int = 0) -> list[Event]:
        return [event for event in self.events if event.id > after_id]

    def close(self) -> None:
        pass


def test_append_orders_events_and_hashes_canonical_payload(tmp_path) -> None:
    store = SQLiteEventStore(migrated_url(tmp_path / 'events.db'))
    recorder = Recorder(store, "run-1", "test")

    first = recorder.record(EventType.RUN_STARTED, {"z": 1, "a": {"b": True}})
    second = recorder.record(EventType.STEP_STARTED, {"name": "one", "step": 1})

    assert [event.seq for event in store.read("run-1")] == [1, 2]
    assert store.read("run-1", after_seq=1) == [second]
    assert len(first.content_hash) == 64
    same = NewEvent(
        run_id="run-1",
        timestamp=first.timestamp,
        type=first.type,
        actor=first.actor,
        payload={"a": {"b": True}, "z": 1},
    )
    assert compute_content_hash(same, seq=1) == first.content_hash
    assert store.append(same).content_hash != first.content_hash
    store.close()


def test_timestamp_is_utc_and_sensitive_payload_fields_are_rejected() -> None:
    event = NewEvent(
        run_id="run-1",
        timestamp=datetime(2026, 1, 1, 1, tzinfo=UTC),
        type=EventType.DATA_EGRESS,
        actor="adapter",
        payload={"summary": "metadata sent"},
    )
    assert event.timestamp.utcoffset() == UTC.utcoffset(event.timestamp)

    with pytest.raises(ValidationError, match="sensitive field"):
        NewEvent(
            run_id="run-1",
            type=EventType.DATA_EGRESS,
            actor="adapter",
            payload={"headers": {"opaque": "not allowed"}},
        )


def test_unique_per_run_sequences_under_concurrent_writers(tmp_path) -> None:
    url = migrated_url(tmp_path / 'concurrent.db')
    stores = [SQLiteEventStore(url) for _ in range(4)]

    def append(index: int) -> int:
        store = stores[index % len(stores)]
        return Recorder(store, "shared-run", "worker").record("worker_event", {"i": index}).seq

    with ThreadPoolExecutor(max_workers=4) as executor:
        sequences = list(executor.map(append, range(40)))

    assert sorted(sequences) == list(range(1, 41))
    assert [event.seq for event in stores[0].read("shared-run")] == list(range(1, 41))
    for store in stores:
        store.close()


def test_in_memory_store_and_global_read_order() -> None:
    store = SQLiteEventStore(scratch_url())
    Recorder(store, "a", "test").record("one")
    Recorder(store, "b", "test").record("two")

    events = store.read_all(after_id=0)
    assert [(event.run_id, event.seq) for event in events] == [("a", 1), ("b", 1)]
    assert store.read_all(after_id=events[0].id) == [events[1]]
    store.close()


def test_replay_timeline_validates_parent_linked_events(tmp_path) -> None:
    store = SQLiteEventStore(migrated_url(tmp_path / 'replay.db'))
    recorder = Recorder(store, "run-replay", "test")
    started = recorder.record(EventType.RUN_STARTED, {"flow_name": "fixture"})
    step = recorder.record(
        EventType.STEP_STARTED,
        {"step": 1, "name": "one"},
        parent_id=started.id,
    )
    completed = recorder.record(
        EventType.STEP_COMPLETED,
        {"step": 1, "name": "one", "output": {}},
        parent_id=step.id,
    )

    replayed = replay_timeline(store, "run-replay")

    assert replayed == (started, step, completed)
    assert [item["seq"] for item in timeline_summary(store, "run-replay")] == [1, 2, 3]
    store.close()


def test_replay_rejects_unknown_run() -> None:
    with pytest.raises(EventReplayError, match="does not exist"):
        replay_timeline(FakeEventStore([]), "missing")


def test_replay_rejects_copied_integrity_failures_without_sqlite_mutation(tmp_path) -> None:
    store = SQLiteEventStore(migrated_url(tmp_path / 'source.db'))
    recorder = Recorder(store, "run-1", "test")
    first = recorder.record(EventType.RUN_STARTED)
    second = recorder.record(EventType.STEP_STARTED, {"step": 1}, parent_id=first.id)
    original = store.read("run-1")

    failures = [
        ([first, second.model_copy(update={"seq": 3})], "not contiguous"),
        ([first.model_copy(update={"parent_id": second.id}), second], "not an earlier"),
        ([first, second.model_copy(update={"parent_id": 999})], "not an earlier"),
        ([first, second.model_copy(update={"id": first.id})], "duplicate event id"),
        ([first, second.model_copy(update={"run_id": "other"})], "belongs to run"),
        (
            [first, second.model_copy(update={"payload": {"step": 2}})],
            "content hash mismatch",
        ),
    ]
    for copied, message in failures:
        with pytest.raises(EventReplayError, match=message):
            replay_timeline(FakeEventStore(copied), "run-1")

    assert store.read("run-1") == original
    store.close()
