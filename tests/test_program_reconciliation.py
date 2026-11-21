"""Reconciliation never guesses; ambiguity is visible until a human resolves it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from speccircuit_core.behavior import BehaviorModel
from speccircuit_core.program import SnapshotCoverage
from speccircuit_program.promotion import PromotionRefused, PromotionService
from speccircuit_program.reconciliation import ReconciliationService
from speccircuit_program.resolution import ResolutionService
from support.program_fakes import StaticEvidence, StaticReviews
from support.program_fixtures import (
    ATTACHMENT_ID,
    PROJECT_ID,
    actor,
    comparison_item,
    make_comparison,
    reviewed,
    seed_behavior,
)
from support.program_stores import STORE_FACTORIES

_CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "program" / "reconciliation" / "cases.json").read_text()
)["cases"]


@pytest.fixture(params=sorted(STORE_FACTORIES))
def store(request, tmp_path):
    return STORE_FACTORIES[request.param](tmp_path)


def _load_case(store, name: str):
    case = _CASES[name]
    for index, model in enumerate(case["persistent"]):
        seed_behavior(store, BehaviorModel.model_validate(model), promotion_id=f"prm_seed_{index}")
    items = [
        comparison_item(
            entry["itemId"],
            before=None,
            after=BehaviorModel.model_validate(entry["after"]),
            title=entry["after"]["title"],
        )
        for entry in case["analyzed"]
    ]
    comparison = make_comparison(items)
    coverage = None
    if "coveragePaths" in case:
        paths = sorted(case["coveragePaths"])
        coverage = SnapshotCoverage(requested_paths=len(paths), collected_paths=tuple(paths))
    return case, reviewed(f"run_{name}", comparison, coverage=coverage)


def _history(store) -> tuple:
    behaviors = store.list_behaviors(PROJECT_ID)
    return (
        tuple(b.model_dump_json() for b in behaviors),
        tuple(
            (
                tuple(
                    r.model_dump_json()
                    for r in store.list_revisions(PROJECT_ID, b.project_behavior_id)
                ),
                tuple(
                    m.model_dump_json()
                    for m in store.pointer_history(PROJECT_ID, b.project_behavior_id)
                ),
            )
            for b in behaviors
        ),
    )


def _reconcile(store, review, *, advisory=None):
    return ReconciliationService(store, advisory=advisory).reconcile(
        PROJECT_ID,
        ATTACHMENT_ID,
        review.comparison,
        content_sha=review.content_sha,
        run_id=review.run_id,
        coverage=review.coverage,
    )


@pytest.mark.parametrize("name", sorted(_CASES))
def test_seeded_cases_produce_expected_candidates_and_change_no_history(store, name) -> None:
    case, review = _load_case(store, name)
    before = _history(store)
    run = _reconcile(store, review)
    produced = sorted((c.kind, c.status) for c in run.candidates)
    expected = sorted((e["kind"], e["status"]) for e in case["expected"])
    assert produced == expected
    for expectation in case["expected"]:
        for code in expectation.get("codes", ()):
            assert any(
                code in c.rationale_codes for c in run.candidates if c.kind == expectation["kind"]
            )
    for candidate in run.candidates:
        assert candidate.rationale_codes
        assert 0 <= candidate.confidence <= 100
    assert _history(store) == before
    assert [e.event_type for e in store.list_events(PROJECT_ID)] == ["reconciliation_recorded"]


@pytest.mark.parametrize("name", sorted(_CASES))
def test_identical_inputs_produce_identical_candidate_sets(tmp_path, name) -> None:
    digests = set()
    for index in range(2):
        store = STORE_FACTORIES["memory"](tmp_path / f"{name}{index}")
        _case, review = _load_case(store, name)
        run = _reconcile(store, review)
        digests.add((run.reconciliation_id, run.candidate_set_digest))
    assert len(digests) == 1


def test_reconciling_twice_records_once(store) -> None:
    _case, review = _load_case(store, "rename")
    first = _reconcile(store, review)
    second = _reconcile(store, review)
    assert first == second
    assert len(store.list_reconciliations(PROJECT_ID)) == 1


@pytest.mark.parametrize("name", ["rename", "split", "merge", "collision", "missing_id", "missing"])
def test_no_code_path_selects_a_heuristic_candidate_without_a_human(store, name) -> None:
    _case, review = _load_case(store, name)
    reconciliation = ReconciliationService(store)
    run = _reconcile(store, review)
    # A ``new`` candidate claims no persistent behavior; explicitly promoting it is itself
    # the human decision. Every candidate that involves history needs a typed resolution.
    heuristic = [c for c in run.candidates if c.kind != "new"]
    for candidate in heuristic:
        for side in candidate.analyzed:
            disposition = reconciliation.disposition(
                PROJECT_ID, ATTACHMENT_ID, review.content_sha, side.comparison_item_id
            )
            assert disposition.kind == "ambiguous"
    reviews = StaticReviews()
    reviews.add(review)
    promotion = PromotionService(store, reviews, StaticEvidence())
    for candidate in heuristic:
        for side in candidate.analyzed:
            with pytest.raises(PromotionRefused) as refused:
                promotion.promote(_promotion_request(review, side.comparison_item_id))
            assert refused.value.code == "unresolved_ambiguity"


def _promotion_request(review, item_id: str, promotion_id: str = "prm_review"):
    from speccircuit_core.program import PromotionRequest

    return PromotionRequest(
        promotion_id=promotion_id,
        project_id=PROJECT_ID,
        attachment_id=ATTACHMENT_ID,
        run_id=review.run_id,
        comparison_content_sha=review.content_sha,
        comparison_item_id=item_id,
        actor=actor(),
    )


def test_exact_match_reconciles_automatically_and_is_promotable(store) -> None:
    _case, review = _load_case(store, "exact")
    run = _reconcile(store, review)
    (candidate,) = run.candidates
    assert candidate.kind == "exact" and candidate.status == "reconciled"
    assert {"exact_behavior_id", "exact_step_ids"} <= set(candidate.rationale_codes)
    disposition = ReconciliationService(store).disposition(
        PROJECT_ID, ATTACHMENT_ID, review.content_sha, "impact_exact"
    )
    assert disposition.kind == "matched" and disposition.project_behavior_id == "behavior_pay"


def test_missing_behavior_is_surfaced_retired_on_resolution_and_never_deleted(store) -> None:
    _case, review = _load_case(store, "missing")
    run = _reconcile(store, review)
    missing = next(c for c in run.candidates if c.kind == "missing")
    revisions = store.list_revisions(PROJECT_ID, "behavior_refund")
    reviews = StaticReviews()
    reviews.add(review)
    promotion = PromotionService(store, reviews, StaticEvidence())
    outcome = ResolutionService(store, reviews, promotion).resolve(
        PROJECT_ID, run.reconciliation_id, missing.candidate_id, "retire", actor()
    )
    assert outcome.promotion is None
    behavior = store.get_behavior(PROJECT_ID, "behavior_refund")
    assert behavior is not None and behavior.retired
    assert store.list_revisions(PROJECT_ID, "behavior_refund") == revisions
    assert store.get_pointer(PROJECT_ID, "behavior_refund", "current") is not None
    effective = ReconciliationService(store).effective_candidates(run)
    assert next(c for c in effective if c.kind == "missing").status == "resolved"
    assert run.candidates == store.get_reconciliation(PROJECT_ID, run.reconciliation_id).candidates


def test_accepting_a_rename_is_an_ordinary_promotion_with_lineage(store) -> None:
    _case, review = _load_case(store, "rename")
    run = _reconcile(store, review)
    (candidate,) = run.candidates
    reviews = StaticReviews()
    reviews.add(review)
    promotion = PromotionService(store, reviews, StaticEvidence())
    outcome = ResolutionService(store, reviews, promotion).resolve(
        PROJECT_ID,
        run.reconciliation_id,
        candidate.candidate_id,
        "accept_candidate",
        actor(),
        rationale="Same behavior after the card-payment rename",
        promotion_id="prm_rename",
    )
    record = outcome.promotion
    assert record is not None
    assert record.project_behavior_id == "behavior_pay"
    assert record.source_behavior_id == "behavior_fresh_rename"
    assert record.resolution_id == outcome.resolution.resolution_id
    current = store.get_pointer(PROJECT_ID, "behavior_pay", "current")
    revision = store.get_revision(PROJECT_ID, "behavior_pay", current.revision)
    assert revision.body.id == "behavior_pay"
    assert revision.body.title == "Process card payment"
    assert revision.parent_revisions and revision.origin == "promotion"
    # The resolved item now reconciles by lineage in a later unseeded review.
    later = reviewed("run_later", review.comparison)
    again = _reconcile(store, later)
    assert [c.kind for c in again.candidates] == ["lineage"]
    assert again.candidates[0].status == "reconciled"


def test_split_resolution_requires_choosing_an_item(store) -> None:
    _case, review = _load_case(store, "split")
    run = _reconcile(store, review)
    (split,) = run.candidates
    reviews = StaticReviews()
    reviews.add(review)
    service = ResolutionService(store, reviews, PromotionService(store, reviews, StaticEvidence()))
    with pytest.raises(Exception, match="choose one analyzed item"):
        service.resolve(
            PROJECT_ID, run.reconciliation_id, split.candidate_id, "accept_candidate", actor()
        )
    outcome = service.resolve(
        PROJECT_ID,
        run.reconciliation_id,
        split.candidate_id,
        "accept_candidate",
        actor(),
        comparison_item_id="impact_split_a",
    )
    assert outcome.promotion.project_behavior_id == "behavior_checkout"
    with pytest.raises(Exception, match="already resolved"):
        service.resolve(PROJECT_ID, run.reconciliation_id, split.candidate_id, "dismiss", actor())


def test_decisions_are_typed_per_candidate_kind(store) -> None:
    _case, review = _load_case(store, "missing")
    run = _reconcile(store, review)
    new = next(c for c in run.candidates if c.kind == "new")
    reviews = StaticReviews()
    reviews.add(review)
    service = ResolutionService(store, reviews, PromotionService(store, reviews, StaticEvidence()))
    with pytest.raises(Exception, match="does not apply"):
        service.resolve(PROJECT_ID, run.reconciliation_id, new.candidate_id, "retire", actor())
    outcome = service.resolve(
        PROJECT_ID, run.reconciliation_id, new.candidate_id, "treat_as_new", actor()
    )
    assert outcome.promotion.created_behavior
    assert outcome.promotion.project_behavior_id == "behavior_fresh_export"


class _Advisor:
    def __init__(self, pairs):
        self.pairs = pairs

    def propose(self, persistent, analyzed):
        return self.pairs


def test_model_proposed_candidates_are_advisory_and_cannot_resolve_themselves(store) -> None:
    _case, review = _load_case(store, "missing")
    run = _reconcile(
        store, review, advisory=_Advisor((("behavior_refund", "impact_unrelated", 77),))
    )
    advisory = [c for c in run.candidates if c.advisory]
    assert len(advisory) == 1
    assert advisory[0].status == "ambiguous"
    assert advisory[0].rationale_codes == ("model_proposed",)
    disposition = ReconciliationService(store).disposition(
        PROJECT_ID, ATTACHMENT_ID, review.content_sha, "impact_unrelated"
    )
    assert disposition.kind == "ambiguous"


def test_access_loss_hides_the_attachment_from_reconciliation(store) -> None:
    _case, review = _load_case(store, "exact")
    store.set_attachment_access(ATTACHMENT_ID, "access_lost")
    with pytest.raises(Exception, match="access was lost"):
        _reconcile(store, review)
