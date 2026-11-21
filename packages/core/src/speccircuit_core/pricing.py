"""Per-model token rate cards with optional effective-date schedules."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any, NamedTuple

_CATEGORIES = ("input", "cache_write", "cache_read", "output")
# Published cache rates are usually these multiples of input, but several models
# round them independently, so a rate card may always state them explicitly.
_CACHE_WRITE_MULTIPLIER = 1.25
_CACHE_READ_MULTIPLIER = 0.10


class ModelRates(NamedTuple):
    """Dollars per million tokens for one model over one effective period."""

    input: float
    cache_write: float
    cache_read: float
    output: float

    def cost_for(
        self,
        *,
        tokens_in: int = 0,
        tokens_out: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
    ) -> float:
        """Price all four token categories at their own published rate."""

        return (
            tokens_in * self.input
            + tokens_out * self.output
            + cache_read_tokens * self.cache_read
            + cache_write_tokens * self.cache_write
        ) / 1_000_000


class _Period(NamedTuple):
    starts: date | None
    ends: date | None
    rates: ModelRates

    def covers(self, moment: date) -> bool:
        if self.starts is not None and moment < self.starts:
            return False
        return self.ends is None or moment <= self.ends


def _rate(entry: Mapping[str, Any], model: str, category: str, fallback: float | None) -> float:
    if category not in entry:
        if fallback is None:
            raise ValueError(f"model {model!r} is missing the {category!r} rate")
        return fallback
    value = entry[category]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"model {model!r} has a non-numeric {category!r} rate")
    amount = float(value)
    if amount < 0 or amount != amount or amount in (float("inf"), float("-inf")):
        raise ValueError(f"model {model!r} has a negative or non-finite {category!r} rate")
    return amount


def _parse_day(entry: Mapping[str, Any], model: str, key: str) -> date | None:
    if key not in entry or entry[key] is None:
        return None
    raw = entry[key]
    if not isinstance(raw, str):
        raise ValueError(f"model {model!r} has a non-string {key!r} date")
    try:
        return date.fromisoformat(raw.strip())
    except ValueError as error:
        raise ValueError(
            f"model {model!r} has an invalid {key!r} date; expected YYYY-MM-DD"
        ) from error


def _parse_period(entry: Any, model: str) -> _Period:
    if not isinstance(entry, Mapping):
        raise ValueError(f"model {model!r} must map to an object or a list of objects")
    base = _rate(entry, model, "input", None)
    rates = ModelRates(
        input=base,
        cache_write=_rate(entry, model, "cache_write", base * _CACHE_WRITE_MULTIPLIER),
        cache_read=_rate(entry, model, "cache_read", base * _CACHE_READ_MULTIPLIER),
        output=_rate(entry, model, "output", None),
    )
    starts = _parse_day(entry, model, "from")
    ends = _parse_day(entry, model, "until")
    if starts is not None and ends is not None and starts > ends:
        raise ValueError(f"model {model!r} has a period whose 'from' is after its 'until'")
    return _Period(starts, ends, rates)


class RateCard:
    """Resolves a model deployment id to its rates on a given date."""

    def __init__(self, schedules: Mapping[str, Sequence[_Period]]) -> None:
        self._schedules = dict(schedules)

    def __bool__(self) -> bool:
        return bool(self._schedules)

    @property
    def models(self) -> tuple[str, ...]:
        return tuple(sorted(self._schedules))

    def rates_for(self, model: str | None, on: date) -> ModelRates | None:
        """Return the rates covering ``on``, or ``None`` when nothing applies."""

        if not model:
            return None
        for period in self._schedules.get(model, ()):
            if period.covers(on):
                return period.rates
        return None

    @classmethod
    def parse(cls, value: str) -> RateCard:
        """Build a card from a JSON object mapping deployment id to rates.

        Each model maps either to one rate object or to a list of them carrying
        ``from``/``until`` days, which lets a published price change take effect
        on its own date without a redeploy.
        """

        raw = (value or "").strip()
        if not raw:
            return cls({})
        try:
            parsed = json.loads(raw)
        except ValueError as error:
            raise ValueError("model pricing is not valid JSON") from error
        if not isinstance(parsed, Mapping):
            raise ValueError("model pricing must be a JSON object keyed by deployment id")
        schedules: dict[str, tuple[_Period, ...]] = {}
        for model, entry in parsed.items():
            if not isinstance(model, str) or not model.strip():
                raise ValueError("model pricing has a blank deployment id")
            entries = entry if isinstance(entry, list) else [entry]
            if not entries:
                raise ValueError(f"model {model!r} has an empty pricing schedule")
            periods = tuple(_parse_period(item, model) for item in entries)
            undated = [
                period
                for period in periods
                if period.starts is None and period.ends is None
            ]
            if len(periods) > 1 and len(undated) > 1:
                raise ValueError(
                    f"model {model!r} has multiple open-ended periods; add 'from' or 'until'"
                )
            schedules[model.strip()] = periods
        return cls(schedules)
