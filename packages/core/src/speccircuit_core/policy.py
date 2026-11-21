"""Deterministic, durable human-attention policy."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import JsonValue

from .events import EventType, Recorder

type Decision = Literal["resume", "adjust", "abort"]


@dataclass(frozen=True, slots=True)
class AttentionDecision:
    request_id: str
    decision: Decision
    adjustments: Mapping[str, JsonValue]


class PauseFlow(Exception):
    """Control-flow signal indicating a durable pause, never an in-memory wait."""

    def __init__(self, request_id: str, reason: str, rationale: str) -> None:
        super().__init__(reason)
        self.request_id = request_id
        self.reason = reason
        self.rationale = rationale


class AttentionPolicy:
    """Request attention when blast radius strictly exceeds a fixed threshold."""

    def __init__(self, max_blast_radius: int = 100) -> None:
        if max_blast_radius < 0:
            raise ValueError("max_blast_radius must be non-negative")
        self.max_blast_radius = max_blast_radius

    def check(
        self,
        recorder: Recorder,
        *,
        blast_radius: int,
        step: int,
        rationale: str | None = None,
        correlation_key: str = "blast-radius",
    ) -> AttentionDecision | None:
        """Return a recorded decision, continue, or persist and raise a pause."""

        if blast_radius <= self.max_blast_radius:
            return None
        request_id = self.request_id(recorder.run_id, step, correlation_key)
        existing = self._decision(recorder, request_id)
        if existing is not None:
            return existing
        reason = "blast_radius_exceeded"
        explanation = rationale or (
            f"Blast radius {blast_radius} exceeds threshold {self.max_blast_radius}."
        )
        requested = any(
            str(event.type) == EventType.ATTENTION_REQUESTED
            and event.payload.get("request_id") == request_id
            for event in recorder.store.read(recorder.run_id)
        )
        if not requested:
            recorder.record(
                EventType.ATTENTION_REQUESTED,
                {
                    "request_id": request_id,
                    "reason": reason,
                    "rationale": explanation,
                    "step": step,
                    "blast_radius": blast_radius,
                    "threshold": self.max_blast_radius,
                },
            )
        raise PauseFlow(request_id, reason, explanation)

    def decide(
        self,
        recorder: Recorder,
        request_id: str,
        decision: Decision,
        *,
        adjustments: Mapping[str, JsonValue] | None = None,
    ) -> AttentionDecision:
        """Persist one decision; exact retries are idempotent."""

        requested = any(
            str(event.type) == EventType.ATTENTION_REQUESTED
            and event.payload.get("request_id") == request_id
            for event in recorder.store.read(recorder.run_id)
        )
        if not requested:
            raise ValueError(f"unknown attention request: {request_id}")
        normalized = dict(adjustments or {})
        existing = self._decision(recorder, request_id)
        if existing is not None:
            if existing.decision != decision or dict(existing.adjustments) != normalized:
                raise ValueError("attention request already has a different decision")
            return existing
        recorder.record(
            EventType.HUMAN_DECISION,
            {
                "request_id": request_id,
                "decision": decision,
                "adjustments": normalized,
            },
            actor="human",
        )
        recorder.record(
            EventType.ATTENTION_RESOLVED,
            {
                "request_id": request_id,
                "decision": decision,
                "adjustments": normalized,
            },
        )
        return AttentionDecision(request_id, decision, normalized)

    @staticmethod
    def request_id(run_id: str, step: int, correlation_key: str) -> str:
        return str(uuid5(NAMESPACE_URL, f"speccircuit:{run_id}:{step}:{correlation_key}"))

    @staticmethod
    def _decision(recorder: Recorder, request_id: str) -> AttentionDecision | None:
        for event in reversed(recorder.store.read(recorder.run_id)):
            if (
                str(event.type) == EventType.HUMAN_DECISION
                and event.payload.get("request_id") == request_id
            ):
                return AttentionDecision(
                    request_id=request_id,
                    decision=event.payload["decision"],
                    adjustments=event.payload.get("adjustments", {}),
                )
        return None
