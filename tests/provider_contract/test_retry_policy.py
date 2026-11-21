"""The shared retry helper retries idempotent reads only, within explicit bounds."""

from __future__ import annotations

import httpx
import pytest

from speccircuit_adapters.vcs._http import (
    IDEMPOTENT_METHODS,
    RetryExhausted,
    RetryingSender,
    RetryNotice,
    RetryPolicy,
    next_link,
    retry_reason,
    server_wait_seconds,
)


def _sender(**kwargs) -> tuple[RetryingSender, list[float], list[RetryNotice]]:
    sleeps: list[float] = []
    notices: list[RetryNotice] = []
    sender = RetryingSender(
        kwargs.pop("policy", RetryPolicy()),
        sleep=sleeps.append,
        clock=lambda: 1_000.0,
        jitter=kwargs.pop("jitter", lambda: 0.0),
        on_retry=notices.append,
    )
    return sender, sleeps, notices


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "post"])
@pytest.mark.parametrize("status", [429, 500, 503])
def test_non_idempotent_methods_are_sent_exactly_once(method: str, status: int) -> None:
    sender, sleeps, _ = _sender()
    calls: list[int] = []

    def send() -> httpx.Response:
        calls.append(1)
        return httpx.Response(status, headers={"retry-after": "1"})

    response = sender.send(method, send)
    assert response.status_code == status
    assert calls == [1] and sleeps == []


def test_non_idempotent_transport_errors_propagate_without_retry() -> None:
    sender, sleeps, _ = _sender()
    calls: list[int] = []

    def send() -> httpx.Response:
        calls.append(1)
        raise httpx.ConnectError("refused")

    with pytest.raises(httpx.ConnectError):
        sender.send("POST", send)
    assert calls == [1] and sleeps == []


def test_idempotent_methods_are_exactly_get_head_options() -> None:
    assert frozenset({"GET", "HEAD", "OPTIONS"}) == IDEMPOTENT_METHODS


def test_backoff_is_exponential_jittered_and_capped() -> None:
    policy = RetryPolicy(
        max_attempts=6, base_delay_seconds=1.0, max_delay_seconds=4.0,
        max_total_delay_seconds=100.0,
    )
    sender, sleeps, notices = _sender(policy=policy, jitter=lambda: 0.999)
    with pytest.raises(RetryExhausted) as exhausted:
        sender.send("GET", lambda: httpx.Response(502))
    assert exhausted.value.reason == "server_error" and exhausted.value.attempts == 6
    assert [round(delay, 2) for delay in sleeps] == [1.0, 2.0, 4.0, 4.0, 4.0]
    assert [notice.attempt for notice in notices] == [1, 2, 3, 4, 5]
    assert all(notice.status == 502 for notice in notices)


def test_total_wait_is_bounded() -> None:
    policy = RetryPolicy(max_attempts=10, max_delay_seconds=10.0, max_total_delay_seconds=15.0)
    sender, sleeps, _ = _sender(policy=policy)
    with pytest.raises(RetryExhausted) as exhausted:
        sender.send("GET", lambda: httpx.Response(429, headers={"retry-after": "8"}))
    assert exhausted.value.reason == "wait_exceeds_bound"
    assert sleeps == [8.0]


def test_final_responses_are_returned_untouched() -> None:
    sender, sleeps, _ = _sender()
    for status in (200, 201, 304, 400, 401, 403, 404, 409, 422):
        assert sender.send("GET", lambda status=status: httpx.Response(status)).status_code == (
            status
        )
    assert sleeps == []


def test_rate_limit_classification_and_server_hints() -> None:
    assert retry_reason(httpx.Response(429)) == "rate_limited"
    assert retry_reason(httpx.Response(403, headers={"retry-after": "1"})) == "rate_limited"
    assert retry_reason(httpx.Response(403, headers={"x-ratelimit-remaining": "0"})) == (
        "rate_limited"
    )
    assert retry_reason(httpx.Response(403)) is None
    assert retry_reason(httpx.Response(501)) is None
    reset = httpx.Response(
        403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1012"}
    )
    assert server_wait_seconds(reset, now=1_000.0) == 12.0
    assert server_wait_seconds(httpx.Response(429, headers={"retry-after": "x"}), now=0) is None
    past = httpx.Response(429, headers={"retry-after": "Thu, 01 Jan 1970 00:00:00 GMT"})
    assert server_wait_seconds(past, now=1_000.0) == 0.0


def test_policy_rejects_unbounded_values() -> None:
    for kwargs in (
        {"max_attempts": 0},
        {"max_attempts": 11},
        {"max_attempts": True},
        {"base_delay_seconds": -1},
        {"max_delay_seconds": 601},
        {"max_total_delay_seconds": 1_801},
    ):
        with pytest.raises(ValueError):
            RetryPolicy(**kwargs)


def test_link_header_parsing() -> None:
    response = httpx.Response(
        200,
        headers={
            "link": '<https://api.github.com/x?page=1>; rel="prev", '
            '<https://api.github.com/x?page=3>; rel="next", '
            '<https://api.github.com/x?page=9>; rel="last"'
        },
    )
    assert next_link(response) == "https://api.github.com/x?page=3"
    assert next_link(httpx.Response(200)) is None
    assert next_link(httpx.Response(200, headers={"link": "garbage"})) is None
