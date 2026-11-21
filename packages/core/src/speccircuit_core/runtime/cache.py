"""Optional SQLite cache for normalized LLM requests and responses."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel, JsonValue

from speccircuit_core.events import EventType, Recorder
from speccircuit_core.sqlite import connect_sqlite, require_schema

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


def _normalized(value: Any) -> JsonValue:
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    serialized = json.dumps(value, ensure_ascii=False, allow_nan=False)
    return json.loads(serialized)


def _canonical_json(value: Any) -> str:
    return json.dumps(
        _normalized(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def canonical_cache_key(request: Any) -> str:
    """Hash a normalized request without persisting its potentially sensitive text."""
    return hashlib.sha256(_canonical_json(request).encode()).hexdigest()


def _reject_sensitive_keys(value: JsonValue) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key.casefold() in _SENSITIVE_KEYS:
                raise ValueError("cache result contains a sensitive field")
            _reject_sensitive_keys(item)
    elif isinstance(value, list):
        for item in value:
            _reject_sensitive_keys(item)


class SQLiteRequestCache:
    """TTL cache storing only a request hash and normalized response JSON."""

    def __init__(
        self,
        database: str | Path,
        *,
        ttl_seconds: float = 3600,
        recorder: Recorder | None = None,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self._connection = connect_sqlite(database)
        self._ttl_seconds = float(ttl_seconds)
        self._recorder = recorder
        try:
            require_schema(self._connection, ("runtime_cache",), store="request cache")
        except Exception:
            self._connection.close()
            raise

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> SQLiteRequestCache:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    @staticmethod
    def key_for(request: Any) -> str:
        return canonical_cache_key(request)

    def get(self, request: Any) -> JsonValue | None:
        key = canonical_cache_key(request)
        row = self._connection.execute(
            "SELECT response_json, expires_at FROM runtime_cache WHERE cache_key = ?", (key,)
        ).fetchone()
        now = time.time()
        if row is None or float(row[1]) <= now:
            if row is not None:
                with self._connection:
                    self._connection.execute(
                        "DELETE FROM runtime_cache WHERE cache_key = ?", (key,)
                    )
            self._record(EventType.CACHE_MISS, key)
            return None
        self._record(EventType.CACHE_HIT, key)
        return json.loads(row[0])

    def put(self, request: Any, response: Any, *, ttl_seconds: float | None = None) -> str:
        ttl = self._ttl_seconds if ttl_seconds is None else float(ttl_seconds)
        if ttl <= 0:
            raise ValueError("ttl_seconds must be positive")
        key = canonical_cache_key(request)
        normalized = _normalized(response)
        _reject_sensitive_keys(normalized)
        response_json = json.dumps(
            normalized,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        with self._connection:
            self._connection.execute(
                """
                INSERT INTO runtime_cache(cache_key, response_json, expires_at)
                VALUES (?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    response_json = excluded.response_json,
                    expires_at = excluded.expires_at
                """,
                (key, response_json, time.time() + ttl),
            )
        self._record(EventType.CACHE_WRITTEN, key)
        return key

    def _record(self, event_type: EventType, key: str) -> None:
        if self._recorder is not None:
            self._recorder.record(event_type, {"cache_key": key})


RequestCache = SQLiteRequestCache
RuntimeCache = SQLiteRequestCache
