"""Digest-pinned verification image lock.

The lock records the built image digest, its base image, toolchain versions, SBOM and
scan identities, and the owner responsible for patching. The all-zero placeholder digest
used by the installed pilot profile is reported as unpinned and refused for execution.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, StringConstraints, ValidationError, field_validator, model_validator

from speccircuit_core.execution import (
    ContractModel,
    ExecutionInfrastructureError,
    ImageDigest,
    Label,
    Sha256Hex,
    require_utc,
)

UNPINNED_IMAGE_DIGEST = "sha256:" + "0" * 64
MAX_LOCK_BYTES = 64 * 1024
ImageReference = Annotated[
    str,
    StringConstraints(pattern=r"^[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*$"),
]


def is_unpinned_digest(digest: str) -> bool:
    return digest == UNPINNED_IMAGE_DIGEST


class ToolchainEntry(ContractModel):
    name: Label
    version: Label


class ScanSummary(ContractModel):
    scanner: Label
    critical: int = Field(ge=0, strict=True)
    high: int = Field(ge=0, strict=True)
    scanned_at: datetime | None = None

    @field_validator("scanned_at")
    @classmethod
    def validate_scanned_at(cls, value: datetime | None) -> datetime | None:
        return None if value is None else require_utc(value)


class VerificationImageLock(ContractModel):
    """Immutable record of the approved verification image."""

    schema_version: Literal[1] = 1
    image_reference: ImageReference
    image_digest: ImageDigest
    base_image_reference: ImageReference
    base_image_digest: ImageDigest
    # snapshot.debian.org timestamp (YYYYMMDDTHHMMSSZ) the Debian package set was upgraded
    # from at build time; None only for the unpinned placeholder.
    debian_snapshot: Annotated[str, StringConstraints(pattern=r"^\d{8}T\d{6}Z$")] | None = None
    toolchain: tuple[ToolchainEntry, ...] = Field(default_factory=tuple, max_length=64)
    built_at: datetime | None = None
    sbom_digest: Sha256Hex | None = None
    scan_summary: ScanSummary | None = None
    owner: Label
    patch_contact: Label
    pinned: bool

    @field_validator("schema_version", mode="before")
    @classmethod
    def validate_schema_version_is_integer(cls, value: Any) -> Any:
        if type(value) is not int:
            raise ValueError("schemaVersion must be an integer")
        return value

    @field_validator("built_at")
    @classmethod
    def validate_built_at(cls, value: datetime | None) -> datetime | None:
        return None if value is None else require_utc(value)

    @model_validator(mode="after")
    def validate_pinning(self) -> VerificationImageLock:
        if self.pinned and is_unpinned_digest(self.image_digest):
            raise ValueError("a pinned lock cannot carry the placeholder digest")
        if self.pinned and is_unpinned_digest(self.base_image_digest):
            raise ValueError("a pinned lock cannot carry a placeholder base digest")
        if self.pinned and (self.built_at is None or self.sbom_digest is None):
            raise ValueError("a pinned lock must record builtAt and sbomDigest")
        if not self.pinned and not is_unpinned_digest(self.image_digest):
            raise ValueError("a real digest must be marked pinned")
        return self

    @property
    def status(self) -> Literal["pinned", "unpinned"]:
        return "pinned" if self.pinned else "unpinned"

    def require_pinned(self) -> str:
        """Return the digest or raise; execution never starts from an unpinned lock."""

        if not self.pinned:
            raise ExecutionInfrastructureError(
                "image_unpinned", "verification image digest is not pinned"
            )
        return self.image_digest


def load_image_lock(path: Path | str) -> VerificationImageLock:
    """Load and validate one lock file from an absolute path."""

    candidate = Path(path)
    if not candidate.is_absolute():
        raise ExecutionInfrastructureError("image_lock_invalid", "lock path must be absolute")
    try:
        raw = candidate.read_bytes()
    except OSError as error:
        raise ExecutionInfrastructureError(
            "image_lock_missing", "verification image lock is unreadable"
        ) from error
    if len(raw) > MAX_LOCK_BYTES:
        raise ExecutionInfrastructureError("image_lock_invalid", "lock exceeds the size bound")
    try:
        return VerificationImageLock.model_validate(json.loads(raw.decode("utf-8")))
    except (UnicodeDecodeError, ValueError, ValidationError) as error:
        raise ExecutionInfrastructureError(
            "image_lock_invalid", "verification image lock is not a valid document"
        ) from error


__all__ = [
    "MAX_LOCK_BYTES",
    "UNPINNED_IMAGE_DIGEST",
    "ScanSummary",
    "ToolchainEntry",
    "VerificationImageLock",
    "is_unpinned_digest",
    "load_image_lock",
]
