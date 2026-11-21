"""Reconciliation of a review's analyzed behaviors against persistent history.

Order: exact ``projectBehaviorId`` + step IDs, then recorded lineage, then heuristic
candidates. Exact and lineage matches reconcile automatically. Every heuristic candidate
carries typed rationale codes and a bounded confidence and stays ``ambiguous`` until a
human resolves it (see ``resolution.py``). Nothing here moves a pointer, writes a revision,
or picks a heuristic candidate: reconciliation only records what it found.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from speccircuit_core.behavior import (
    BehaviorComparison,
    BehaviorComparisonItem,
    BehaviorModel,
    BehaviorStep,
    DecisionStep,
    LoopStep,
)
from speccircuit_core.program import (
    AnalyzedSide,
    BehaviorRevisionRecord,
    PersistentSide,
    ReconciliationCandidate,
    ReconciliationRun,
    SnapshotCoverage,
    StepMatch,
    compute_candidate_set_digest,
    compute_coverage_digest,
    derived_id,
)

from .access import require_visible_attachment
from .locks import PROGRAM_WRITE_LOCK
from .ports import AdvisoryCandidateSource, ProgramStore

HEURISTIC_THRESHOLD = 35
_EXACT_CONFIDENCE = 100
_LINEAGE_CONFIDENCE = 90
_WORD = re.compile(r"[a-z0-9]+")


# Feature extraction ---------------------------------------------------------------------
def _walk(steps: tuple[BehaviorStep, ...]) -> Iterable[BehaviorStep]:
    for step in steps:
        yield step
        if isinstance(step, DecisionStep):
            yield from _walk(step.yes)
            yield from _walk(step.no)
        elif isinstance(step, LoopStep):
            yield from _walk(step.body)


def _step_ids(model: BehaviorModel) -> set[str]:
    return {step.id for step in _walk(model.body)}


def _title_tokens(title: str) -> frozenset[str]:
    folded = unicodedata.normalize("NFKD", title).casefold()
    return frozenset(_WORD.findall(folded))


def _paths(model: BehaviorModel) -> frozenset[str]:
    return frozenset(
        ref.repo_relative_path for step in _walk(model.body) for ref in step.source_refs
    )


def _symbols(model: BehaviorModel) -> frozenset[str]:
    return frozenset(
        ref.symbol for step in _walk(model.body) for ref in step.source_refs if ref.symbol
    )


def _structure(model: BehaviorModel) -> tuple[str, ...]:
    return tuple(step.type for step in _walk(model.body))


def _jaccard(left: frozenset[str], right: frozenset[str]) -> float:
    if not left and not right:
        return 0.0
    return len(left & right) / len(left | right)


@dataclass(frozen=True, slots=True)
class _Score:
    confidence: int
    codes: tuple[str, ...]


def similarity(persistent: BehaviorModel, analyzed: BehaviorModel) -> _Score:
    """Deterministic, explainable similarity; never an automatic decision."""

    left_title, right_title = _title_tokens(persistent.title), _title_tokens(analyzed.title)
    title = _jaccard(left_title, right_title)
    paths = _jaccard(_paths(persistent), _paths(analyzed))
    symbols = _jaccard(_symbols(persistent), _symbols(analyzed))
    structure = difflib.SequenceMatcher(
        a=_structure(persistent), b=_structure(analyzed), autojunk=False
    ).ratio()
    confidence = round(100 * (0.4 * title + 0.3 * paths + 0.15 * symbols + 0.15 * structure))
    codes: list[str] = []
    if left_title and left_title == right_title:
        codes.append("title_identical")
    elif title >= 0.5:
        codes.append("title_similar")
    if structure >= 0.7:
        codes.append("structure_similar")
    if paths > 0:
        codes.append("source_path_overlap")
    if symbols > 0:
        codes.append("symbol_overlap")
    return _Score(confidence=max(0, min(100, confidence)), codes=tuple(codes))


# Inputs ---------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class _Analyzed:
    item: BehaviorComparisonItem
    model: BehaviorModel

    @property
    def side(self) -> AnalyzedSide:
        return AnalyzedSide(
            comparison_item_id=self.item.id,
            behavior_id=self.model.id,
            revision=self.model.revision,
        )


@dataclass(frozen=True, slots=True)
class _Persistent:
    behavior_id: str
    current: BehaviorRevisionRecord
    lineage_ids: frozenset[str]
    lineage_revisions: frozenset[str]

    @property
    def side(self) -> PersistentSide:
        return PersistentSide(
            project_behavior_id=self.behavior_id, revision=self.current.behavior_revision
        )


def analyzed_model(item: BehaviorComparisonItem) -> BehaviorModel:
    """The analyzed identity of an item: its after side, or its before side if removed."""

    model = item.after if item.after is not None else item.before
    assert model is not None
    return model


def _persistent_inventory(
    store: ProgramStore, project_id: str, attachment_id: str
) -> tuple[_Persistent, ...]:
    inventory: list[_Persistent] = []
    for behavior in store.list_behaviors(project_id):
        if behavior.attachment_id != attachment_id or behavior.retired:
            continue
        pointer = store.get_pointer(project_id, behavior.project_behavior_id, "current")
        if pointer is None:
            continue
        current = store.get_revision(project_id, behavior.project_behavior_id, pointer.revision)
        if current is None:
            continue
        promotions = store.list_promotions(project_id, behavior.project_behavior_id)
        revisions = store.list_revisions(project_id, behavior.project_behavior_id)
        inventory.append(
            _Persistent(
                behavior_id=behavior.project_behavior_id,
                current=current,
                lineage_ids=frozenset(p.source_behavior_id for p in promotions),
                lineage_revisions=frozenset(
                    {p.source_behavior_revision for p in promotions}
                    | {r.behavior_revision for r in revisions}
                ),
            )
        )
    return tuple(sorted(inventory, key=lambda item: item.behavior_id))


# Service --------------------------------------------------------------------------------
DispositionKind = Literal["matched", "new", "ambiguous", "unreconciled", "no_history"]


@dataclass(frozen=True, slots=True)
class Disposition:
    kind: DispositionKind
    project_behavior_id: str | None = None
    candidate_id: str | None = None
    reconciliation_id: str | None = None


class ReconciliationService:
    def __init__(
        self,
        store: ProgramStore,
        *,
        advisory: AdvisoryCandidateSource | None = None,
    ) -> None:
        self._store = store
        self._advisory = advisory

    def reconcile(
        self,
        project_id: str,
        attachment_id: str,
        comparison: BehaviorComparison,
        *,
        content_sha: str,
        run_id: str | None = None,
        coverage: SnapshotCoverage | None = None,
    ) -> ReconciliationRun:
        """Record exact/lineage matches and heuristic ambiguity; change nothing else."""

        require_visible_attachment(self._store, project_id, attachment_id)
        persistent = _persistent_inventory(self._store, project_id, attachment_id)
        analyzed = tuple(
            _Analyzed(item=item, model=analyzed_model(item))
            for item in sorted(comparison.behaviors, key=lambda item: item.id)
        )
        coverage_digest = None if coverage is None else compute_coverage_digest(coverage)
        scope = self._scope_paths(analyzed, coverage)
        advisory = self._advisory_pairs(persistent, analyzed)
        key = derived_id(
            "rec",
            project_id,
            attachment_id,
            content_sha,
            [(p.behavior_id, p.current.behavior_revision) for p in persistent],
            coverage_digest,
            advisory,
        )
        candidates = self._candidates(key, persistent, analyzed, scope, advisory)
        run = ReconciliationRun(
            reconciliation_id=key,
            project_id=project_id,
            attachment_id=attachment_id,
            run_id=run_id,
            comparison_content_sha=content_sha,
            coverage_digest=coverage_digest,
            candidates=candidates,
            candidate_set_digest=compute_candidate_set_digest(candidates),
        )
        with PROGRAM_WRITE_LOCK:
            existing = self._store.get_reconciliation(project_id, key)
            if existing is not None:
                return existing
            with self._store.transaction():
                if coverage is not None and run_id is not None:
                    self._store.put_coverage(run_id, coverage)
                self._store.record_reconciliation(run)
                self._store.append_event(
                    project_id,
                    "reconciliation_recorded",
                    {
                        "reconciliationId": key,
                        "attachmentId": attachment_id,
                        "comparisonContentSha": content_sha,
                        "candidateSetDigest": run.candidate_set_digest,
                        "reconciled": sum(c.status == "reconciled" for c in candidates),
                        "ambiguous": sum(c.status == "ambiguous" for c in candidates),
                        "coverageDigest": coverage_digest,
                    },
                )
        return run

    def latest(
        self, project_id: str, attachment_id: str, content_sha: str
    ) -> ReconciliationRun | None:
        runs = [
            run
            for run in self._store.list_reconciliations(project_id)
            if run.attachment_id == attachment_id and run.comparison_content_sha == content_sha
        ]
        return runs[-1] if runs else None

    def effective_candidates(self, run: ReconciliationRun) -> tuple[ReconciliationCandidate, ...]:
        """Candidates with their status after human resolutions (the run is never edited)."""

        resolutions = {
            res.candidate_id: res
            for res in self._store.list_resolutions(run.project_id, run.reconciliation_id)
        }
        promoted_items = {
            promotion.comparison_item_id
            for promotion in self._store.list_promotions(run.project_id)
            if promotion.attachment_id == run.attachment_id
            and promotion.comparison_content_sha == run.comparison_content_sha
        }
        result = []
        for candidate in run.candidates:
            resolution = resolutions.get(candidate.candidate_id)
            if resolution is None:
                if candidate.kind == "new" and any(
                    side.comparison_item_id in promoted_items for side in candidate.analyzed
                ):
                    result.append(candidate.model_copy(update={"status": "resolved"}))
                else:
                    result.append(candidate)
                continue
            status = "dismissed" if resolution.decision == "dismiss" else "resolved"
            result.append(candidate.model_copy(update={"status": status}))
        return tuple(result)

    def disposition(
        self, project_id: str, attachment_id: str, content_sha: str, item_id: str
    ) -> Disposition:
        """How promotion may treat one analyzed item, from recorded reconciliation only."""

        run = self.latest(project_id, attachment_id, content_sha)
        if run is None:
            has_history = any(
                behavior.attachment_id == attachment_id
                for behavior in self._store.list_behaviors(project_id)
            )
            return Disposition("unreconciled" if has_history else "no_history")
        resolutions = {
            res.candidate_id: res
            for res in self._store.list_resolutions(project_id, run.reconciliation_id)
        }
        involved = [
            c
            for c in run.candidates
            if any(side.comparison_item_id == item_id for side in c.analyzed)
        ]
        for candidate in involved:
            if candidate.status == "reconciled":
                return Disposition(
                    "matched",
                    candidate.persistent[0].project_behavior_id,
                    candidate.candidate_id,
                    run.reconciliation_id,
                )
        for candidate in involved:
            resolution = resolutions.get(candidate.candidate_id)
            if resolution is None:
                continue
            if resolution.decision == "treat_as_new":
                return Disposition("new", None, candidate.candidate_id, run.reconciliation_id)
            if resolution.decision == "accept_candidate" and resolution.promotion_id is not None:
                promotion = self._store.get_promotion(project_id, resolution.promotion_id)
                if promotion is not None and promotion.comparison_item_id == item_id:
                    return Disposition(
                        "matched",
                        promotion.project_behavior_id,
                        candidate.candidate_id,
                        run.reconciliation_id,
                    )
        unresolved = [c for c in involved if c.candidate_id not in resolutions]
        if unresolved and all(c.kind == "new" for c in unresolved):
            # Nothing in history claims this item. An explicit, actor-attributed promotion
            # is itself the typed human decision to track it as a new behavior.
            return Disposition("new", None, unresolved[0].candidate_id, run.reconciliation_id)
        if involved:
            return Disposition("ambiguous", None, involved[0].candidate_id, run.reconciliation_id)
        return Disposition("unreconciled", None, None, run.reconciliation_id)

    # Candidate generation ------------------------------------------------------------
    @staticmethod
    def _scope_paths(
        analyzed: tuple[_Analyzed, ...], coverage: SnapshotCoverage | None
    ) -> frozenset[str]:
        paths: set[str] = set()
        for entry in analyzed:
            for model in (entry.item.before, entry.item.after):
                if model is not None:
                    paths |= _paths(model)
        if coverage is not None:
            paths |= set(coverage.collected_paths)
            if coverage.changed_scope is not None:
                paths |= {item.path for item in coverage.changed_scope.files}
        return frozenset(paths)

    def _advisory_pairs(
        self, persistent: tuple[_Persistent, ...], analyzed: tuple[_Analyzed, ...]
    ) -> tuple[tuple[str, str, int], ...]:
        if self._advisory is None or not persistent or not analyzed:
            return ()
        known_behaviors = {p.behavior_id for p in persistent}
        known_items = {a.item.id for a in analyzed}
        proposals = self._advisory.propose(
            tuple(p.current.body for p in persistent), tuple(a.model for a in analyzed)
        )
        cleaned = {
            (behavior_id, item_id, max(0, min(100, int(confidence))))
            for behavior_id, item_id, confidence in proposals
            if behavior_id in known_behaviors and item_id in known_items
        }
        return tuple(sorted(cleaned))

    def _candidates(
        self,
        key: str,
        persistent: tuple[_Persistent, ...],
        analyzed: tuple[_Analyzed, ...],
        scope: frozenset[str],
        advisory: tuple[tuple[str, str, int], ...],
    ) -> tuple[ReconciliationCandidate, ...]:
        by_id = {p.behavior_id: p for p in persistent}
        candidates: list[ReconciliationCandidate] = []
        linked_behaviors: set[str] = set()
        unresolved: list[_Analyzed] = []

        def candidate(
            kind: str,
            status: str,
            persistent_sides: list[_Persistent],
            analyzed_sides: list[_Analyzed],
            codes: Iterable[str],
            confidence: int,
            *,
            advisory: bool = False,
            step_matches: tuple[StepMatch, ...] = (),
        ) -> ReconciliationCandidate:
            persistent_sides = sorted(persistent_sides, key=lambda p: p.behavior_id)
            analyzed_sides = sorted(analyzed_sides, key=lambda a: a.item.id)
            return ReconciliationCandidate(
                candidate_id=derived_id(
                    "cand",
                    key,
                    kind,
                    [p.behavior_id for p in persistent_sides],
                    [a.item.id for a in analyzed_sides],
                    advisory,
                ),
                kind=kind,
                status=status,
                persistent=tuple(p.side for p in persistent_sides),
                analyzed=tuple(a.side for a in analyzed_sides),
                step_matches=step_matches,
                rationale_codes=tuple(dict.fromkeys(codes)),
                confidence=confidence,
                advisory=advisory,
            )

        id_groups: dict[str, list[_Analyzed]] = {}
        for entry in analyzed:
            id_groups.setdefault(entry.model.id, []).append(entry)

        for entry in analyzed:
            target = by_id.get(entry.model.id)
            if target is not None:
                common = sorted(_step_ids(entry.model) & _step_ids(target.current.body))
                if common and len(id_groups[entry.model.id]) == 1:
                    codes = ["exact_behavior_id"]
                    if set(common) == _step_ids(target.current.body):
                        codes.append("exact_step_ids")
                    else:
                        codes.append("step_overlap_partial")
                    candidates.append(
                        candidate(
                            "exact",
                            "reconciled",
                            [target],
                            [entry],
                            codes,
                            _EXACT_CONFIDENCE,
                            step_matches=tuple(
                                StepMatch(persistent_step_id=s, analyzed_step_id=s)
                                for s in common[:1_000]
                            ),
                        )
                    )
                else:
                    codes = ["id_collision"]
                    if len(id_groups[entry.model.id]) > 1:
                        codes.append("multiple_sources")
                    score = similarity(target.current.body, entry.model)
                    candidates.append(
                        candidate(
                            "collision",
                            "ambiguous",
                            [target],
                            [entry],
                            [*codes, *score.codes],
                            score.confidence,
                        )
                    )
                linked_behaviors.add(target.behavior_id)
                continue
            lineage = [
                p
                for p in persistent
                if entry.model.id in p.lineage_ids or entry.model.revision in p.lineage_revisions
            ]
            if len(lineage) == 1:
                code = (
                    "lineage_promotion"
                    if entry.model.id in lineage[0].lineage_ids
                    else "lineage_transaction"
                )
                candidates.append(
                    candidate(
                        "lineage", "reconciled", lineage, [entry], [code], _LINEAGE_CONFIDENCE
                    )
                )
                linked_behaviors.add(lineage[0].behavior_id)
                continue
            unresolved.append(entry)

        open_behaviors = [p for p in persistent if p.behavior_id not in linked_behaviors]
        links: dict[tuple[str, str], _Score] = {}
        for entry in unresolved:
            for target in open_behaviors:
                score = similarity(target.current.body, entry.model)
                if score.confidence >= HEURISTIC_THRESHOLD or "title_identical" in score.codes:
                    links[(target.behavior_id, entry.item.id)] = score

        items_by_id = {entry.item.id: entry for entry in unresolved}
        item_links: dict[str, set[str]] = {}
        behavior_links: dict[str, set[str]] = {}
        for behavior_id, item_id in links:
            item_links.setdefault(item_id, set()).add(behavior_id)
            behavior_links.setdefault(behavior_id, set()).add(item_id)

        emitted_pairs: set[tuple[str, str]] = set()
        for behavior_id in sorted(behavior_links):
            item_ids = behavior_links[behavior_id]
            exclusive = [i for i in sorted(item_ids) if item_links[i] == {behavior_id}]
            if len(exclusive) >= 2:
                scores = [links[(behavior_id, i)] for i in exclusive]
                candidates.append(
                    candidate(
                        "split",
                        "ambiguous",
                        [by_id[behavior_id]],
                        [items_by_id[i] for i in exclusive],
                        ["multiple_targets", *[c for s in scores for c in s.codes]],
                        min(s.confidence for s in scores),
                    )
                )
                emitted_pairs.update((behavior_id, i) for i in exclusive)
        for item_id in sorted(item_links):
            behavior_ids = item_links[item_id]
            if len(behavior_ids) >= 2:
                scores = [links[(b, item_id)] for b in sorted(behavior_ids)]
                candidates.append(
                    candidate(
                        "merge",
                        "ambiguous",
                        [by_id[b] for b in sorted(behavior_ids)],
                        [items_by_id[item_id]],
                        ["multiple_sources", *[c for s in scores for c in s.codes]],
                        min(s.confidence for s in scores),
                    )
                )
                emitted_pairs.update((b, item_id) for b in behavior_ids)
        for (behavior_id, item_id), score in sorted(links.items()):
            if (behavior_id, item_id) in emitted_pairs:
                continue
            candidates.append(
                candidate(
                    "rename",
                    "ambiguous",
                    [by_id[behavior_id]],
                    [items_by_id[item_id]],
                    score.codes or ("title_similar",),
                    score.confidence,
                )
            )

        for behavior_id, item_id, confidence in advisory:
            if (behavior_id, item_id) in links or item_id not in items_by_id:
                continue
            if behavior_id not in {p.behavior_id for p in open_behaviors}:
                continue
            candidates.append(
                candidate(
                    "rename",
                    "ambiguous",
                    [by_id[behavior_id]],
                    [items_by_id[item_id]],
                    ["model_proposed"],
                    confidence,
                    advisory=True,
                )
            )

        for entry in unresolved:
            if entry.item.id not in item_links:
                candidates.append(
                    candidate("new", "ambiguous", [], [entry], ["no_persistent_match"], 0)
                )
        for target in open_behaviors:
            if target.behavior_id in behavior_links:
                continue
            if not (_paths(target.current.body) & scope):
                continue
            candidates.append(
                candidate("missing", "ambiguous", [target], [], ["no_analyzed_match"], 0)
            )
        return tuple(sorted(candidates, key=lambda c: (c.kind, c.candidate_id)))


__all__ = [
    "HEURISTIC_THRESHOLD",
    "Disposition",
    "ReconciliationService",
    "analyzed_model",
    "similarity",
]
