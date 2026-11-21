"""Composition of the verification kernel for the local API process.

The binding is the only place that knows about Podman, the image lock, the protected
resource root, and the artifact root. Flows receive ``VerificationDependencies`` built
from it per run and never import execution code. In shadow and blocking modes the
production configuration refuses to start when rootless Podman, the pinned image, or the
protected profile/policy fail preflight; demo mode never executes and instead records
explicit infrastructure-error or policy-denied evidence.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from speccircuit_adapters import (
    EnvironmentRunExecutor,
    LocalArtifactRoot,
    PodmanExecutionEnvironment,
    ReportBounds,
    SQLiteVerificationStore,
    load_image_lock,
    normalize_command_reports,
)
from speccircuit_core.execution import (
    ArtifactStore,
    EnvironmentSpec,
    ExecutionInfrastructureError,
    ResourceLimits,
    RevisionArtifactProvider,
    RunExecutor,
)
from speccircuit_pr_review import VerificationDependencies, VerificationRollout
from speccircuit_verification import (
    ProtectedRegistry,
    ProtectedResourceError,
    VerificationPolicy,
    VerificationProfile,
)

from .config import Settings


class VerificationStartupError(RuntimeError):
    """Check-executing rollout was configured but the sandbox preflight failed."""

    def __init__(self, failure_code: str) -> None:
        super().__init__(
            f"verification preflight failed: {failure_code}. SPECCIRCUIT_VERIFICATION_MODE is "
            "shadow or blocking, which needs rootless Podman and a pinned verification "
            "image. To run without them: SPECCIRCUIT_VERIFICATION_MODE=disabled (no verification) "
            "or SPECCIRCUIT_VERIFICATION_REQUIRE_SANDBOX=false (records explicit "
            "infrastructure-error evidence; no gate can pass). See docs/running.md "
            "and containers/verification/README.md."
        )
        self.failure_code = failure_code


@dataclass(frozen=True, slots=True)
class VerificationBinding:
    """Process-wide verification composition; per-run dependencies derive from it."""

    registry: ProtectedRegistry
    rollout: VerificationRollout
    profile: VerificationProfile
    policy: VerificationPolicy
    environment: EnvironmentSpec
    limits: ResourceLimits
    artifact_root: Path
    executor: RunExecutor | None
    executor_failure_code: str | None
    preflight: dict[str, object]
    report_bounds: ReportBounds
    reconcile_orphans: Callable[[], tuple[str, ...]] | None = None

    @property
    def ready(self) -> bool:
        return self.rollout.mode == "disabled" or self.executor is not None

    @property
    def unavailability_reason(self) -> str | None:
        if self.ready:
            return None
        return f"Verification sandbox unavailable: {self.executor_failure_code}."

    def dependencies(
        self,
        run_id: str,
        *,
        store: SQLiteVerificationStore,
        revision_provider: RevisionArtifactProvider,
    ) -> VerificationDependencies:
        bounds = self.report_bounds
        root = self.artifact_root

        def artifacts_for_run(selected_run_id: str) -> ArtifactStore:
            return LocalArtifactRoot(root, run_id=selected_run_id)

        def normalizer(check, command, artifacts):
            return normalize_command_reports(check, command, artifacts, bounds=bounds)

        return VerificationDependencies(
            registry=self.registry,
            rollout=self.rollout,
            store=store,
            artifacts_for_run=artifacts_for_run,
            revision_provider=revision_provider,
            report_normalizer=normalizer,
            executor=self.executor,
            environment=self.environment,
            limits=self.limits,
        )


def _tightened_limits(profile: VerificationProfile, overrides: dict[str, int]) -> ResourceLimits:
    values = profile.limits.model_dump()
    for key, item in overrides.items():
        if item > values[key]:
            raise VerificationStartupError(f"limit_override_exceeds_profile_{key}")
        values[key] = item
    return ResourceLimits(**values)


def build_verification_binding(
    settings: Settings,
    *,
    environment_factory: Callable[[Settings, str], object] | None = None,
) -> VerificationBinding:
    """Resolve protected resources and the sandbox for the configured rollout.

    ``environment_factory`` exists for tests that supply a fake ``ExecutionEnvironment``;
    production always uses rootless Podman.
    """

    try:
        registry = (
            ProtectedRegistry.from_root(settings.verification_protected_root)
            if settings.verification_protected_root is not None
            else ProtectedRegistry.installed()
        )
        profile = registry.profile(
            settings.verification_profile_id, settings.verification_profile_version
        )
        policy = registry.policy(
            settings.verification_policy_id, settings.verification_policy_version
        )
    except ProtectedResourceError as error:
        raise VerificationStartupError(f"protected_resource_{_code(error)}") from error
    rollout = VerificationRollout(
        mode=settings.verification_mode,
        blocking_repositories=settings.verification_blocking_repositories,
        profile_id=profile.profile_id,
        profile_version=profile.version,
        policy_id=policy.policy_id,
        policy_version=policy.version,
        deadline_seconds=settings.verification_deadline_seconds,
    )
    limits = _tightened_limits(profile, settings.verification_limit_override_values())
    bounds = ReportBounds(max_report_bytes=settings.verification_report_max_bytes)
    executor: RunExecutor | None = None
    failure_code: str | None = None
    preflight: dict[str, object] = {"mode": rollout.mode}
    reconcile: Callable[[], tuple[str, ...]] | None = None
    if rollout.mode != "disabled":
        try:
            if environment_factory is not None:
                environment = environment_factory(settings, profile.environment.image_digest)
                preflight["adapter"] = "injected"
            else:
                lock = load_image_lock(settings.verification_image_lock_path)
                digest = lock.require_pinned()
                if digest != profile.environment.image_digest:
                    raise ExecutionInfrastructureError("image_digest_profile_mismatch")
                environment = PodmanExecutionEnvironment(
                    podman_executable=settings.verification_podman_executable,
                    image_digest=digest,
                    workspace_root=settings.verification_workspace_root,
                    image_reference=lock.image_reference,
                    dependency_root=settings.verification_dependency_root,
                )
                result = environment.preflight()
                preflight.update(result.model_dump(mode="json"))
                reconcile = environment.reconcile_orphans
            executor = EnvironmentRunExecutor(environment)
        except ExecutionInfrastructureError as error:
            failure_code = error.failure_code
        except (OSError, ValueError) as error:
            failure_code = f"preflight_{_code(error)}"
        if executor is None:
            preflight["failure_code"] = failure_code
            if settings.verification_require_sandbox and not settings.demo_mode:
                raise VerificationStartupError(failure_code or "unknown")
    return VerificationBinding(
        registry=registry,
        rollout=rollout,
        profile=profile,
        policy=policy,
        environment=profile.environment,
        limits=limits,
        artifact_root=settings.verification_artifact_root,
        executor=executor,
        executor_failure_code=failure_code,
        preflight=preflight,
        report_bounds=bounds,
        reconcile_orphans=reconcile,
    )


def _code(error: BaseException) -> str:
    text = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in str(error))[:96]
    return text.strip("_") or type(error).__name__


def with_rollout(binding: VerificationBinding, rollout: VerificationRollout) -> VerificationBinding:
    """Atomic rollback helper: change mode only; evidence and history stay untouched."""

    return replace(binding, rollout=rollout)


__all__ = [
    "VerificationBinding",
    "VerificationStartupError",
    "build_verification_binding",
    "with_rollout",
]
