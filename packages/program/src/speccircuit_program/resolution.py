"""Typed human resolution of reconciliation ambiguity.

The only path from an ``ambiguous`` candidate to a history change. A resolution never edits
a candidate's revision: accepting or treating as new enacts an ordinary promotion with full
lineage, retiring marks a missing behavior retired (never deleted), and dismissing records
the decision only. Automatic (exact/lineage) candidates are not resolvable, and an advisory
model-proposed candidate changes nothing until a human resolves it here.
"""

from __future__ import annotations

from dataclasses import dataclass

from speccircuit_core.program import (
    ActorRef,
    AmbiguityResolution,
    PointerKind,
    PromotionRecord,
    PromotionRequest,
    ReconciliationCandidate,
    ReconciliationRun,
    ResolutionDecision,
)

from .access import require_visible_attachment
from .errors import ProgramRefusal, WritesDisabledError
from .ids import IdFactory, RandomIdFactory
from .locks import PROGRAM_WRITE_LOCK
from .ports import ProgramStore, ReviewedComparisonSource
from .promotion import PromotionService, ResolutionContext

_ALLOWED: dict[str, frozenset[str]] = {
    "accept_candidate": frozenset({"rename", "split", "merge", "collision"}),
    "treat_as_new": frozenset({"new", "rename", "split", "collision"}),
    "retire": frozenset({"missing"}),
    "dismiss": frozenset({"rename", "split", "merge", "collision", "missing", "new"}),
}


@dataclass(frozen=True, slots=True)
class ResolutionOutcome:
    resolution: AmbiguityResolution
    promotion: PromotionRecord | None


class ResolutionService:
    def __init__(
        self,
        store: ProgramStore,
        reviews: ReviewedComparisonSource,
        promotion: PromotionService,
        *,
        ids: IdFactory | None = None,
        writes_enabled: bool = True,
    ) -> None:
        self._store = store
        self._reviews = reviews
        self._promotion = promotion
        self._ids = ids or RandomIdFactory()
        self._writes_enabled = writes_enabled

    def resolve(
        self,
        project_id: str,
        reconciliation_id: str,
        candidate_id: str,
        decision: ResolutionDecision,
        actor: ActorRef,
        *,
        rationale: str | None = None,
        comparison_item_id: str | None = None,
        project_behavior_id: str | None = None,
        target_pointer: PointerKind = "current",
        resolution_id: str | None = None,
        promotion_id: str | None = None,
    ) -> ResolutionOutcome:
        if not self._writes_enabled:
            raise WritesDisabledError()
        with PROGRAM_WRITE_LOCK:
            run = self._store.get_reconciliation(project_id, reconciliation_id)
            if run is None:
                raise ProgramRefusal("unknown_reconciliation", "reconciliation does not exist")
            require_visible_attachment(self._store, project_id, run.attachment_id)
            candidate = next((c for c in run.candidates if c.candidate_id == candidate_id), None)
            if candidate is None:
                raise ProgramRefusal("unknown_candidate", "candidate does not exist")
            if candidate.status != "ambiguous":
                raise ProgramRefusal("not_ambiguous", "automatic matches are not resolvable")
            if any(
                res.candidate_id == candidate_id
                for res in self._store.list_resolutions(project_id, reconciliation_id)
            ):
                raise ProgramRefusal("already_resolved", "candidate is already resolved")
            if candidate.kind not in _ALLOWED[decision]:
                raise ProgramRefusal(
                    "decision_not_allowed", f"{decision} does not apply to {candidate.kind}"
                )
            resolution_id = resolution_id or self._ids.new("res")
            with self._store.transaction():
                promotion = None
                if decision in {"accept_candidate", "treat_as_new"}:
                    promotion = self._promote(
                        run,
                        candidate,
                        decision,
                        actor,
                        rationale=rationale,
                        comparison_item_id=comparison_item_id,
                        project_behavior_id=project_behavior_id,
                        target_pointer=target_pointer,
                        resolution_id=resolution_id,
                        promotion_id=promotion_id or self._ids.new("prm"),
                    )
                elif decision == "retire":
                    behavior_id = candidate.persistent[0].project_behavior_id
                    self._store.set_behavior_retired(project_id, behavior_id, True)
                resolution = AmbiguityResolution(
                    resolution_id=resolution_id,
                    reconciliation_id=reconciliation_id,
                    candidate_id=candidate_id,
                    decision=decision,
                    actor=actor,
                    rationale=rationale,
                    promotion_id=None if promotion is None else promotion.promotion_id,
                )
                self._store.record_resolution(resolution)
                self._store.append_event(
                    project_id,
                    "ambiguity_resolved",
                    {
                        "resolutionId": resolution_id,
                        "reconciliationId": reconciliation_id,
                        "candidateId": candidate_id,
                        "candidateKind": candidate.kind,
                        "decision": decision,
                        "advisory": candidate.advisory,
                        "promotionId": resolution.promotion_id,
                        "operatorId": actor.operator_id,
                        "surface": actor.surface,
                    },
                )
            return ResolutionOutcome(resolution=resolution, promotion=promotion)

    def _promote(
        self,
        run: ReconciliationRun,
        candidate: ReconciliationCandidate,
        decision: ResolutionDecision,
        actor: ActorRef,
        *,
        rationale: str | None,
        comparison_item_id: str | None,
        project_behavior_id: str | None,
        target_pointer: PointerKind,
        resolution_id: str,
        promotion_id: str,
    ) -> PromotionRecord:
        if run.run_id is None:
            raise ProgramRefusal("run_unavailable", "the reconciled run is no longer available")
        item_ids = [side.comparison_item_id for side in candidate.analyzed]
        if comparison_item_id is None and len(item_ids) == 1:
            comparison_item_id = item_ids[0]
        if comparison_item_id not in item_ids:
            raise ProgramRefusal("item_required", "choose one analyzed item of this candidate")
        target: str | None = None
        if decision == "accept_candidate":
            behavior_ids = [side.project_behavior_id for side in candidate.persistent]
            if project_behavior_id is None and len(behavior_ids) == 1:
                project_behavior_id = behavior_ids[0]
            if project_behavior_id not in behavior_ids:
                raise ProgramRefusal(
                    "behavior_required", "choose one persistent behavior of this candidate"
                )
            target = project_behavior_id
        reviewed = self._reviews.load(run.run_id, run.comparison_content_sha)
        item = (
            None
            if reviewed is None
            else next(
                (i for i in reviewed.comparison.behaviors if i.id == comparison_item_id), None
            )
        )
        side = "after" if item is None or item.after is not None else "before"
        request = PromotionRequest(
            promotion_id=promotion_id,
            project_id=run.project_id,
            attachment_id=run.attachment_id,
            run_id=run.run_id,
            comparison_content_sha=run.comparison_content_sha,
            comparison_item_id=comparison_item_id,
            side=side,
            target_pointer=target_pointer,
            project_behavior_id=target,
            actor=actor,
            rationale=rationale,
        )
        return self._promotion.promote_for_resolution(
            request,
            ResolutionContext(
                resolution_id=resolution_id,
                project_behavior_id=target,
                treat_as_new=decision == "treat_as_new",
            ),
        )


__all__ = ["ResolutionOutcome", "ResolutionService"]
