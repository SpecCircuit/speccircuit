"""Strict per-review tool-call budget."""

from __future__ import annotations


class ToolBudget:
    """Count every tool request and admit execution only within the fixed limit.

    Part of the limit can be held back for a later phase: while held, those calls are
    neither remaining nor spendable, and ``release`` hands them back.
    """

    __slots__ = ("_held", "_limit", "_used")

    def __init__(self, limit: int) -> None:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise ValueError("tool budget limit must be a non-negative integer")
        self._limit = limit
        self._used = 0
        self._held = 0

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def used(self) -> int:
        return self._used

    @property
    def held(self) -> int:
        return self._held

    @property
    def remaining(self) -> int:
        return max(0, self._limit - self._held - self._used)

    @property
    def exhausted(self) -> bool:
        return self._used >= self._limit - self._held

    def hold(self, calls: int) -> int:
        """Hold back up to ``calls`` of the unspent limit and return how many were held."""
        if isinstance(calls, bool) or not isinstance(calls, int) or calls < 0:
            raise ValueError("held calls must be a non-negative integer")
        self._held += min(calls, self.remaining)
        return self._held

    def release(self) -> int:
        """Return the held calls to the spendable limit and report how many there were."""
        released, self._held = self._held, 0
        return released

    def consume(self) -> bool:
        """Count one request and return whether it was within the execution limit."""
        permitted = self._used < self._limit - self._held
        self._used += 1
        return permitted

    request = consume
