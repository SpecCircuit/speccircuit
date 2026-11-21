"""Explicitly deferred n8n outer-orchestrator adapter."""

from __future__ import annotations

from collections.abc import Mapping

from pydantic import JsonValue

from speccircuit_adapters.observability import AdapterObserver
from speccircuit_core.events import Recorder
from speccircuit_core.models import OperationContext


class N8nOrchestrator:
    """Mirror attempted use and fail locally; no n8n egress occurs."""

    def __init__(self, *, recorder: Recorder) -> None:
        self._observer = AdapterObserver(recorder, "n8n")

    def start(
        self,
        flow_name: str,
        inputs: Mapping[str, JsonValue],
        context: OperationContext,
    ) -> str:
        del flow_name, inputs, context
        with self._observer.action("start"):
            raise NotImplementedError("n8n orchestration is deferred")

    def resume(
        self,
        run_id: str,
        decision: str,
        context: OperationContext,
        *,
        adjustments: Mapping[str, JsonValue] | None = None,
    ) -> str:
        del run_id, decision, context, adjustments
        with self._observer.action("resume"):
            raise NotImplementedError("n8n orchestration is deferred")
