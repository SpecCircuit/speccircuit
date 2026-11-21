"""Shared immutable execution and artifact contracts.

These value types are the only execution vocabulary shared by the verification kernel,
the isolation adapters, and the application. They deliberately know nothing about VCS
providers, pull requests, DRAKON, Podman, SQLite, or any product flow. Every model is
frozen, rejects unknown fields, and canonicalizes to deterministic JSON so identities can
be digested without an adapter in the loop. No interface here accepts a shell string or an
untyped environment map: commands are argument vectors generated from protected templates.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel

EXECUTION_SCHEMA_VERSION = 1

MAX_COMMANDS_PER_RUN = 64
MAX_ARGV_LENGTH = 256
MAX_ARGUMENT_LENGTH = 4_096
MAX_REPORTS_PER_COMMAND = 16

Identifier = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"),
]
Label = Annotated[str, StringConstraints(min_length=1, max_length=500)]
Sha256Hex = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
ImageDigest = Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")]
GitObjectId = Annotated[
    str,
    StringConstraints(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$"),
]
MediaType = Annotated[
    str,
    StringConstraints(
        pattern=r"^[a-z0-9][a-z0-9!#$&^_.+-]{0,126}/[a-z0-9][a-z0-9!#$&^_.+-]{0,126}$"
    ),
]
Argument = Annotated[str, StringConstraints(min_length=1, max_length=MAX_ARGUMENT_LENGTH)]
RelativePath = Annotated[str, StringConstraints(min_length=1, max_length=1_024)]

ArtifactClassification = Literal[
    "revision_archive",
    "command_stdout",
    "command_stderr",
    "report",
    "derived_evidence",
]
NetworkMode = Literal["none"]
ReportKind = Literal["junit_xml", "json"]
ReportState = Literal["present", "missing", "oversized", "truncated", "unreadable"]
CommandStatus = Literal[
    "exited",
    "signaled",
    "timed_out",
    "limit_exceeded",
    "not_started",
]
LimitKind = Literal[
    "wall_time",
    "cpu",
    "memory",
    "pids",
    "writable",
    "output",
    "artifacts",
]
ExecutionStatus = Literal["completed", "cancelled", "infrastructure_error"]

_SHELL_BASENAMES = frozenset(
    {
        "sh",
        "bash",
        "dash",
        "zsh",
        "ksh",
        "csh",
        "tcsh",
        "fish",
        "busybox",
        "cmd",
        "cmd.exe",
        "powershell",
        "powershell.exe",
        "pwsh",
        "pwsh.exe",
    }
)


def _normalize_input(value: Any) -> Any:
    if isinstance(value, str):
        return unicodedata.normalize("NFC", value)
    if isinstance(value, dict):
        return {key: _normalize_input(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_normalize_input(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_normalize_input(item) for item in value)
    return value


def validate_relative_posix_path(value: str) -> str:
    """Reject absolute, parent, dot, backslash, drive, and unnormalized paths."""

    if "\x00" in value:
        raise ValueError("path must not contain NUL")
    if "\\" in value or value.startswith("/") or re.match(r"^[A-Za-z]:", value):
        raise ValueError("path must be a workspace-relative POSIX path")
    path = PurePosixPath(value)
    if value in {".", ".."} or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError("path must not contain empty, dot, or parent segments")
    if str(path) != value:
        raise ValueError("path must already be normalized")
    return value


def require_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    return value.astimezone(UTC)


class ContractModel(BaseModel):
    """Frozen, extra-forbidding, NFC-normalizing base for execution contracts."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        allow_inf_nan=False,
        frozen=True,
        extra="forbid",
        populate_by_name=True,
        revalidate_instances="always",
    )

    @model_validator(mode="before")
    @classmethod
    def normalize_input(cls, value: Any) -> Any:
        return _normalize_input(value)


class ArtifactRef(ContractModel):
    """Content-addressed reference to protected bytes; never a filesystem path."""

    digest: Sha256Hex
    size_bytes: int = Field(ge=0, strict=True)
    media_type: MediaType
    classification: ArtifactClassification
    storage_id: Identifier


class SourceRevision(ContractModel):
    """Repository identity plus the immutable revisions a verification is bound to."""

    repository: Label
    base_sha: GitObjectId
    head_sha: GitObjectId
    revision_artifact: ArtifactRef | None = None

    @model_validator(mode="after")
    def validate_revisions(self) -> SourceRevision:
        if self.base_sha == self.head_sha:
            raise ValueError("baseSha and headSha must be distinct")
        if (
            self.revision_artifact is not None
            and self.revision_artifact.classification != "revision_archive"
        ):
            raise ValueError("revisionArtifact must be classified as revision_archive")
        return self


class ResourceLimits(ContractModel):
    """Hard bounds an execution environment must enforce for one attempt."""

    wall_time_seconds: int = Field(ge=1, le=3_600, strict=True)
    cpu_seconds: int = Field(ge=1, le=7_200, strict=True)
    memory_bytes: int = Field(ge=64 * 1024 * 1024, le=16 * 1024**3, strict=True)
    max_pids: int = Field(ge=1, le=4_096, strict=True)
    writable_bytes: int = Field(ge=1024 * 1024, le=20 * 1024**3, strict=True)
    output_bytes: int = Field(ge=1_024, le=64 * 1024 * 1024, strict=True)
    max_artifact_count: int = Field(ge=0, le=1_000, strict=True)
    max_artifact_bytes: int = Field(ge=0, le=1024**3, strict=True)


class EnvironmentSpec(ContractModel):
    """Requested isolation environment; the image is pinned by digest, never a tag."""

    adapter: Identifier
    platform: Identifier
    image_digest: ImageDigest
    toolchain_version: Label
    network_mode: NetworkMode = "none"

    def identity(self) -> EnvironmentIdentity:
        from .canonical import compute_digest

        return EnvironmentIdentity(
            adapter=self.adapter,
            platform=self.platform,
            image_digest=self.image_digest,
            toolchain_version=self.toolchain_version,
            network_mode=self.network_mode,
            digest=compute_digest(self),
        )


class EnvironmentIdentity(ContractModel):
    """Digest-bearing record of the environment an attempt actually ran in."""

    adapter: Identifier
    platform: Identifier
    image_digest: ImageDigest
    toolchain_version: Label
    network_mode: NetworkMode = "none"
    digest: Sha256Hex

    @model_validator(mode="after")
    def validate_digest(self) -> EnvironmentIdentity:
        from .canonical import compute_digest

        expected = compute_digest(self.spec())
        if self.digest != expected:
            raise ValueError("environment identity digest does not match its fields")
        return self

    def spec(self) -> EnvironmentSpec:
        return EnvironmentSpec(
            adapter=self.adapter,
            platform=self.platform,
            image_digest=self.image_digest,
            toolchain_version=self.toolchain_version,
            network_mode=self.network_mode,
        )


class ExpectedReport(ContractModel):
    """A machine-readable report a command is expected to write inside the workspace."""

    kind: ReportKind
    path: RelativePath
    required: bool = True

    @field_validator("path")
    @classmethod
    def validate_path(cls, value: str) -> str:
        return validate_relative_posix_path(value)


class ApprovedCommand(ContractModel):
    """An argument vector generated from a protected template; never a shell string."""

    template_id: Identifier
    template_version: int = Field(ge=1, strict=True)
    argv: tuple[Argument, ...] = Field(min_length=1, max_length=MAX_ARGV_LENGTH)
    working_directory: RelativePath | None = None
    timeout_seconds: int | None = Field(default=None, ge=1, le=3_600, strict=True)
    expected_reports: tuple[ExpectedReport, ...] = Field(
        default_factory=tuple, max_length=MAX_REPORTS_PER_COMMAND
    )

    @field_validator("argv")
    @classmethod
    def validate_argv(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for argument in value:
            if "\x00" in argument:
                raise ValueError("arguments must not contain NUL")
        executable = value[0]
        if executable.startswith("-"):
            raise ValueError("executable must not be an option")
        basename = PurePosixPath(executable).name.casefold()
        if basename in _SHELL_BASENAMES:
            raise ValueError("shell interpreters are not approved executables")
        return value

    @field_validator("working_directory")
    @classmethod
    def validate_working_directory(cls, value: str | None) -> str | None:
        return None if value is None else validate_relative_posix_path(value)

    @model_validator(mode="after")
    def validate_reports(self) -> ApprovedCommand:
        paths = [report.path for report in self.expected_reports]
        if len(paths) != len(set(paths)):
            raise ValueError("expected report paths must be unique")
        return self


class RunSpec(ContractModel):
    """Immutable, fully identified description of one bounded verification execution."""

    schema_version: Literal[EXECUTION_SCHEMA_VERSION] = EXECUTION_SCHEMA_VERSION
    request_id: Identifier
    profile_id: Identifier
    profile_version: int = Field(ge=1, strict=True)
    policy_digest: Sha256Hex
    source: SourceRevision
    environment: EnvironmentSpec
    limits: ResourceLimits
    deadline: datetime
    commands: tuple[ApprovedCommand, ...] = Field(min_length=1, max_length=MAX_COMMANDS_PER_RUN)

    @field_validator("schema_version", mode="before")
    @classmethod
    def validate_schema_version_is_integer(cls, value: Any) -> Any:
        if type(value) is not int:
            raise ValueError("schemaVersion must be an integer")
        return value

    @field_validator("deadline")
    @classmethod
    def validate_deadline(cls, value: datetime) -> datetime:
        return require_utc(value)

    @model_validator(mode="after")
    def validate_execution_inputs(self) -> RunSpec:
        if self.source.revision_artifact is None:
            raise ValueError("a run spec requires a materialized revision artifact")
        for command in self.commands:
            if (
                command.timeout_seconds is not None
                and command.timeout_seconds > self.limits.wall_time_seconds
            ):
                raise ValueError("command timeout cannot exceed the wall-time limit")
        return self

    def digest(self) -> str:
        from .canonical import compute_digest

        return compute_digest(self)


class ExecutionAttempt(ContractModel):
    """Stable identity for one execution of a run spec in one fresh workspace."""

    attempt_id: Identifier
    request_id: Identifier
    run_spec_digest: Sha256Hex
    attempt_number: int = Field(ge=1, strict=True)
    environment: EnvironmentIdentity
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def validate_created_at(cls, value: datetime) -> datetime:
        return require_utc(value)


class ReportArtifact(ContractModel):
    """Whether an expected report was produced and, if retained, where its bytes are."""

    kind: ReportKind
    path: RelativePath
    state: ReportState
    artifact: ArtifactRef | None = None

    @field_validator("path")
    @classmethod
    def validate_path(cls, value: str) -> str:
        return validate_relative_posix_path(value)

    @model_validator(mode="after")
    def validate_presence(self) -> ReportArtifact:
        if self.state in {"present", "truncated"} and self.artifact is None:
            raise ValueError(f"{self.state} report requires an artifact reference")
        if self.state in {"missing", "oversized", "unreadable"} and self.artifact is not None:
            raise ValueError(f"{self.state} report cannot carry an artifact reference")
        if self.artifact is not None and self.artifact.classification != "report":
            raise ValueError("report artifact must be classified as report")
        return self


class CommandResult(ContractModel):
    """Bounded, non-interpreted outcome of one approved command."""

    command_index: int = Field(ge=0, strict=True)
    template_id: Identifier
    template_version: int = Field(ge=1, strict=True)
    status: CommandStatus
    exit_code: int | None = Field(default=None, strict=True)
    signal: int | None = Field(default=None, ge=1, strict=True)
    duration_ms: int = Field(ge=0, strict=True)
    limit_exceeded: LimitKind | None = None
    stdout: ArtifactRef | None = None
    stderr: ArtifactRef | None = None
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    reports: tuple[ReportArtifact, ...] = Field(default_factory=tuple)

    @model_validator(mode="after")
    def validate_status_fields(self) -> CommandResult:
        if self.status == "exited" and self.exit_code is None:
            raise ValueError("exited commands require an exit code")
        if self.status == "signaled" and self.signal is None:
            raise ValueError("signaled commands require a signal number")
        if self.status == "limit_exceeded" and self.limit_exceeded is None:
            raise ValueError("limit_exceeded commands must name the limit")
        if self.status == "timed_out" and self.limit_exceeded not in {None, "wall_time"}:
            raise ValueError("timed_out commands can only exceed the wall-time limit")
        if self.status == "not_started" and (
            self.exit_code is not None or self.stdout is not None or self.stderr is not None
        ):
            raise ValueError("not_started commands cannot carry results")
        if self.stdout is not None and self.stdout.classification != "command_stdout":
            raise ValueError("stdout artifact must be classified as command_stdout")
        if self.stderr is not None and self.stderr.classification != "command_stderr":
            raise ValueError("stderr artifact must be classified as command_stderr")
        paths = [report.path for report in self.reports]
        if len(paths) != len(set(paths)):
            raise ValueError("report paths must be unique")
        return self


class ExecutionResult(ContractModel):
    """Attempt-scoped execution outcome; carries no policy, assessment, or gate meaning."""

    attempt_id: Identifier
    run_spec_digest: Sha256Hex
    status: ExecutionStatus
    commands: tuple[CommandResult, ...] = Field(default_factory=tuple)
    started_at: datetime
    finished_at: datetime
    cancellation_requested: bool = False
    workspace_destroyed: bool
    failure_code: Identifier | None = None

    @field_validator("started_at", "finished_at")
    @classmethod
    def validate_timestamps(cls, value: datetime) -> datetime:
        return require_utc(value)

    @model_validator(mode="after")
    def validate_result(self) -> ExecutionResult:
        if self.finished_at < self.started_at:
            raise ValueError("finishedAt must not precede startedAt")
        if self.status == "infrastructure_error" and self.failure_code is None:
            raise ValueError("infrastructure errors must carry a failure code")
        if self.status == "cancelled" and not self.cancellation_requested:
            raise ValueError("cancelled results must record the cancellation request")
        indexes = [command.command_index for command in self.commands]
        if indexes != sorted(indexes) or len(indexes) != len(set(indexes)):
            raise ValueError("command results must be ordered and unique by index")
        return self


class WorkspaceHandle(ContractModel):
    """Opaque handle to one disposable workspace created for one attempt."""

    attempt_id: Identifier
    workspace_id: Identifier


__all__ = [
    "EXECUTION_SCHEMA_VERSION",
    "MAX_ARGUMENT_LENGTH",
    "MAX_ARGV_LENGTH",
    "MAX_COMMANDS_PER_RUN",
    "MAX_REPORTS_PER_COMMAND",
    "ApprovedCommand",
    "Argument",
    "ArtifactClassification",
    "ArtifactRef",
    "CommandResult",
    "CommandStatus",
    "ContractModel",
    "EnvironmentIdentity",
    "EnvironmentSpec",
    "ExecutionAttempt",
    "ExecutionResult",
    "ExecutionStatus",
    "ExpectedReport",
    "GitObjectId",
    "Identifier",
    "ImageDigest",
    "Label",
    "LimitKind",
    "MediaType",
    "NetworkMode",
    "RelativePath",
    "ReportArtifact",
    "ReportKind",
    "ReportState",
    "ResourceLimits",
    "RunSpec",
    "Sha256Hex",
    "SourceRevision",
    "WorkspaceHandle",
    "require_utc",
    "validate_relative_posix_path",
]
