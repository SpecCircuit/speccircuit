"""Shared vocabulary for the persistent semantic program contracts.

Every program value type is frozen, rejects unknown fields, carries a schema version
where it is persisted, and bounds every collection. Nothing here knows about pull
requests, providers' payloads, run orchestration, renderers, or layout: run and comparison
references are opaque identifiers and digests.
"""

from __future__ import annotations

from typing import Annotated, Literal, get_args

from pydantic import Field, StringConstraints

from speccircuit_core.execution.canonical import canonical_json, compute_digest

from ..behavior.models import StrictModel

PROGRAM_SCHEMA_VERSION = 1

MAX_PARENTS = 2
MAX_EVIDENCE_REFS = 256
MAX_COMMANDS_PER_TRANSACTION = 200
MAX_CANDIDATES = 500
MAX_RATIONALE_CODES = 16
MAX_COVERAGE_PATHS = 5_000

ProgramId = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"),
]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
GitRevision = Annotated[str, StringConstraints(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
RunRef = Annotated[str, StringConstraints(min_length=1, max_length=256)]
Rationale = Annotated[str, StringConstraints(min_length=1, max_length=2_000)]
ShortLabel = Annotated[str, StringConstraints(min_length=1, max_length=200)]
ReasonCode = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]

PointerKind = Literal["current", "desired"]
POINTER_KINDS: tuple[PointerKind, ...] = get_args(PointerKind)
Surface = Literal["drakon", "api", "cli"]
SURFACES: tuple[Surface, ...] = get_args(Surface)


class ProgramModel(StrictModel):
    """Frozen, camelCase, extra-forbidding base shared by every program contract."""


class ActorRef(ProgramModel):
    """A configured local operator principal and the surface the action came from.

    This is attribution on a single-operator self-hosted install, not authentication.
    """

    operator_id: ProgramId
    surface: Surface


def program_json(value: object) -> str:
    """Canonical sorted, compact camelCase JSON of a program value."""

    return canonical_json(value)


def program_digest(value: object) -> str:
    """Lowercase SHA-256 of canonical program JSON."""

    return compute_digest(value)


def derived_id(prefix: str, *parts: object) -> str:
    """Return ``prefix_<24 hex>`` from canonical JSON of ``parts``."""

    return f"{prefix}_{compute_digest(list(parts))[:24]}"


BoundedCodes = Annotated[tuple[ReasonCode, ...], Field(max_length=MAX_RATIONALE_CODES)]

__all__ = [
    "MAX_CANDIDATES",
    "MAX_COMMANDS_PER_TRANSACTION",
    "MAX_COVERAGE_PATHS",
    "MAX_EVIDENCE_REFS",
    "MAX_PARENTS",
    "MAX_RATIONALE_CODES",
    "POINTER_KINDS",
    "PROGRAM_SCHEMA_VERSION",
    "SURFACES",
    "ActorRef",
    "BoundedCodes",
    "GitRevision",
    "PointerKind",
    "ProgramId",
    "ProgramModel",
    "Rationale",
    "ReasonCode",
    "RunRef",
    "Sha256",
    "ShortLabel",
    "Surface",
    "derived_id",
    "program_digest",
    "program_json",
]
