"""Deterministic canonical JSON and digests for execution contracts."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from pydantic import BaseModel


def canonical_json(value: Any) -> str:
    """Serialize a model or JSON-compatible value as sorted, compact, UTF-8 JSON."""

    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json", by_alias=True)
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def compute_digest(value: Any) -> str:
    """Return the lowercase SHA-256 of canonical JSON."""

    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def content_digest(content: bytes) -> str:
    """Return the lowercase SHA-256 of raw bytes."""

    return hashlib.sha256(content).hexdigest()


__all__ = ["canonical_json", "compute_digest", "content_digest"]
