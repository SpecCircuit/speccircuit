"""Execution, artifact, and revision-materialization protocols.

Adapters implement these; the verification kernel and the application only call them.
The protocols carry no policy: which commands run, what their output means, and whether
a protected requirement is satisfied are decided elsewhere from the returned records.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from .models import (
    ApprovedCommand,
    ArtifactClassification,
    ArtifactRef,
    CommandResult,
    ExecutionAttempt,
    ExecutionResult,
    ResourceLimits,
    RunSpec,
    SourceRevision,
    WorkspaceHandle,
)


class ArtifactIntegrityError(RuntimeError):
    """Stored artifact bytes do not match their content-addressed reference."""


class ExecutionCancelled(RuntimeError):
    """An attempt was cancelled through its stable attempt identity."""


class ExecutionInfrastructureError(RuntimeError):
    """The environment could not run or destroy an attempt; never a check verdict."""

    def __init__(self, failure_code: str, message: str | None = None) -> None:
        super().__init__(message or failure_code)
        self.failure_code = failure_code


class RevisionMaterializationError(RuntimeError):
    """A revision could not be materialized; an infrastructure outcome, never a verdict."""


class RevisionUnsupportedError(RevisionMaterializationError):
    """The provider or repository shape is explicitly unsupported; never a pass."""


@runtime_checkable
class ArtifactSink(Protocol):
    """Write-once, content-addressed storage for bounded evidence bytes."""

    def store(
        self,
        content: bytes,
        *,
        media_type: str,
        classification: ArtifactClassification,
    ) -> ArtifactRef: ...


@runtime_checkable
class ArtifactStore(ArtifactSink, Protocol):
    """Read side of artifact storage; every read verifies the digest."""

    def read(self, ref: ArtifactRef) -> bytes: ...

    def exists(self, ref: ArtifactRef) -> bool: ...


@runtime_checkable
class ExecutionEnvironment(Protocol):
    """Lifecycle of one disposable workspace: create, materialize, run, cancel, destroy."""

    def create(self, attempt: ExecutionAttempt, spec: RunSpec) -> WorkspaceHandle: ...

    def materialize(
        self,
        workspace: WorkspaceHandle,
        revision: SourceRevision,
        artifacts: ArtifactStore,
    ) -> None: ...

    def run(
        self,
        workspace: WorkspaceHandle,
        command: ApprovedCommand,
        *,
        command_index: int,
        limits: ResourceLimits,
        artifacts: ArtifactSink,
    ) -> CommandResult: ...

    def cancel(self, attempt_id: str) -> bool: ...

    def destroy(self, workspace: WorkspaceHandle) -> bool: ...


@runtime_checkable
class RunExecutor(Protocol):
    """Execute one validated spec for one attempt; owns no policy or control-plane state."""

    def execute(
        self,
        spec: RunSpec,
        attempt: ExecutionAttempt,
        artifacts: ArtifactStore,
    ) -> ExecutionResult: ...

    def cancel(self, attempt_id: str) -> bool: ...


@runtime_checkable
class RevisionArtifactProvider(Protocol):
    """Materialize a complete immutable head revision as an opaque archive artifact."""

    def materialize_revision(
        self,
        source: SourceRevision,
        artifacts: ArtifactSink,
    ) -> SourceRevision: ...


__all__ = [
    "ArtifactIntegrityError",
    "ArtifactSink",
    "ArtifactStore",
    "ExecutionCancelled",
    "ExecutionEnvironment",
    "ExecutionInfrastructureError",
    "RevisionArtifactProvider",
    "RevisionMaterializationError",
    "RevisionUnsupportedError",
    "RunExecutor",
]
