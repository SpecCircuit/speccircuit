from __future__ import annotations

import json
from datetime import date

import pytest

from speccircuit_core.pricing import RateCard

_SONNET_5 = "my-claude-sonnet-5"
_CARD = json.dumps(
    {
        "my-claude-opus-5": {
            "input": 5.00,
            "cache_write": 6.25,
            "cache_read": 0.50,
            "output": 25.00,
        },
        _SONNET_5: [
            {
                "until": "2026-08-31",
                "input": 2.00,
                "cache_write": 2.50,
                "cache_read": 0.20,
                "output": 10.00,
            },
            {
                "from": "2026-09-01",
                "input": 3.00,
                "cache_write": 3.75,
                "cache_read": 0.30,
                "output": 15.00,
            },
        ],
    }
)


def test_empty_pricing_is_falsy_and_prices_nothing() -> None:
    card = RateCard.parse("")
    assert not card
    assert card.models == ()
    assert card.rates_for("my-claude-opus-5", date(2026, 8, 26)) is None


def test_unlisted_model_and_missing_name_stay_unpriced() -> None:
    card = RateCard.parse(_CARD)
    assert card.rates_for("some-other-deployment", date(2026, 8, 26)) is None
    assert card.rates_for(None, date(2026, 8, 26)) is None


def test_all_four_categories_are_billed_at_their_own_rate() -> None:
    rates = RateCard.parse(_CARD).rates_for("my-claude-opus-5", date(2026, 8, 26))
    assert rates is not None
    # Cache reads are discounted but not free, so a cache-heavy turn still bills.
    assert rates.cost_for(
        tokens_in=1_000_000,
        tokens_out=1_000_000,
        cache_write_tokens=1_000_000,
        cache_read_tokens=1_000_000,
    ) == pytest.approx(36.75)
    assert rates.cost_for(cache_read_tokens=1_000_000) == pytest.approx(0.50)


def test_scheduled_rate_change_applies_on_its_effective_date() -> None:
    card = RateCard.parse(_CARD)
    intro = card.rates_for(_SONNET_5, date(2026, 8, 31))
    standard = card.rates_for(_SONNET_5, date(2026, 9, 1))
    assert intro is not None and standard is not None
    # "until" is inclusive: the last intro day still bills at intro rates.
    assert (intro.input, intro.output) == (2.00, 10.00)
    assert (standard.input, standard.output) == (3.00, 15.00)
    assert card.rates_for(_SONNET_5, date(2027, 6, 1)) == standard


def test_a_date_outside_every_period_is_unpriced() -> None:
    card = RateCard.parse(json.dumps({"m": [{"from": "2026-09-01", "input": 1, "output": 2}]}))
    assert card.rates_for("m", date(2026, 8, 31)) is None
    assert card.rates_for("m", date(2026, 9, 1)) is not None


def test_cache_rates_default_to_the_usual_multipliers() -> None:
    rates = RateCard.parse(json.dumps({"m": {"input": 4.0, "output": 20.0}})).rates_for(
        "m", date(2026, 8, 26)
    )
    assert rates is not None
    assert rates.cache_write == pytest.approx(5.0)
    assert rates.cache_read == pytest.approx(0.4)


@pytest.mark.parametrize(
    "payload",
    [
        "{not json",
        "[]",
        json.dumps({"m": {"output": 1.0}}),
        json.dumps({"m": {"input": 1.0}}),
        json.dumps({"m": {"input": -1.0, "output": 1.0}}),
        json.dumps({"m": {"input": "free", "output": 1.0}}),
        json.dumps({"m": {"input": True, "output": 1.0}}),
        json.dumps({"m": []}),
        json.dumps({"m": {"input": 1.0, "output": 2.0, "from": "31-08-2026"}}),
        json.dumps({"m": {"input": 1, "output": 2, "from": "2026-09-02", "until": "2026-09-01"}}),
        json.dumps({"m": [{"input": 1, "output": 2}, {"input": 3, "output": 4}]}),
    ],
)
def test_malformed_pricing_is_rejected(payload: str) -> None:
    with pytest.raises(ValueError):
        RateCard.parse(payload)
