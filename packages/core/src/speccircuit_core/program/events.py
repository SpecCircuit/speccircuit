"""The append-only, hash-chained project audit stream.

Project events carry identifiers, digests, statuses, counts, and rationale codes only.
The payload schema makes free text unrepresentable: every string value must look like an
identifier, digest, or code, so source, diffs, prompts, provider bodies, and secrets cannot
ride along. The run-scoped event log is never reused for project history, and vice versa.
"""

from __future__ import annotations

import re
from typing import Literal, get_args

from pydantic import Field, field_validator, model_validator

from .common import ProgramId, ProgramModel, Sha256, program_digest

ProjectEventType = Literal[
    "project_created",
    "attachment_added",
    "attachment_access_changed",
    "attachment_publication_changed",
    "promotion_recorded",
    "promotion_refused",
    "transaction_applied",
    "transaction_rejected",
    "pointer_moved",
    "reconciliation_recorded",
    "ambiguity_resolved",
    "publication_recorded",
    "publication_refused",
    "publication_superseded",
    "evidence_withdrawn",
    "migration_applied",
]
PROJECT_EVENT_TYPES: tuple[ProjectEventType, ...] = get_args(ProjectEventType)
GENESIS_HASH = "0" * 64
MAX_PAYLOAD_KEYS = 32

_KEY = re.compile(r"^[a-z][A-Za-z0-9]{0,63}$")
_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")

PayloadScalar = None | bool | int | str
PayloadValue = PayloadScalar | tuple[PayloadScalar, ...]


def _check_token(value: PayloadScalar) -> PayloadScalar:
    if isinstance(value, str) and not _TOKEN.fullmatch(value):
        raise ValueError("project event strings must be identifiers, digests, or codes")
    return value


class ProjectEvent(ProgramModel):
    project_id: ProgramId
    sequence: int = Field(ge=1, strict=True)
    event_type: ProjectEventType
    payload: dict[str, PayloadValue] = Field(default_factory=dict)
    previous_hash: Sha256
    event_hash: Sha256

    @field_validator("payload")
    @classmethod
    def validate_payload(cls, value: dict[str, PayloadValue]) -> dict[str, PayloadValue]:
        if len(value) > MAX_PAYLOAD_KEYS:
            raise ValueError("project event payloads are bounded")
        for key, item in value.items():
            if not _KEY.fullmatch(key):
                raise ValueError("project event payload keys must be camelCase identifiers")
            if isinstance(item, tuple):
                if len(item) > 64:
                    raise ValueError("project event payload lists are bounded")
                for element in item:
                    _check_token(element)
            else:
                _check_token(item)
        return value

    @model_validator(mode="after")
    def validate_hash(self) -> ProjectEvent:
        if self.event_hash != compute_event_hash(
            self.project_id, self.sequence, self.event_type, self.payload, self.previous_hash
        ):
            raise ValueError("project event hash does not match its content")
        return self


def compute_event_hash(
    project_id: str,
    sequence: int,
    event_type: str,
    payload: dict[str, PayloadValue],
    previous_hash: str,
) -> str:
    return program_digest(
        {
            "projectId": project_id,
            "sequence": sequence,
            "eventType": event_type,
            "payload": {key: list(v) if isinstance(v, tuple) else v for key, v in payload.items()},
            "previousHash": previous_hash,
        }
    )


def next_project_event(
    project_id: str,
    previous: ProjectEvent | None,
    event_type: ProjectEventType,
    payload: dict[str, PayloadValue],
) -> ProjectEvent:
    sequence = 1 if previous is None else previous.sequence + 1
    previous_hash = GENESIS_HASH if previous is None else previous.event_hash
    return ProjectEvent(
        project_id=project_id,
        sequence=sequence,
        event_type=event_type,
        payload=payload,
        previous_hash=previous_hash,
        event_hash=compute_event_hash(project_id, sequence, event_type, payload, previous_hash),
    )


def verify_event_chain(events: list[ProjectEvent]) -> None:
    """Raise ``ValueError`` unless ``events`` is one gap-free, correctly linked chain."""

    previous_hash = GENESIS_HASH
    for expected_sequence, event in enumerate(events, start=1):
        ProjectEvent.model_validate(event)
        if event.sequence != expected_sequence:
            raise ValueError("project event sequence has a gap or reordering")
        if event.previous_hash != previous_hash:
            raise ValueError("project event chain is broken")
        previous_hash = event.event_hash


__all__ = [
    "GENESIS_HASH",
    "PROJECT_EVENT_TYPES",
    "ProjectEvent",
    "ProjectEventType",
    "compute_event_hash",
    "next_project_event",
    "verify_event_chain",
]
