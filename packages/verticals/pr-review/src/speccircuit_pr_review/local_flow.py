"""Read-only local Git behavior review over immutable revision objects.

Manifest ``local-behavior-review-speccircuit-v3``: resolve, capture, behavior comparison,
verification, reconciliation, publication (always skipped: a local review has no pull
request), complete. The verification stage uses exactly the same kernel, records, and
scoped gate semantics as PR review step 6; only its step number differs.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from uuid import uuid4

from pydantic import JsonValue

from speccircuit_core.behavior import compute_comparison_content_sha
from speccircuit_core.events import Event, EventStore, EventType
from speccircuit_core.flow import (
    FlowContext,
    FlowDefinition,
    FlowEngine,
    FlowResult,
    FlowStep,
    StepOutcome,
)
from speccircuit_core.models import OperationContext
from speccircuit_core.ports import RepositoryComparison

from .artifacts import PrReviewArtifactStore
from .behavior_analysis import BehaviorAnalyzer
from .behavior_pipeline import (
    build_behavior_comparison_from_snapshots_with_provenance,
    comparison_output,
)
from .config import PrReviewConfig
from .coverage import (
    CoverageSink,
    build_changed_scope,
    build_snapshot_coverage,
    coverage_summary,
    excluded_changed_paths,
)
from .diff_filter import filter_to_source_suffixes
from .flow import (
    BEHAVIOR_RERUN_KEY,
    BEHAVIOR_STEP_NAME,
    COMPLETE_STEP_NAME,
    VERIFICATION_RERUN_KEY,
    VERIFICATION_SKIPPED_REASON,
    VERIFICATION_STEP_NAME,
    LegacyManifestError,
    verification_summary,
)
from .program_integration import (
    PUBLICATION_STEP_NAME,
    RECONCILIATION_STEP_NAME,
    ProgramIntegration,
    publication_stage,
    reconciliation_stage,
    recorded_seeding,
    safe_seeds,
)
from .sources import collect_comparison_source_snapshot
from .verification_stage import (
    ProtectedRequirementsNotSatisfied,
    VerificationDependencies,
    VerificationInput,
    VerificationStage,
    change_provenance_record,
)

LOCAL_FLOW_NAME = "local-behavior-review-speccircuit-v3"
LEGACY_LOCAL_FLOW_NAMES = frozenset(
    {"local-behavior-review-speccircuit-v2"}
)
RESOLVE_STEP_NAME = "Resolve immutable revisions"
CAPTURE_STEP_NAME = "Capture changed scope"
_LOCAL_SOURCE_SUFFIXES = frozenset({".js", ".jsx", ".ts", ".tsx"})


def legacy_local_flow_name(events: Sequence[Event]) -> str | None:
    for event in events:
        if str(event.type) in {EventType.RUN_ADMITTED, EventType.RUN_STARTED}:
            name = event.payload.get("flow_name")
            if isinstance(name, str) and name in LEGACY_LOCAL_FLOW_NAMES:
                return name
    return None


@dataclass(frozen=True, slots=True)
class LocalReviewDependencies:
    """Capabilities required by a local immutable behavior review."""

    repository: RepositoryComparison
    repository_label: str
    event_store: EventStore
    artifacts: PrReviewArtifactStore
    behavior_analyzer: BehaviorAnalyzer
    verification: VerificationDependencies | None = None
    coverage_sink: CoverageSink | None = None
    program: ProgramIntegration | None = None


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _operation_context(context: FlowContext, step: int) -> OperationContext:
    return OperationContext(
        run_id=context.run_id,
        actor="local-review",
        step=step,
        skill="behavior-analysis" if step == 3 else None,
    )


class LocalReviewOrchestrator:
    """Durable local comparison that never checks out or mutates repository state."""

    def __init__(
        self,
        dependencies: LocalReviewDependencies,
        config: PrReviewConfig | None = None,
    ) -> None:
        self.dependencies = dependencies
        self.config = config or PrReviewConfig()
        self.engine = FlowEngine(dependencies.event_store)
        self.definition = FlowDefinition(
            LOCAL_FLOW_NAME,
            (
                FlowStep(RESOLVE_STEP_NAME, self._resolve_revisions),
                FlowStep(CAPTURE_STEP_NAME, self._capture_changed_scope),
                FlowStep(BEHAVIOR_STEP_NAME, self._analyze_behavior),
                FlowStep(VERIFICATION_STEP_NAME, self._verify),
                FlowStep(RECONCILIATION_STEP_NAME, self._reconcile),
                FlowStep(PUBLICATION_STEP_NAME, self._publish),
                FlowStep(COMPLETE_STEP_NAME, self._complete),
            ),
        )
        self._verification_stage = (
            None
            if dependencies.verification is None
            else VerificationStage(dependencies.verification)
        )

    def _refuse_legacy(self, run_id: str) -> None:
        legacy = legacy_local_flow_name(list(self.dependencies.event_store.read(run_id)))
        if legacy is not None:
            raise LegacyManifestError(
                f"run {run_id} uses the retired manifest {legacy}; retry, re-run, and "
                f"recovery are only supported under {LOCAL_FLOW_NAME}"
            )

    @staticmethod
    def _inputs(
        repository_path: str,
        base_ref: str,
        head_ref: str,
        use_merge_base: bool,
    ) -> dict[str, JsonValue]:
        return {
            "review_kind": "local",
            "repository_path": repository_path,
            "base_ref": base_ref,
            "head_ref": head_ref,
            "use_merge_base": use_merge_base,
        }

    def start(
        self,
        repository_path: str,
        base_ref: str,
        head_ref: str,
        *,
        use_merge_base: bool = True,
        run_id: str | None = None,
    ) -> FlowResult:
        return self.engine.start(
            self.definition,
            self._inputs(repository_path, base_ref, head_ref, use_merge_base),
            run_id=run_id or str(uuid4()),
        )

    def start_admitted(
        self,
        repository_path: str,
        base_ref: str,
        head_ref: str,
        *,
        use_merge_base: bool,
        run_id: str,
    ) -> FlowResult:
        return self.engine.start_admitted(
            self.definition,
            self._inputs(repository_path, base_ref, head_ref, use_merge_base),
            run_id=run_id,
        )

    def begin_retry(self, run_id: str) -> int | None:
        self._refuse_legacy(run_id)
        return self.engine.begin_retry(run_id, definition=self.definition)

    def begin_recovery(self, run_id: str) -> str:
        self._refuse_legacy(run_id)
        return self.engine.begin_recovery(run_id, definition=self.definition)

    def continue_run(
        self, run_id: str, *, rerun_steps: tuple[int, ...] | None = None
    ) -> FlowResult:
        self._refuse_legacy(run_id)
        return self.engine.continue_run(
            self.definition, run_id, rerun_steps=rerun_steps
        )

    def step_number(self, name: str) -> int:
        for number, step in enumerate(self.definition.steps, start=1):
            if step.name == name:
                return number
        raise ValueError(f"unknown step: {name}")

    def begin_step_rerun(
        self,
        run_id: str,
        *,
        steps: tuple[str, ...],
        adjustments: dict[str, JsonValue] | None = None,
    ) -> tuple[int, ...]:
        self._refuse_legacy(run_id)
        return self.engine.begin_step_rerun(
            run_id,
            steps=tuple(self.step_number(name) for name in steps),
            definition=self.definition,
            adjustments=adjustments,
        )

    def _resolved(self, context: FlowContext) -> dict[str, JsonValue]:
        resolved = context.outputs.get(RESOLVE_STEP_NAME)
        if resolved is None:
            raise RuntimeError("resolved revision output is unavailable")
        return resolved

    def _resolve_revisions(self, context: FlowContext) -> dict[str, JsonValue]:
        base_ref = str(context.inputs["base_ref"])
        head_ref = str(context.inputs["head_ref"])
        requested_base_sha = self.dependencies.repository.resolve_ref(base_ref)
        head_sha = self.dependencies.repository.resolve_ref(head_ref)
        base_sha = (
            self.dependencies.repository.merge_base(requested_base_sha, head_sha)
            if bool(context.inputs["use_merge_base"])
            else requested_base_sha
        )
        if base_sha == head_sha:
            raise ValueError("effective base and head revisions must be distinct")
        return {
            "repository": self.dependencies.repository_label,
            "requested_base_sha": requested_base_sha,
            "base_sha": base_sha,
            "head_sha": head_sha,
            "use_merge_base": bool(context.inputs["use_merge_base"]),
        }

    def _capture_changed_scope(self, context: FlowContext) -> dict[str, JsonValue]:
        resolved = self._resolved(context)
        base_sha = str(resolved["base_sha"])
        head_sha = str(resolved["head_sha"])
        revision_diff = self.dependencies.repository.diff(base_sha, head_sha)
        filtered = filter_to_source_suffixes(revision_diff.diff, _LOCAL_SOURCE_SUFFIXES)
        diff = filtered.diff

        base_paths = self.dependencies.repository.list_files(base_sha)
        base_collection = collect_comparison_source_snapshot(
            self.dependencies.repository,
            diff,
            base_paths,
            base_sha,
            self.config.max_source_files,
            max_dependency_depth=self.config.max_dependency_depth,
            side="base",
        )
        head_paths = self.dependencies.repository.list_files(head_sha)
        head_collection = collect_comparison_source_snapshot(
            self.dependencies.repository,
            diff,
            head_paths,
            head_sha,
            self.config.max_source_files,
            max_dependency_depth=self.config.max_dependency_depth,
            side="head",
        )
        base_sources = base_collection.sources
        head_sources = head_collection.sources
        changed_scope = build_changed_scope(revision_diff.diff)
        coverage = {
            "base": build_snapshot_coverage(
                collections=(base_collection,),
                sources=base_sources,
                repository_paths=base_paths,
                excluded=excluded_changed_paths(revision_diff.diff, diff, "base"),
                changed_scope=changed_scope,
            ),
            "head": build_snapshot_coverage(
                collections=(head_collection,),
                sources=head_sources,
                repository_paths=head_paths,
                excluded=excluded_changed_paths(revision_diff.diff, diff, "head"),
                diff_text=diff.text,
                changed_scope=changed_scope,
            ),
        }
        self.dependencies.artifacts.save_diff(context.run_id, diff)
        self.dependencies.artifacts.save_revision_sources(
            context.run_id, "base", base_sha, base_sources
        )
        self.dependencies.artifacts.save_revision_sources(
            context.run_id, "head", head_sha, head_sources
        )
        self.dependencies.artifacts.save_sources(context.run_id, head_sources)
        if self.dependencies.coverage_sink is not None:
            for side in ("base", "head"):
                self.dependencies.coverage_sink(context.run_id, side, coverage[side])
        return {
            "base_sha": base_sha,
            "head_sha": head_sha,
            "changed_file_count": len(diff.files),
            "diff_sha256": _sha256(diff.text),
            "base_source_count": len(base_sources),
            "head_source_count": len(head_sources),
            "excluded_file_count": filtered.excluded_count,
            "excluded_by_suffix": filtered.excluded_by_suffix,
            "snapshot_coverage": {
                side: coverage_summary(coverage[side]) for side in ("base", "head")
            },
        }

    def _analyze_behavior(self, context: FlowContext) -> dict[str, JsonValue]:
        if context.adjustments.get(BEHAVIOR_RERUN_KEY):
            self.dependencies.artifacts.delete_behavior_comparison(context.run_id)
        comparison = self.dependencies.artifacts.load_behavior_comparison(context.run_id)
        if comparison is None:
            resolved = self._resolved(context)
            diff = self.dependencies.artifacts.load_diff(context.run_id)
            base_snapshot = self.dependencies.artifacts.load_revision_sources(
                context.run_id, "base"
            )
            head_snapshot = self.dependencies.artifacts.load_revision_sources(
                context.run_id, "head"
            )
            if diff is None or base_snapshot is None or head_snapshot is None:
                raise RuntimeError("local comparison snapshots are unavailable")
            built = build_behavior_comparison_from_snapshots_with_provenance(
                self.dependencies.behavior_analyzer,
                repository=str(resolved["repository"]),
                base_sha=base_snapshot.revision,
                head_sha=head_snapshot.revision,
                diff=diff,
                base_sources=base_snapshot.sources,
                head_sources=head_snapshot.sources,
                context=_operation_context(context, 3),
                max_candidates=self.config.max_behavior_candidates,
                seeds=safe_seeds(self.dependencies.program, context.run_id),
            )
            comparison = built.comparison
            self.dependencies.artifacts.save_behavior_comparison(context.run_id, comparison)
            if self.dependencies.verification is not None:
                for record in built.provenance:
                    self.dependencies.verification.store.save_change_provenance(
                        change_provenance_record(context.run_id, record)
                    )
            seeding = dict(built.seeding)
        else:
            seeding = recorded_seeding(
                self.dependencies.event_store,
                context.run_id,
                comparison.id,
                compute_comparison_content_sha(comparison),
            )

        output = comparison_output(comparison)
        if seeding:
            output["seeding"] = seeding
        already_recorded = any(
            str(event.type) == EventType.BEHAVIOR_COMPARISON_RECORDED
            and event.payload.get("comparison_id") == comparison.id
            and event.payload.get("content_sha") == output["content_sha"]
            for event in self.dependencies.event_store.read(context.run_id)
        )
        if not already_recorded:
            context.recorder.record(EventType.BEHAVIOR_COMPARISON_RECORDED, output)
        return output

    def _reconcile(self, context: FlowContext) -> StepOutcome | dict[str, JsonValue]:
        comparison = self.dependencies.artifacts.load_behavior_comparison(context.run_id)
        content_sha = None if comparison is None else compute_comparison_content_sha(comparison)
        return reconciliation_stage(self.dependencies.program, context, comparison, content_sha)

    def _publish(self, context: FlowContext) -> StepOutcome | dict[str, JsonValue]:
        return publication_stage(self.dependencies.program, context, None, local=True)

    def _verify(self, context: FlowContext) -> StepOutcome | dict[str, JsonValue]:
        """Behavior evidence and protected gates; identical semantics to PR step 6."""

        if self._verification_stage is None:
            return StepOutcome.skipped(VERIFICATION_SKIPPED_REASON)
        resolved = self._resolved(context)
        comparison = self.dependencies.artifacts.load_behavior_comparison(context.run_id)
        generation = context.adjustments.get(VERIFICATION_RERUN_KEY, 0)
        return self._verification_stage.run(
            VerificationInput(
                run_id=context.run_id,
                repository=str(resolved["repository"]),
                base_sha=str(resolved["base_sha"]),
                head_sha=str(resolved["head_sha"]),
                findings=(),
                review_result_sha=None,
                comparison=comparison,
                recorder=context.recorder,
                generation=int(generation) if isinstance(generation, int) else 0,
            )
        )

    def _complete(self, context: FlowContext) -> dict[str, JsonValue]:
        comparison = self.dependencies.artifacts.load_behavior_comparison(context.run_id)
        if comparison is None:
            raise RuntimeError("behavior comparison artifact is unavailable")
        verification = verification_summary(context.outputs.get(VERIFICATION_STEP_NAME))
        blocked = verification.get("blocked_scopes") or []
        if blocked:
            raise ProtectedRequirementsNotSatisfied([str(scope) for scope in blocked])
        return {
            "comparison_status": comparison.status,
            "comparison_item_count": len(comparison.behaviors),
            "verification": verification,
            "summary": (
                "Local immutable behavior review completed with "
                f"{len(comparison.behaviors)} comparison item(s) ({comparison.status}); "
                f"verification {verification['status']}."
            ),
        }


__all__ = [
    "CAPTURE_STEP_NAME",
    "LEGACY_LOCAL_FLOW_NAMES",
    "LOCAL_FLOW_NAME",
    "RESOLVE_STEP_NAME",
    "LocalReviewDependencies",
    "LocalReviewOrchestrator",
    "legacy_local_flow_name",
]
