"""Safe event mirroring shared by all adapters."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Protocol

from speccircuit_core.events import EventType, Recorder


class PromptRetainer(Protocol):
    """Sink for verbatim request bodies, keyed by the hash the event records."""

    def put(self, content_hash: str, run_id: str, body: str) -> None: ...


class AdapterObserver:
    """Mirror adapter actions using strictly allowlisted, content-free payloads."""

    def __init__(
        self,
        recorder: Recorder,
        adapter: str,
        destination_host: str | None = None,
        *,
        prompt_retainer: PromptRetainer | None = None,
    ) -> None:
        self._recorder = recorder
        self.adapter = adapter
        self.destination_host = destination_host
        self._prompt_retainer = prompt_retainer

    def _payload(self, operation: str) -> dict[str, str]:
        payload = {"adapter": self.adapter, "operation": operation}
        if self.destination_host:
            payload["destination_host"] = self.destination_host
        return payload

    @contextmanager
    def action(self, operation: str) -> Iterator[None]:
        """Record the lifecycle of one logical port action."""

        started = self._recorder.record(
            EventType.ADAPTER_CALL_STARTED,
            self._payload(operation),
        )
        try:
            yield
        except Exception as exc:
            payload = self._payload(operation)
            payload["exception_type"] = type(exc).__name__
            self._recorder.record(
                EventType.ADAPTER_CALL_FAILED,
                payload,
                parent_id=started.id,
            )
            raise
        else:
            self._recorder.record(
                EventType.ADAPTER_CALL_COMPLETED,
                self._payload(operation),
                parent_id=started.id,
            )

    def data_egress(
        self,
        operation: str,
        *,
        data_categories: tuple[str, ...],
        byte_count: int,
        content_hash: str,
        body: str | None = None,
    ) -> None:
        """Record a content-free egress summary immediately before a network call.

        ``body`` is never written to the event log. It is handed to the opt-in
        prompt retainer, if one is configured, so the verbatim request lands in a
        separate droppable store under the hash recorded here.
        """

        payload: dict[str, object] = {
            **self._payload(operation),
            "data_categories": sorted(set(data_categories)),
            "byte_count": max(0, byte_count),
            "content_hash": content_hash,
        }
        self._recorder.record(EventType.DATA_EGRESS, payload)
        if body is not None and self._prompt_retainer is not None:
            self._prompt_retainer.put(content_hash, self._recorder.run_id, body)


def content_fingerprint(value: bytes | str) -> tuple[int, str]:
    """Return UTF-8 byte size and SHA-256 without retaining the input."""

    data = value.encode("utf-8") if isinstance(value, str) else value
    return len(data), hashlib.sha256(data).hexdigest()
