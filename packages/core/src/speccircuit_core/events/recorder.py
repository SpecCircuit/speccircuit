"""Convenient event producer bound to a run and actor."""

from __future__ import annotations

from datetime import datetime

from pydantic import JsonValue

from .models import Event, NewEvent
from .store import EventStore
from .types import EventType


class Recorder:
    """Records safe, normalized events without hiding the event store."""

    def __init__(self, store: EventStore, run_id: str, actor: str) -> None:
        self.store = store
        self.run_id = run_id
        self.actor = actor

    def record(
        self,
        event_type: EventType | str,
        payload: dict[str, JsonValue] | None = None,
        *,
        actor: str | None = None,
        parent_id: int | None = None,
        tokens_in: int = 0,
        tokens_out: int = 0,
        cost: float = 0.0,
        timestamp: datetime | None = None,
    ) -> Event:
        values = {
            "run_id": self.run_id,
            "type": event_type,
            "actor": actor or self.actor,
            "payload": payload or {},
            "parent_id": parent_id,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "cost": cost,
        }
        if timestamp is not None:
            values["timestamp"] = timestamp
        return self.store.append(NewEvent.model_validate(values))

    def for_actor(self, actor: str) -> Recorder:
        return Recorder(self.store, self.run_id, actor)
