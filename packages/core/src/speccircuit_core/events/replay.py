"""Read-only event timeline replay with integrity validation."""

from __future__ import annotations

from typing import Any

from .models import Event, NewEvent, compute_content_hash
from .store import EventStore


class EventReplayError(ValueError):
    """Raised when a persisted run timeline fails integrity validation."""


def replay_timeline(
    store: EventStore,
    run_id: str,
    *,
    verify_hashes: bool = True,
) -> tuple[Event, ...]:
    """Return one run in sequence order after validating its event relationships."""

    events = tuple(sorted(store.read(run_id), key=lambda event: event.seq))
    if not events:
        raise EventReplayError(f"run does not exist: {run_id}")

    seen_ids: set[int] = set()
    for expected_seq, event in enumerate(events, start=1):
        if event.seq != expected_seq:
            raise EventReplayError(
                f"event sequence is not contiguous: expected {expected_seq}, got {event.seq}"
            )
        if event.run_id != run_id:
            raise EventReplayError(
                f"event {event.id} belongs to run {event.run_id!r}, not {run_id!r}"
            )
        if event.id in seen_ids:
            raise EventReplayError(f"duplicate event id in timeline: {event.id}")
        if event.parent_id is not None and event.parent_id not in seen_ids:
            raise EventReplayError(
                f"event {event.id} parent {event.parent_id} is not an earlier timeline event"
            )
        if verify_hashes:
            try:
                canonical = NewEvent.model_validate(
                    event.model_dump(exclude={"id", "content_hash"})
                )
                expected_hash = compute_content_hash(canonical, seq=event.seq)
            except (TypeError, ValueError) as error:
                raise EventReplayError(
                    f"invalid canonical content for event {event.id}"
                ) from error
            if event.content_hash != expected_hash:
                raise EventReplayError(f"content hash mismatch for event {event.id}")
        seen_ids.add(event.id)

    return events


def timeline_summary(
    store: EventStore,
    run_id: str,
    *,
    verify_hashes: bool = True,
) -> list[dict[str, Any]]:
    """Return the validated persisted timeline as JSON-friendly event dictionaries."""

    return [
        event.model_dump(mode="json")
        for event in replay_timeline(store, run_id, verify_hashes=verify_hashes)
    ]


__all__ = ["EventReplayError", "replay_timeline", "timeline_summary"]
