"""Provider-neutral publication value types.

Each target receives two distinct artifacts: an always-informational behavior comparison
report (plus one upserted comment), and, only in blocking mode for an allowlisted
repository, a protected-requirements status whose title states its scope. Payloads are
rendered from typed records through an allowlisted template and digested; the idempotency
key is ``(target, semanticComparisonId, behaviorRevision, artifactKind)``.
"""

from __future__ import annotations

from typing import Annotated, Literal, get_args

from pydantic import Field, StringConstraints, model_validator

from .common import (
    PROGRAM_SCHEMA_VERSION,
    GitRevision,
    ProgramId,
    ProgramModel,
    Sha256,
    program_digest,
)
from .identity import RepositoryIdentity

ArtifactKind = Literal["comparison_report", "comparison_comment", "protected_requirements"]
ARTIFACT_KINDS: tuple[ArtifactKind, ...] = get_args(ArtifactKind)
Conclusion = Literal["neutral", "success", "failure"]
PublicationState = Literal["pending", "published", "superseded", "stale", "failed", "refused"]
PUBLICATION_STATES: tuple[PublicationState, ...] = get_args(PublicationState)
PublicationRefusal = Literal[
    "publication_disabled",
    "no_publish_grant",
    "destination_mismatch",
    "stale_head",
    "access_lost",
    "not_blocking",
    "no_gate_scope",
    "writes_disabled",
]
PUBLICATION_REFUSALS: tuple[PublicationRefusal, ...] = get_args(PublicationRefusal)
PROTECTED_SCOPE_STATEMENT = (
    "protected machine requirements; not behavior acceptance or merge safety"
)
MAX_PAYLOAD_BODY_CHARS = 60_000
MAX_SUMMARY_CHARS = 60_000
MAX_TITLE_CHARS = 200

ErrorCategory = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
PublicationText = Annotated[str, StringConstraints(min_length=1, max_length=MAX_PAYLOAD_BODY_CHARS)]


class PublicationTarget(ProgramModel):
    """The exact destination: one PR on one repository of one attachment."""

    schema_version: Literal[PROGRAM_SCHEMA_VERSION] = PROGRAM_SCHEMA_VERSION
    project_id: ProgramId
    attachment_id: ProgramId
    repository: RepositoryIdentity
    pull_request: int = Field(ge=1, strict=True)
    head_revision: GitRevision

    @property
    def target_id(self) -> str:
        """Stable per PR; head movement supersedes rather than forks the target."""

        digest = program_digest(
            {
                "attachmentId": self.attachment_id,
                "repository": self.repository.model_dump(mode="json", by_alias=True),
                "pullRequest": self.pull_request,
            }
        )
        return f"tgt_{digest[:24]}"


class PublicationPayload(ProgramModel):
    """A template-rendered, bounded, digested artifact body."""

    schema_version: Literal[PROGRAM_SCHEMA_VERSION] = PROGRAM_SCHEMA_VERSION
    artifact_kind: ArtifactKind
    template_version: Literal["publication_template_v1"] = "publication_template_v1"
    title: Annotated[str, StringConstraints(min_length=1, max_length=MAX_TITLE_CHARS)]
    summary: Annotated[str, StringConstraints(min_length=1, max_length=MAX_SUMMARY_CHARS)]
    body: PublicationText
    conclusion: Conclusion
    truncated: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def validate_payload(self) -> PublicationPayload:
        if self.artifact_kind != "protected_requirements" and self.conclusion != "neutral":
            raise ValueError("behavior comparison artifacts are always informational")
        if (
            self.artifact_kind == "protected_requirements"
            and PROTECTED_SCOPE_STATEMENT not in self.title
        ):
            raise ValueError("protected requirement titles must state their scope")
        return self

    @property
    def digest(self) -> str:
        return program_digest(self)


def compute_idempotency_key(
    target_id: str, semantic_comparison_id: str, behavior_revision: str, artifact_kind: str
) -> str:
    digest = program_digest(
        {
            "target": target_id,
            "semanticComparisonId": semantic_comparison_id,
            "behaviorRevision": behavior_revision,
            "artifactKind": artifact_kind,
        }
    )
    return f"pubk_{digest[:40]}"


class ProviderObjectRef(ProgramModel):
    """An opaque provider object identity (comment ID, check run ID, report key)."""

    kind: Literal["comment", "check_run", "insights_report", "commit_status"]
    object_id: Annotated[str, StringConstraints(min_length=1, max_length=200)]


class PublicationRecord(ProgramModel):
    schema_version: Literal[PROGRAM_SCHEMA_VERSION] = PROGRAM_SCHEMA_VERSION
    idempotency_key: Annotated[str, StringConstraints(pattern=r"^pubk_[0-9a-f]{40}$")]
    project_id: ProgramId
    target_id: ProgramId
    target: PublicationTarget
    semantic_comparison_id: ProgramId
    behavior_revision: Sha256
    artifact_kind: ArtifactKind
    payload_digest: Sha256
    conclusion: Conclusion
    state: PublicationState
    refusal: PublicationRefusal | None = None
    provider_object: ProviderObjectRef | None = None
    superseded_by: Annotated[str, StringConstraints(pattern=r"^pubk_[0-9a-f]{40}$")] | None = None

    @model_validator(mode="after")
    def validate_record(self) -> PublicationRecord:
        expected = compute_idempotency_key(
            self.target_id, self.semantic_comparison_id, self.behavior_revision, self.artifact_kind
        )
        if self.idempotency_key != expected:
            raise ValueError("idempotency key does not match the record identity")
        if self.target.target_id != self.target_id:
            raise ValueError("target ID does not match the target")
        if (self.state == "refused") != (self.refusal is not None):
            raise ValueError("exactly refused records carry a refusal code")
        if self.state == "superseded" and self.superseded_by is None:
            raise ValueError("superseded records name their successor")
        if self.state == "published" and self.provider_object is None:
            raise ValueError("published records name their provider object")
        return self


class PublicationAttempt(ProgramModel):
    attempt_id: ProgramId
    idempotency_key: Annotated[str, StringConstraints(pattern=r"^pubk_[0-9a-f]{40}$")]
    operation: Literal["upsert_comment", "upsert_report", "mark_superseded", "lookup"]
    status: Literal["started", "succeeded", "failed"]
    error_category: ErrorCategory | None = None


__all__ = [
    "ARTIFACT_KINDS",
    "MAX_PAYLOAD_BODY_CHARS",
    "PROTECTED_SCOPE_STATEMENT",
    "PUBLICATION_REFUSALS",
    "PUBLICATION_STATES",
    "ArtifactKind",
    "Conclusion",
    "ProviderObjectRef",
    "PublicationAttempt",
    "PublicationPayload",
    "PublicationRecord",
    "PublicationRefusal",
    "PublicationState",
    "PublicationTarget",
    "compute_idempotency_key",
]
