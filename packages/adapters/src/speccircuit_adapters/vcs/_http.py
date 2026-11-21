"""Bounded retry for idempotent provider reads, shared by every VCS adapter.

Only ``GET``, ``HEAD``, and ``OPTIONS`` are ever retried. Any other method is sent
exactly once whatever the response, so a write (a comment, a check run, a report) can
never be duplicated by this layer; a caller that needs write retries must make the
write idempotent itself and own that loop.

A read is retried on HTTP 429, on a GitHub-style rate-limit 403 (one that carries
``Retry-After`` or ``X-RateLimit-Remaining: 0``), on 500/502/503/504, and on transport
failures (connection, timeout, protocol). A server hint (``Retry-After`` in seconds or
as an HTTP date, else ``X-RateLimit-Reset`` when the remaining quota is zero) is
honoured exactly; without one the delay is exponential backoff with jitter. A hint
longer than the policy's per-wait bound fails immediately rather than blocking a
review, and the sum of waits is bounded too. Exhaustion raises ``RetryExhausted``,
which each adapter translates into its own typed, sanitized error.
"""

from __future__ import annotations

import random
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Literal

import httpx

IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
SERVER_ERROR_STATUSES = frozenset({500, 502, 503, 504})
_NUMBER = re.compile(r"\d+(?:\.\d+)?")

RetryReason = Literal["rate_limited", "server_error", "transport_error"]
ExhaustionReason = Literal[
    "rate_limited", "server_error", "transport_error", "wait_exceeds_bound"
]


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Attempt and wait bounds for one logical idempotent read."""

    max_attempts: int = 4
    base_delay_seconds: float = 0.5
    max_delay_seconds: float = 30.0
    max_total_delay_seconds: float = 60.0

    def __post_init__(self) -> None:
        if isinstance(self.max_attempts, bool) or not isinstance(self.max_attempts, int):
            raise ValueError("max_attempts must be an integer")
        if not 1 <= self.max_attempts <= 10:
            raise ValueError("max_attempts must be between 1 and 10")
        for name in ("base_delay_seconds", "max_delay_seconds", "max_total_delay_seconds"):
            value = getattr(self, name)
            if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
                raise ValueError(f"{name} must be a non-negative number")
        if self.max_delay_seconds > 600 or self.max_total_delay_seconds > 1_800:
            raise ValueError("retry waits must stay bounded")


NO_RETRY = RetryPolicy(max_attempts=1)


class RetryExhausted(Exception):
    """Retries of an idempotent read ran out; carries no provider content."""

    def __init__(
        self, reason: ExhaustionReason, *, attempts: int, status: int | None
    ) -> None:
        super().__init__(f"retries exhausted ({reason}) after {attempts} attempt(s)")
        self.reason: ExhaustionReason = reason
        self.attempts = attempts
        self.status = status


@dataclass(frozen=True, slots=True)
class RetryNotice:
    """What ``on_retry`` is told before each wait; content-free by construction."""

    attempt: int
    delay_seconds: float
    reason: RetryReason
    status: int | None


def is_rate_limited(response: httpx.Response) -> bool:
    """Return whether a response is an explicit primary or secondary rate limit."""

    if response.status_code == 429:
        return True
    if response.status_code != 403:
        return False
    headers = response.headers
    return "retry-after" in headers or headers.get("x-ratelimit-remaining") == "0"


def retry_reason(response: httpx.Response) -> RetryReason | None:
    """Classify a response as retryable, or ``None`` when it is final."""

    if is_rate_limited(response):
        return "rate_limited"
    if response.status_code in SERVER_ERROR_STATUSES:
        return "server_error"
    return None


def server_wait_seconds(response: httpx.Response, *, now: float) -> float | None:
    """Return the wait a provider asked for, or ``None`` when it gave no hint."""

    retry_after = response.headers.get("retry-after")
    if retry_after is not None:
        value = retry_after.strip()
        if _NUMBER.fullmatch(value):
            return float(value)
        try:
            moment = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            moment = None
        if moment is not None and moment.tzinfo is not None:
            return max(0.0, moment.timestamp() - now)
    if response.headers.get("x-ratelimit-remaining") == "0":
        reset = response.headers.get("x-ratelimit-reset", "").strip()
        if _NUMBER.fullmatch(reset):
            return max(0.0, float(reset) - now)
    return None


class RetryingSender:
    """Send one logical request with bounded retries when, and only when, it is safe.

    ``sleep``, ``clock``, and ``jitter`` are injectable so tests run instantly and
    deterministically. ``jitter`` returns a float in ``[0, 1)``; the backoff delay is
    scaled into ``[50%, 100%)`` of its exponential value.
    """

    def __init__(
        self,
        policy: RetryPolicy | None = None,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
        jitter: Callable[[], float] = random.random,
        on_retry: Callable[[RetryNotice], None] | None = None,
    ) -> None:
        self.policy = policy or RetryPolicy()
        self._sleep = sleep
        self._clock = clock
        self._jitter = jitter
        self._on_retry = on_retry

    def send(self, method: str, send: Callable[[], httpx.Response]) -> httpx.Response:
        """Return the first final response from ``send``; raise on exhaustion.

        ``send`` must perform exactly one HTTP exchange per call. For a non-idempotent
        method it is called once and its response returned unconditionally.
        """

        if method.upper() not in IDEMPOTENT_METHODS:
            return send()
        policy = self.policy
        waited = 0.0
        for attempt in range(1, policy.max_attempts + 1):
            status: int | None = None
            hint: float | None = None
            try:
                response = send()
            except httpx.TransportError:
                reason: RetryReason = "transport_error"
            else:
                classified = retry_reason(response)
                if classified is None:
                    return response
                reason = classified
                status = response.status_code
                hint = server_wait_seconds(response, now=self._clock())
                response.close()
            if attempt == policy.max_attempts:
                raise RetryExhausted(reason, attempts=attempt, status=status)
            if hint is not None and hint > policy.max_delay_seconds:
                raise RetryExhausted("wait_exceeds_bound", attempts=attempt, status=status)
            delay = hint if hint is not None else self._backoff(attempt)
            if waited + delay > policy.max_total_delay_seconds:
                raise RetryExhausted("wait_exceeds_bound", attempts=attempt, status=status)
            if self._on_retry is not None:
                self._on_retry(
                    RetryNotice(attempt=attempt, delay_seconds=delay, reason=reason, status=status)
                )
            self._sleep(delay)
            waited += delay
        raise AssertionError("unreachable")  # pragma: no cover

    def _backoff(self, attempt: int) -> float:
        policy = self.policy
        ceiling = min(policy.max_delay_seconds, policy.base_delay_seconds * 2 ** (attempt - 1))
        fraction = min(max(self._jitter(), 0.0), 1.0)
        return ceiling * (0.5 + fraction / 2)


def next_link(response: httpx.Response) -> str | None:
    """Return the ``rel="next"`` URL of an RFC 8288 ``Link`` header, if any."""

    header = response.headers.get("link")
    if not header:
        return None
    for part in header.split(","):
        section = part.strip()
        if not section.startswith("<") or ">" not in section:
            continue
        target, _, parameters = section[1:].partition(">")
        relations = {
            item.strip().partition("=")[2].strip('"')
            for item in parameters.split(";")
            if item.strip().startswith("rel=")
        }
        if any("next" in relation.split() for relation in relations):
            return target
    return None


__all__ = [
    "IDEMPOTENT_METHODS",
    "NO_RETRY",
    "SERVER_ERROR_STATUSES",
    "RetryExhausted",
    "RetryNotice",
    "RetryPolicy",
    "RetryingSender",
    "is_rate_limited",
    "next_link",
    "retry_reason",
    "server_wait_seconds",
]
