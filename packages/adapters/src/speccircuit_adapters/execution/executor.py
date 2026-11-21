"""Adapter-neutral ``RunExecutor`` that drives one ``ExecutionEnvironment`` lifecycle.

The driver owns no policy. It creates a fresh workspace for the attempt, materializes the
immutable revision, runs the approved argument vectors in order, and always destroys the
workspace. Cancellation, infrastructure failure, and unexpected errors are reported as
distinct ``ExecutionResult`` states and never as command success or failure.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import UTC, datetime

from speccircuit_core.execution import (
    ArtifactStore,
    CommandResult,
    ExecutionAttempt,
    ExecutionCancelled,
    ExecutionEnvironment,
    ExecutionInfrastructureError,
    ExecutionResult,
    RunSpec,
    WorkspaceHandle,
)

UNEXPECTED_FAILURE_CODE = "executor_unexpected_error"
DEADLINE_FAILURE_CODE = "deadline_exceeded"
DESTROY_FAILURE_CODE = "workspace_destroy_failed"


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _not_started(spec: RunSpec, index: int) -> CommandResult:
    command = spec.commands[index]
    return CommandResult(
        command_index=index,
        template_id=command.template_id,
        template_version=command.template_version,
        status="not_started",
        duration_ms=0,
    )


class EnvironmentRunExecutor:
    """Execute one validated ``RunSpec`` per attempt through an ``ExecutionEnvironment``."""

    def __init__(
        self,
        environment: ExecutionEnvironment,
        *,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._environment = environment
        self._clock = clock
        self._lock = threading.Lock()
        self._cancelled: set[str] = set()
        self._active: dict[str, WorkspaceHandle] = {}

    def cancel(self, attempt_id: str) -> bool:
        """Record cancellation intent, then ask the environment to end the attempt."""

        if not isinstance(attempt_id, str) or not attempt_id:
            raise ValueError("attempt_id must be a non-empty string")
        with self._lock:
            self._cancelled.add(attempt_id)
        try:
            return bool(self._environment.cancel(attempt_id))
        except ExecutionInfrastructureError:
            return False

    def is_cancelled(self, attempt_id: str) -> bool:
        with self._lock:
            return attempt_id in self._cancelled

    def execute(
        self,
        spec: RunSpec,
        attempt: ExecutionAttempt,
        artifacts: ArtifactStore,
    ) -> ExecutionResult:
        spec = RunSpec.model_validate(spec)
        attempt = ExecutionAttempt.model_validate(attempt)
        if attempt.run_spec_digest != spec.digest():
            raise ValueError("attempt does not belong to the run spec")
        started_at = self._clock()
        attempt_id = attempt.attempt_id
        if self.is_cancelled(attempt_id):
            return ExecutionResult(
                attempt_id=attempt_id,
                run_spec_digest=attempt.run_spec_digest,
                status="cancelled",
                commands=tuple(_not_started(spec, index) for index in range(len(spec.commands))),
                started_at=started_at,
                finished_at=self._clock(),
                cancellation_requested=True,
                workspace_destroyed=True,
            )

        workspace: WorkspaceHandle | None = None
        commands: list[CommandResult] = []
        status = "completed"
        failure_code: str | None = None
        try:
            workspace = self._environment.create(attempt, spec)
            with self._lock:
                self._active[attempt_id] = workspace
            self._environment.materialize(workspace, spec.source, artifacts)
            for index, command in enumerate(spec.commands):
                if self.is_cancelled(attempt_id):
                    raise ExecutionCancelled(attempt_id)
                if self._clock() >= spec.deadline:
                    failure_code = DEADLINE_FAILURE_CODE
                    break
                commands.append(
                    self._environment.run(
                        workspace,
                        command,
                        command_index=index,
                        limits=spec.limits,
                        artifacts=artifacts,
                    )
                )
        except ExecutionCancelled:
            status = "cancelled"
        except ExecutionInfrastructureError as error:
            status = "infrastructure_error"
            failure_code = error.failure_code
        except Exception:
            status = "infrastructure_error"
            failure_code = UNEXPECTED_FAILURE_CODE
        finally:
            destroyed = True
            if workspace is not None:
                try:
                    destroyed = bool(self._environment.destroy(workspace))
                except Exception:
                    destroyed = False
                with self._lock:
                    self._active.pop(attempt_id, None)
            if not destroyed and failure_code is None:
                failure_code = DESTROY_FAILURE_CODE
            if not destroyed and status == "completed":
                status = "infrastructure_error"

        results = tuple(
            commands[index] if index < len(commands) else _not_started(spec, index)
            for index in range(len(spec.commands))
        )
        cancellation_requested = status == "cancelled" or self.is_cancelled(attempt_id)
        return ExecutionResult(
            attempt_id=attempt_id,
            run_spec_digest=attempt.run_spec_digest,
            status=status,
            commands=results,
            started_at=started_at,
            finished_at=self._clock(),
            cancellation_requested=cancellation_requested,
            workspace_destroyed=destroyed,
            failure_code=failure_code,
        )


__all__ = [
    "DEADLINE_FAILURE_CODE",
    "DESTROY_FAILURE_CODE",
    "UNEXPECTED_FAILURE_CODE",
    "EnvironmentRunExecutor",
]
