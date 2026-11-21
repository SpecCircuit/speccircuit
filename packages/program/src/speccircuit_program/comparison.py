"""Product-computed three-way semantic comparisons.

Comparisons are computed with ``diff_behavior`` among the analyzed source behavior (from a
review), the persistent ``current`` revision, and the selected ``desired`` revision. The
identity is ``digest(left, right, kind, diffAlgorithmVersion)``; only identity and diff are
persisted. Coverage, ambiguity, and evidence references are attached at read time,
so a comparison read later reflects resolutions recorded since, without a new identity.
"""

from __future__ import annotations

from dataclasses import dataclass

from speccircuit_core.behavior import BehaviorModel, diff_behavior
from speccircuit_core.behavior.canonical import rebuild_behavior
from speccircuit_core.program import (
    ComparisonKind,
    EvidenceReference,
    SemanticComparison,
    compute_coverage_digest,
    compute_semantic_comparison_id,
)

from .access import require_visible_behavior
from .errors import ProgramRefusal
from .ports import EvidenceSource, ProgramStore, ReviewedComparisonSource
from .reconciliation import ReconciliationService, analyzed_model


@dataclass(frozen=True, slots=True)
class SourceSelection:
    """One analyzed behavior from a persisted review comparison."""

    run_id: str
    content_sha: str
    comparison_item_id: str


class ComparisonService:
    def __init__(
        self,
        store: ProgramStore,
        reviews: ReviewedComparisonSource | None = None,
        evidence: EvidenceSource | None = None,
    ) -> None:
        self._store = store
        self._reviews = reviews
        self._evidence = evidence
        self._reconciliation = ReconciliationService(store)

    def compare(
        self,
        project_id: str,
        behavior_id: str,
        kind: ComparisonKind,
        *,
        source: SourceSelection | None = None,
        left_revision: str | None = None,
        right_revision: str | None = None,
        persist: bool = True,
    ) -> SemanticComparison:
        behavior = require_visible_behavior(self._store, project_id, behavior_id)
        coverage_digest = None
        ambiguity: tuple[str, ...] = ()
        evidence: tuple[EvidenceReference, ...] = ()
        if kind == "current_vs_desired":
            left = self._revision_model(project_id, behavior_id, left_revision, "current")
            right = self._revision_model(project_id, behavior_id, right_revision, "desired")
        else:
            if source is None:
                raise ProgramRefusal("source_required", "source comparisons need a review item")
            left, coverage_digest, ambiguity, evidence = self._source_model(
                project_id, behavior.attachment_id, behavior_id, source
            )
            pointer = "current" if kind == "source_vs_current" else "desired"
            right = self._revision_model(project_id, behavior_id, right_revision, pointer)
        if left is None and right is None:
            raise ProgramRefusal("nothing_to_compare", "neither side has a revision")
        diff = diff_behavior(left, right)
        identity = compute_semantic_comparison_id(
            None if left is None else left.revision,
            None if right is None else right.revision,
            kind,
        )
        core = SemanticComparison(
            comparison_id=identity,
            project_id=project_id,
            project_behavior_id=behavior_id,
            kind=kind,
            left_revision=None if left is None else left.revision,
            right_revision=None if right is None else right.revision,
            diff=diff,
        )
        if persist:
            self._store.put_comparison(core)
        return core.model_copy(
            update={
                "coverage_digest": coverage_digest,
                "ambiguity_candidate_ids": ambiguity,
                "evidence_refs": evidence,
            }
        )

    # Inputs --------------------------------------------------------------------------
    def _revision_model(
        self,
        project_id: str,
        behavior_id: str,
        explicit: str | None,
        pointer_kind: str,
    ) -> BehaviorModel | None:
        revision = explicit
        if revision is None:
            pointer = self._store.get_pointer(project_id, behavior_id, pointer_kind)
            if pointer is None and pointer_kind == "desired":
                pointer = self._store.get_pointer(project_id, behavior_id, "current")
            revision = None if pointer is None else pointer.revision
        if revision is None:
            return None
        record = self._store.get_revision(project_id, behavior_id, revision)
        if record is None:
            raise ProgramRefusal("unknown_revision", "revision is not in this behavior's history")
        return record.body

    def _source_model(
        self,
        project_id: str,
        attachment_id: str,
        behavior_id: str,
        source: SourceSelection,
    ) -> tuple[BehaviorModel | None, str | None, tuple[str, ...], tuple[EvidenceReference, ...]]:
        if self._reviews is None:
            raise ProgramRefusal("source_unavailable", "no review source is configured")
        reviewed = self._reviews.load(source.run_id, source.content_sha)
        if reviewed is None:
            raise ProgramRefusal("unknown_review", "review comparison does not exist")
        attachment = self._store.get_attachment(attachment_id)
        if attachment is None or reviewed.repository != attachment.repository:
            raise ProgramRefusal("repository_mismatch", "review belongs to another repository")
        item = next(
            (i for i in reviewed.comparison.behaviors if i.id == source.comparison_item_id), None
        )
        if item is None:
            raise ProgramRefusal("unknown_item", "comparison item does not exist")
        identity = analyzed_model(item)
        disposition = self._reconciliation.disposition(
            project_id, attachment_id, source.content_sha, source.comparison_item_id
        )
        matched = disposition.kind == "matched" and disposition.project_behavior_id == behavior_id
        if not matched and identity.id != behavior_id:
            raise ProgramRefusal(
                "unreconciled_source", "the review item is not reconciled to this behavior"
            )
        # The source side is the reviewed head behavior; a removed item has none.
        model = item.after
        if model is not None and model.id != behavior_id:
            model = rebuild_behavior(model, id=behavior_id)
        run = self._reconciliation.latest(project_id, attachment_id, source.content_sha)
        ambiguity: tuple[str, ...] = ()
        if run is not None:
            ambiguity = tuple(
                candidate.candidate_id
                for candidate in self._reconciliation.effective_candidates(run)
                if candidate.status == "ambiguous"
                and (
                    any(side.project_behavior_id == behavior_id for side in candidate.persistent)
                    or any(
                        side.comparison_item_id == source.comparison_item_id
                        for side in candidate.analyzed
                    )
                )
            )
        coverage_digest = (
            None if reviewed.coverage is None else compute_coverage_digest(reviewed.coverage)
        )
        evidence: tuple[EvidenceReference, ...] = ()
        if self._evidence is not None:
            evidence = tuple(
                ref.model_copy(update={"run_id": None})
                for ref in self._evidence.evidence_for_item(
                    source.run_id, source.content_sha, source.comparison_item_id
                )
            )
        return model, coverage_digest, ambiguity, evidence


__all__ = ["ComparisonService", "SourceSelection"]
