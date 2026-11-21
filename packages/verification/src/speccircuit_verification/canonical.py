"""Deterministic identities for verification records."""

from __future__ import annotations

from typing import Any

from speccircuit_core.execution import canonical_json, compute_digest


def deterministic_id(prefix: str, *parts: Any) -> str:
    """Return ``prefix_<24 hex>`` derived from canonical JSON of ``parts``."""

    return f"{prefix}_{compute_digest(list(parts))[:24]}"


__all__ = ["canonical_json", "compute_digest", "deterministic_id"]
