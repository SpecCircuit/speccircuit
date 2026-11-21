"""Token and cost recording."""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import JsonValue

from .events import Event, EventType, Recorder
from .models import LLMUsage
from .pricing import RateCard


class CostMeter:
    """Emits the sole event type consumed by cost projections."""

    def __init__(
        self,
        recorder: Recorder,
        *,
        rate_card: RateCard | None = None,
    ) -> None:
        self._recorder = recorder
        self._rate_card = rate_card or RateCard({})

    def record(
        self,
        usage: LLMUsage,
        *,
        step: int | None = None,
        skill: str | None = None,
        model: str | None = None,
        metadata: dict[str, JsonValue] | None = None,
    ) -> Event:
        rates = self._rate_card.rates_for(model, datetime.now(UTC).date())
        if usage.cost > 0:
            cost = usage.cost
            cost_source = "provider"
        elif rates is not None:
            # Cached tokens dominate agent workloads and carry their own rates, so
            # pricing input and output alone understates spend several-fold.
            cost = rates.cost_for(
                tokens_in=usage.tokens_in,
                tokens_out=usage.tokens_out,
                cache_read_tokens=usage.cache_read_tokens,
                cache_write_tokens=usage.cache_write_tokens,
            )
            cost_source = "configured"
        else:
            cost = 0.0
            cost_source = "unavailable"
        payload: dict[str, JsonValue] = {
            "step": step,
            "skill": skill,
            "model": model,
            "cache_read_tokens": usage.cache_read_tokens,
            "cache_write_tokens": usage.cache_write_tokens,
            **(metadata or {}),
            "cost_source": cost_source,
        }
        return self._recorder.record(
            EventType.TOKENS_USED,
            payload,
            tokens_in=usage.tokens_in,
            tokens_out=usage.tokens_out,
            cost=cost,
        )

    emit = record
