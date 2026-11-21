"""In-memory execution fakes used only by tests.

These live outside every product package on purpose: an ``AppContainer`` cannot select
them, and the architecture tests prove no package imports ``tests``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime

from speccircuit_core.execution import (
    ApprovedCommand,
    ArtifactClassification,
    ArtifactIntegrityError,
    ArtifactRef,
    CommandResult,
    ExecutionAttempt,
    ExecutionCancelled,
    ExecutionInfrastructureError,
    ExecutionResult,
    ResourceLimits,
    RunSpec,
    SourceRevision,
    WorkspaceHandle,
    content_digest,
)


class InMemoryArtifactStore:
    """Content-addressed dictionary store that verifies digests on read."""

    def __init__(self) -> None:
        self._blobs: dict[str, bytes] = {}
        self.refs: list[ArtifactRef] = []

    def store(
        self,
        content: bytes,
        *,
        media_type: str,
        classification: ArtifactClassification,
    ) -> ArtifactRef:
        digest = content_digest(content)
        self._blobs[digest] = bytes(content)
        ref = ArtifactRef(
            digest=digest,
            size_bytes=len(content),
            media_type=media_type,
            classification=classification,
            storage_id=f"mem-{digest[:24]}",
        )
        self.refs.append(ref)
        return ref

    def read(self, ref: ArtifactRef) -> bytes:
        content = self._blobs.get(ref.digest)
        if content is None:
            raise ArtifactIntegrityError("artifact is missing")
        if content_digest(content) != ref.digest or len(content) != ref.size_bytes:
            raise ArtifactIntegrityError("artifact digest mismatch")
        return content

    def exists(self, ref: ArtifactRef) -> bool:
        return ref.digest in self._blobs

    def tamper(self, ref: ArtifactRef, content: bytes) -> None:
        self._blobs[ref.digest] = content


ScriptedCommand = Callable[[ApprovedCommand, int], CommandResult]


class FakeExecutionEnvironment:
    """Scripted environment that records lifecycle calls and honours cancellation."""

    def __init__(
        self,
        *,
        scripts: Mapping[str, ScriptedCommand] | None = None,
        default: ScriptedCommand | None = None,
        fail_on_create: str | None = None,
    ) -> None:
        self.scripts = dict(scripts or {})
        self.default = default
        self.fail_on_create = fail_on_create
        self.calls: list[tuple[str, str]] = []
        self.cancelled: set[str] = set()
        self.live_workspaces: set[str] = set()
        self.destroyed_workspaces: list[str] = []
        self._counter = 0

    def create(self, attempt: ExecutionAttempt, spec: RunSpec) -> WorkspaceHandle:
        self.calls.append(("create", attempt.attempt_id))
        if self.fail_on_create is not None:
            raise ExecutionInfrastructureError(self.fail_on_create)
        self._counter += 1
        handle = WorkspaceHandle(
            attempt_id=attempt.attempt_id,
            workspace_id=f"ws-{self._counter}",
        )
        self.live_workspaces.add(handle.workspace_id)
        return handle

    def materialize(
        self,
        workspace: WorkspaceHandle,
        revision: SourceRevision,
        artifacts,
    ) -> None:
        self.calls.append(("materialize", workspace.workspace_id))
        if revision.revision_artifact is None:
            raise ExecutionInfrastructureError("revision_artifact_missing")
        artifacts.read(revision.revision_artifact)

    def run(
        self,
        workspace: WorkspaceHandle,
        command: ApprovedCommand,
        *,
        command_index: int,
        limits: ResourceLimits,
        artifacts,
    ) -> CommandResult:
        self.calls.append(("run", f"{workspace.workspace_id}:{command_index}"))
        if workspace.attempt_id in self.cancelled:
            raise ExecutionCancelled(workspace.attempt_id)
        script = self.scripts.get(command.template_id, self.default)
        if script is None:
            stdout = artifacts.store(b"", media_type="text/plain", classification="command_stdout")
            return CommandResult(
                command_index=command_index,
                template_id=command.template_id,
                template_version=command.template_version,
                status="exited",
                exit_code=0,
                duration_ms=1,
                stdout=stdout,
            )
        return script(command, command_index)

    def cancel(self, attempt_id: str) -> bool:
        self.calls.append(("cancel", attempt_id))
        self.cancelled.add(attempt_id)
        return True

    def destroy(self, workspace: WorkspaceHandle) -> bool:
        self.calls.append(("destroy", workspace.workspace_id))
        self.live_workspaces.discard(workspace.workspace_id)
        self.destroyed_workspaces.append(workspace.workspace_id)
        return True


class FakeRunExecutor:
    """Executor that returns a scripted ``ExecutionResult`` per attempt."""

    def __init__(
        self,
        result_factory: Callable[[RunSpec, ExecutionAttempt], ExecutionResult] | None = None,
    ) -> None:
        self.result_factory = result_factory
        self.executed: list[ExecutionAttempt] = []
        self.cancelled: list[str] = []

    def execute(
        self,
        spec: RunSpec,
        attempt: ExecutionAttempt,
        artifacts,
    ) -> ExecutionResult:
        self.executed.append(attempt)
        if self.result_factory is not None:
            return self.result_factory(spec, attempt)
        now = datetime.now(UTC)
        return ExecutionResult(
            attempt_id=attempt.attempt_id,
            run_spec_digest=spec.digest(),
            status="completed",
            commands=(),
            started_at=now,
            finished_at=now,
            workspace_destroyed=True,
        )

    def cancel(self, attempt_id: str) -> bool:
        self.cancelled.append(attempt_id)
        return True


__all__ = [
    "FakeExecutionEnvironment",
    "FakeRunExecutor",
    "InMemoryArtifactStore",
]
