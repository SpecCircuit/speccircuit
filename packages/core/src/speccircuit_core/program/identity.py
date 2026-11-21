"""Workspace → Project → RepositoryAttachment → ProjectBehavior identities.

There is one implicit local workspace. Provider kind, normalized host, and repository key
identify an attachment; PR numbers, provider payloads, and run IDs are never identity
components. Grant references name configured credentials; they never hold a secret.
"""

from __future__ import annotations

import re
from typing import Annotated, Literal, get_args

from pydantic import Field, StringConstraints, field_validator, model_validator

from .common import PROGRAM_SCHEMA_VERSION, ProgramId, ProgramModel, ShortLabel

ProviderKind = Literal["github", "bitbucket_dc", "local_git"]
PROVIDER_KINDS: tuple[ProviderKind, ...] = get_args(ProviderKind)
AccessStatus = Literal["unverified", "verified", "access_lost"]
ACCESS_STATUSES: tuple[AccessStatus, ...] = get_args(AccessStatus)

GrantRef = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")]
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST = re.compile(rf"^(?:local|{_LABEL}(?:\.{_LABEL})*(?::[0-9]{{1,5}})?)$")
_REPOSITORY_KEY = re.compile(r"^[A-Za-z0-9._~-]{1,100}(?:/[A-Za-z0-9._~-]{1,100}){1,2}$")


def normalize_repository_key(value: str) -> str:
    """Return the canonical repository key; provider-specific case rules are applied."""

    return value.strip().strip("/")


class ProjectRef(ProgramModel):
    schema_version: Literal[PROGRAM_SCHEMA_VERSION] = PROGRAM_SCHEMA_VERSION
    project_id: ProgramId
    name: ShortLabel


class RepositoryIdentity(ProgramModel):
    """The provider-neutral identity of one repository."""

    provider_kind: ProviderKind
    host: Annotated[str, StringConstraints(min_length=1, max_length=260)]
    repository_key: Annotated[str, StringConstraints(min_length=3, max_length=260)]

    @field_validator("host")
    @classmethod
    def validate_host(cls, value: str) -> str:
        value = value.lower()
        if not _HOST.fullmatch(value):
            raise ValueError("host must be a normalized lowercase hostname without scheme")
        return value

    @field_validator("repository_key")
    @classmethod
    def validate_repository_key(cls, value: str) -> str:
        value = normalize_repository_key(value)
        if not _REPOSITORY_KEY.fullmatch(value) or any(
            part in {".", ".."} for part in value.split("/")
        ):
            raise ValueError("repository key must be owner/name or project/name segments")
        return value

    @model_validator(mode="after")
    def normalize_case(self) -> RepositoryIdentity:
        """Apply the provider's own case rules so every spelling maps to one identity.

        GitHub owner and repository names are case-insensitive; a Bitbucket Data Center
        project key is case-insensitive (uppercased) and a repository slug is lowercase.
        These match the VCS adapters' ``repository_identity`` normalization.
        """

        key = self.repository_key
        if self.provider_kind == "github":
            key = key.casefold()
        elif self.provider_kind == "bitbucket_dc":
            project, _, slug = key.partition("/")
            key = f"{project.upper()}/{slug.casefold()}"
        if key != self.repository_key:
            object.__setattr__(self, "repository_key", key)
        return self


class RepositoryAttachment(ProgramModel):
    schema_version: Literal[PROGRAM_SCHEMA_VERSION] = PROGRAM_SCHEMA_VERSION
    attachment_id: ProgramId
    project_id: ProgramId
    repository: RepositoryIdentity
    read_grant_ref: GrantRef | None = None
    publish_grant_ref: GrantRef | None = None
    publication_enabled: bool = False
    access_status: AccessStatus = "unverified"

    @property
    def visible(self) -> bool:
        """Whether history behind this attachment may be served or used."""

        return self.access_status != "access_lost"


class ProjectBehaviorRef(ProgramModel):
    """A stable product-owned behavior identity inside one project.

    ``project_behavior_id`` equals the ``BehaviorModel.id`` of every revision recorded
    under it, so identity-seeded analysis and exact reconciliation compare one value.
    """

    project_id: ProgramId
    project_behavior_id: ProgramId
    # The repository the behavior describes; losing access to it hides the behavior.
    attachment_id: ProgramId
    title: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    retired: bool = Field(default=False, strict=True)


__all__ = [
    "ACCESS_STATUSES",
    "PROVIDER_KINDS",
    "AccessStatus",
    "GrantRef",
    "ProjectBehaviorRef",
    "ProjectRef",
    "ProviderKind",
    "RepositoryAttachment",
    "RepositoryIdentity",
    "normalize_repository_key",
]
