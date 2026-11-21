"""Product-owned identifier generation for program records."""

from __future__ import annotations

import uuid
from typing import Protocol


class IdFactory(Protocol):
    def new(self, prefix: str) -> str: ...


class RandomIdFactory:
    """``<prefix>_<24 hex>`` from a random UUID; identities never derive from PR data."""

    def new(self, prefix: str) -> str:
        return f"{prefix}_{uuid.uuid4().hex[:24]}"


class SequentialIdFactory:
    """Deterministic identifiers for fixtures and parity harnesses."""

    def __init__(self, namespace: str = "seq") -> None:
        self._namespace = namespace
        self._counter = 0

    def new(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}_{self._namespace}{self._counter:06d}"


__all__ = ["IdFactory", "RandomIdFactory", "SequentialIdFactory"]
