"""Explicit, actor-attributed promotion of a reviewed behavior into project history.

Promotion is the only way a review result enters persistent history. It copies the
canonical body, records lineage to the run, comparison content SHA, and item, pins the
evidence references, and moves the selected pointer by compare-and-swap. It makes
no model call. It is refused for failed comparisons, for items with unresolved
reconciliation ambiguity, and for attachments whose repository access was lost; a
partial comparison may be promoted per item and carries its coverage digest.
"""

from __future__ import annotations

from dataclasses import dataclass

from speccircuit_core.behavior import BehaviorModel
from speccircuit_core.behavior.canonical import rebuild_behavior
from speccircuit_core.program import (
    BehaviorPointer,
    PointerMove,
    ProjectBehaviorRef,
    PromotionRecord,
    PromotionRefusal,
    PromotionRequest,
    compute_coverage_digest,
    derived_id,
    make_revision_record,
)

from .access import require_project
from .errors import ProgramRefusal
from .locks import PROGRAM_WRITE_LOCK
from .ports import (
    EvidenceSource,
    PointerConflictError,
    ProgramStore,
    ReviewedComparison,
    ReviewedComparisonSource,
)
from .reconciliation import Disposition, ReconciliationService


class PromotionRefused(ProgramRefusal):
    def __init__(self, code: PromotionRefusal, message: str | None = None) -> None:
        super().__init__(code, message)


@dataclass(frozen=True, slots=True)
class ResolutionContext:
    """Set only by ``ResolutionService``: the human resolution this promotion enacts."""

    resolution_id: str
    project_behavior_id: str | None
    treat_as_new: bool


class PromotionService:
    def __init__(
        self,
        store: ProgramStore,
        reviews: ReviewedComparisonSource,
        evidence: EvidenceSource,
        *,
        reconciliation: ReconciliationService | None = None,
        writes_enabled: bool = True,
    ) -> None:
        self._store = store
        self._reviews = reviews
        self._evidence = evidence
        self._reconciliation = reconciliation or ReconciliationService(store)
        self._writes_enabled = writes_enabled

    def promote(self, request: PromotionRequest) -> PromotionRecord:
        request = PromotionRequest.model_validate(request)
        with PROGRAM_WRITE_LOCK:
            existing = self._store.get_promotion(request.project_id, request.promotion_id)
            if existing is not None:
                return self._idempotent(existing, request)
            plan = self._plan(request, resolution=None)
            with self._store.transaction():
                return self._commit(request, plan)

    def promote_for_resolution(
        self, request: PromotionRequest, resolution: ResolutionContext
    ) -> PromotionRecord:
        """Promotion enacting a human resolution; the caller holds the write transaction."""

        plan = self._plan(request, resolution=resolution)
        return self._commit(request, plan)

    # Planning ------------------------------------------------------------------------
    def _plan(self, request: PromotionRequest, *, resolution: ResolutionContext | None) -> _Plan:
        if not self._writes_enabled:
            raise PromotionRefused("writes_disabled")
        try:
            require_project(self._store, request.project_id)
        except ProgramRefusal as refusal:
            raise PromotionRefused("unknown_project") from refusal
        attachment = self._store.get_attachment(request.attachment_id)
        if attachment is None or attachment.project_id != request.project_id:
            raise PromotionRefused("unknown_attachment")
        if not attachment.visible:
            raise PromotionRefused("access_lost")

        reviewed = self._reviews.load(request.run_id, request.comparison_content_sha)
        if reviewed is None or reviewed.content_sha != request.comparison_content_sha:
            raise PromotionRefused("comparison_mismatch")
        if reviewed.repository != attachment.repository:
            raise PromotionRefused("repository_mismatch")
        comparison = reviewed.comparison
        if comparison.status == "failed":
            raise PromotionRefused("comparison_failed")
        item = next((i for i in comparison.behaviors if i.id == request.comparison_item_id), None)
        if item is None:
            raise PromotionRefused("unknown_item")
        model = item.after if request.side == "after" else item.before
        if model is None:
            raise PromotionRefused("side_absent")

        target_id, created = self._target(request, model, reviewed, resolution)
        if request.project_behavior_id is not None and request.project_behavior_id != target_id:
            raise PromotionRefused("behavior_mismatch")
        body = model if model.id == target_id else rebuild_behavior(model, id=target_id)
        coverage_digest = None
        if comparison.status == "partial" and reviewed.coverage is not None:
            coverage_digest = compute_coverage_digest(reviewed.coverage)
        return _Plan(
            reviewed=reviewed,
            source=model,
            body=body,
            created=created,
            coverage_digest=coverage_digest,
            source_git_revision=(
                comparison.head_sha if request.side == "after" else comparison.base_sha
            ),
            resolution_id=None if resolution is None else resolution.resolution_id,
        )

    def _target(
        self,
        request: PromotionRequest,
        model: BehaviorModel,
        reviewed: ReviewedComparison,
        resolution: ResolutionContext | None,
    ) -> tuple[str, bool]:
        existing_ids = {
            b.project_behavior_id for b in self._store.list_behaviors(request.project_id)
        }
        if resolution is not None:
            if not resolution.treat_as_new:
                assert resolution.project_behavior_id is not None
                return resolution.project_behavior_id, False
            return self._fresh_id(request, model, existing_ids), True

        disposition: Disposition = self._reconciliation.disposition(
            request.project_id,
            request.attachment_id,
            reviewed.content_sha,
            request.comparison_item_id,
        )
        if disposition.kind == "ambiguous":
            raise PromotionRefused("unresolved_ambiguity")
        if disposition.kind == "unreconciled":
            raise PromotionRefused("reconciliation_required")
        if disposition.kind == "matched":
            assert disposition.project_behavior_id is not None
            return disposition.project_behavior_id, False
        # ``new`` (a resolved treat-as-new) or the attachment's first promotion.
        return self._fresh_id(request, model, existing_ids), True

    @staticmethod
    def _fresh_id(request: PromotionRequest, model: BehaviorModel, existing: set[str]) -> str:
        if model.id not in existing:
            return model.id
        return derived_id(
            "behavior", request.project_id, request.attachment_id, request.comparison_item_id
        )

    # Commit --------------------------------------------------------------------------
    def _commit(self, request: PromotionRequest, plan: _Plan) -> PromotionRecord:
        body = plan.body
        behavior_id = body.id
        self._store.ensure_behavior(
            ProjectBehaviorRef(
                project_id=request.project_id,
                project_behavior_id=behavior_id,
                attachment_id=request.attachment_id,
                title=body.title,
            )
        )
        pointer: BehaviorPointer | None = self._store.get_pointer(
            request.project_id, behavior_id, request.target_pointer
        )
        parent_pointer = pointer
        if parent_pointer is None and request.target_pointer == "desired":
            parent_pointer = self._store.get_pointer(request.project_id, behavior_id, "current")
        parent = None if parent_pointer is None else parent_pointer.revision
        # The promotion carries the run association; pinned references never repeat it, so
        # a later run deletion can tombstone the run without rewriting any pinned body.
        evidence_refs = tuple(
            ref.model_copy(update={"run_id": None})
            for ref in self._evidence.evidence_for_item(
                request.run_id, request.comparison_content_sha, request.comparison_item_id
            )
        )
        record = make_revision_record(
            body,
            project_id=request.project_id,
            parent_revisions=() if parent in {None, body.revision} else (parent,),
            origin="promotion",
            source_git_revision=plan.source_git_revision,
            source_comparison_sha=request.comparison_content_sha,
            promotion_id=request.promotion_id,
            evidence_refs=evidence_refs,
            actor=request.actor,
        )
        self._store.insert_revision(record)
        promotion = PromotionRecord(
            promotion_id=request.promotion_id,
            project_id=request.project_id,
            attachment_id=request.attachment_id,
            run_id=request.run_id,
            comparison_content_sha=request.comparison_content_sha,
            comparison_item_id=request.comparison_item_id,
            comparison_status=plan.reviewed.comparison.status,
            side=request.side,
            target_pointer=request.target_pointer,
            project_behavior_id=behavior_id,
            behavior_revision=body.revision,
            parent_revision=parent,
            source_behavior_id=plan.source.id,
            source_behavior_revision=plan.source.revision,
            resolution_id=plan.resolution_id,
            created_behavior=plan.created,
            coverage_digest=plan.coverage_digest,
            seeding=plan.reviewed.seeding.get(request.comparison_item_id, "unseeded"),
            evidence_refs=evidence_refs,
            actor=request.actor,
            rationale=request.rationale,
        )
        self._store.record_promotion(promotion)
        if plan.coverage_digest is not None and plan.reviewed.coverage is not None:
            self._store.put_coverage(request.run_id, plan.reviewed.coverage)
        moved = pointer is None or pointer.revision != body.revision
        if moved:
            try:
                pointer = self._store.move_pointer(
                    PointerMove(
                        project_id=request.project_id,
                        project_behavior_id=behavior_id,
                        kind=request.target_pointer,
                        expected_revision=None if pointer is None else pointer.revision,
                        expected_version=0 if pointer is None else pointer.version,
                        revision=body.revision,
                        reason="promotion",
                        promotion_id=request.promotion_id,
                        actor=request.actor,
                    )
                )
            except PointerConflictError as error:
                raise PromotionRefused("pointer_conflict") from error
        # The run ID is deliberately absent: the hash chain cannot be rewritten when the
        # run is deleted later, and the comparison content SHA already records lineage.
        self._store.append_event(
            request.project_id,
            "promotion_recorded",
            {
                "promotionId": request.promotion_id,
                "behaviorId": behavior_id,
                "attachmentId": request.attachment_id,
                "comparisonContentSha": request.comparison_content_sha,
                "comparisonItemId": request.comparison_item_id,
                "side": request.side,
                "pointer": request.target_pointer,
                "revision": body.revision,
                "parentRevision": parent,
                "createdBehavior": plan.created,
                "evidenceRefs": len(evidence_refs),
                "coverageDigest": plan.coverage_digest,
                "resolutionId": plan.resolution_id,
                "operatorId": request.actor.operator_id,
                "surface": request.actor.surface,
            },
        )
        if moved:
            assert pointer is not None
            self._store.append_event(
                request.project_id,
                "pointer_moved",
                {
                    "behaviorId": behavior_id,
                    "pointer": request.target_pointer,
                    "revision": body.revision,
                    "version": pointer.version,
                    "reason": "promotion",
                    "promotionId": request.promotion_id,
                },
            )
        return promotion

    @staticmethod
    def _idempotent(existing: PromotionRecord, request: PromotionRequest) -> PromotionRecord:
        same = (
            existing.attachment_id == request.attachment_id
            and existing.comparison_content_sha == request.comparison_content_sha
            and existing.comparison_item_id == request.comparison_item_id
            and existing.side == request.side
            and existing.target_pointer == request.target_pointer
        )
        if not same:
            raise PromotionRefused("behavior_mismatch", "promotion ID reused for another request")
        return existing


@dataclass(frozen=True, slots=True)
class _Plan:
    reviewed: ReviewedComparison
    source: BehaviorModel
    body: BehaviorModel
    created: bool
    coverage_digest: str | None
    source_git_revision: str
    resolution_id: str | None



__all__ = ["PromotionRefused", "PromotionService", "ResolutionContext"]
