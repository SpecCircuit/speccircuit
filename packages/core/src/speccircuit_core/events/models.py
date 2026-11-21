"""Immutable event models and canonical content hashing."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator

from .types import EventType

_SENSITIVE_KEYS = {
    "api_key",
    "access_token",
    "api_token",
    "authorization",
    "bearer",
    "client_secret",
    "cookie",
    "cookies",
    "credential",
    "credentials",
    "headers",
    "password",
    "private_key",
    "refresh_token",
    "secret",
    "session",
    "token",
}


def utc_now() -> datetime:
    """Return an aware UTC timestamp."""

    return datetime.now(UTC)


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    return value.astimezone(UTC)


def _check_safe_payload(value: JsonValue, path: str = "payload") -> JsonValue:
    if isinstance(value, dict):
        for key, item in value.items():
            if key.casefold() in _SENSITIVE_KEYS:
                raise ValueError(f"sensitive field is not allowed in events: {path}.{key}")
            _check_safe_payload(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _check_safe_payload(item, f"{path}[{index}]")
    return value


class NewEvent(BaseModel):
    """An event before its database identity and run sequence are allocated."""

    model_config = ConfigDict(frozen=True, extra="forbid", use_enum_values=True)

    run_id: str = Field(min_length=1)
    seq: int | None = Field(default=None, ge=1)
    timestamp: datetime = Field(default_factory=utc_now)
    type: EventType | str
    actor: str = Field(min_length=1)
    payload: dict[str, JsonValue] = Field(default_factory=dict)
    parent_id: int | None = Field(default=None, ge=1)
    tokens_in: int = Field(default=0, ge=0)
    tokens_out: int = Field(default=0, ge=0)
    cost: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    schema_version: int = Field(default=1, ge=1)
    content_hash: str | None = None

    @field_validator("timestamp")
    @classmethod
    def validate_timestamp(cls, value: datetime) -> datetime:
        return _utc(value)

    @field_validator("payload")
    @classmethod
    def validate_payload(cls, value: dict[str, JsonValue]) -> dict[str, JsonValue]:
        _check_safe_payload(value)
        return value


class Event(NewEvent):
    """A persisted immutable event."""

    id: int = Field(ge=1)
    seq: int = Field(ge=1)
    content_hash: str = Field(min_length=64, max_length=64)


def canonical_event_json(event: NewEvent, *, seq: int) -> str:
    """Serialize hash-bearing event fields deterministically."""

    data: dict[str, Any] = event.model_dump(mode="json", exclude={"content_hash", "seq"})
    data["seq"] = seq
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_content_hash(event: NewEvent, *, seq: int) -> str:
    """Return the SHA-256 address of an event's canonical persisted content."""

    return hashlib.sha256(canonical_event_json(event, seq=seq).encode()).hexdigest()
