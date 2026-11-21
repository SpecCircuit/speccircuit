"""Explicit promotion into persistent history and identity-seeded analysis."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from speccircuit_core.behavior import (
    BehaviorDraft,
    BehaviorModel,
    OutcomeDraftStep,
    SourceRef,
    UpdateStepCommand,
)
from speccircuit_core.models import ChangedFile, OperationContext, PRDiff
from speccircuit_core.program import (
    EvidenceReference,
    PromotionRequest,
    RepositoryIdentity,
    SnapshotCoverage,
)
from speccircuit_pr_review import (
    BehaviorAnalysisInput,
    BehaviorImpactAnalysis,
    BehaviorImpactCandidate,
    BehaviorSeed,
    HeadMutationProposal,
    build_behavior_comparison_with_provenance,
)
from speccircuit_program.promotion import PromotionRefused, PromotionService
from speccircuit_program.reconciliation import ReconciliationService
from support.program_fakes import StaticEvidence, StaticReviews
from support.program_fixtures import (
    ATTACHMENT_ID,
    BASE_SHA,
    BEHAVIOR_ID,
    HEAD_SHA,
    PROJECT_ID,
    actor,
    attachment,
    comparison_item,
    make_comparison,
    payment_behavior,
    project,
    retitled,
    reviewed,
)
from support.program_stores import STORE_FACTORIES

_ROOT = Path(__file__).parents[1]
EVIDENCE = (
    EvidenceReference(
        kind="gate_decision", record_id="gate_1", digest="e" * 64, status="requirements_satisfied"
    ),
    EvidenceReference(
        kind="claim_assessment", record_id="assess_1", digest="f" * 64, status="supported"
    ),
)


@pytest.fixture(params=sorted(STORE_FACTORIES))
def store(request, tmp_path):
    return STORE_FACTORIES[request.param](tmp_path)


def _attached(store):
    with store.transaction():
        store.create_project(project())
        store.add_attachment(attachment(access_status="verified"))
    return store


def _first_review():
    before = payment_behavior(revision=BASE_SHA)
    after = retitled(payment_behavior(revision=HEAD_SHA), "step_charge", "Charge card gateway")
    return reviewed(
        "run_1", make_comparison([comparison_item("impact_pay", before=before, after=after)])
    )


def _service(store, *reviews_, evidence=None, writes_enabled=True):
    reviews = StaticReviews()
    for review in reviews_:
        reviews.add(review)
    evidence = evidence or StaticEvidence()
    return PromotionService(store, reviews, evidence, writes_enabled=writes_enabled), evidence


def _request(review, *, item="impact_pay", promotion_id="prm_1", **fields) -> PromotionRequest:
    return PromotionRequest(
        promotion_id=promotion_id,
        project_id=PROJECT_ID,
        attachment_id=ATTACHMENT_ID,
        run_id=review.run_id,
        comparison_content_sha=review.content_sha,
        comparison_item_id=item,
        actor=actor(),
        **fields,
    )


def test_first_promotion_records_revision_lineage_actor_and_pinned_evidence(store) -> None:
    _attached(store)
    review = _first_review()
    evidence = StaticEvidence()
    evidence.set("run_1", "impact_pay", EVIDENCE)
    service, _ = _service(store, review, evidence=evidence)

    record = service.promote(_request(review))

    assert record.created_behavior and record.project_behavior_id == BEHAVIOR_ID
    assert record.comparison_content_sha == review.content_sha
    assert record.source_behavior_id == BEHAVIOR_ID
    assert record.evidence_refs == EVIDENCE
    current = store.get_pointer(PROJECT_ID, BEHAVIOR_ID, "current")
    assert current.version == 1
    revision = store.get_revision(PROJECT_ID, BEHAVIOR_ID, current.revision)
    assert revision.origin == "promotion" and revision.promotion_id == "prm_1"
    assert revision.source_git_revision == HEAD_SHA
    assert revision.source_comparison_sha == review.content_sha
    assert revision.actor.operator_id == "operator.alice"
    assert revision.evidence_refs == EVIDENCE
    assert revision.body == review.comparison.behaviors[0].after
    events = [e.event_type for e in store.list_events(PROJECT_ID)]
    assert events == ["promotion_recorded", "pointer_moved"]


def test_later_review_appends_a_child_revision_and_keeps_the_original(store) -> None:
    _attached(store)
    first = _first_review()
    evidence = StaticEvidence()
    evidence.set("run_1", "impact_pay", EVIDENCE)
    service, _ = _service(store, first, evidence=evidence)
    original = service.promote(_request(first))

    promoted = store.get_revision(PROJECT_ID, BEHAVIOR_ID, original.behavior_revision).body
    later_after = retitled(promoted, "step_done", "Return signed receipt")
    second = reviewed(
        "run_2",
        make_comparison(
            [comparison_item("impact_pay2", before=promoted, after=later_after)],
            base_sha=HEAD_SHA,
            head_sha="d" * 40,
            comparison_id="comparison_second",
        ),
    )
    reviews = StaticReviews()
    reviews.add(first)
    reviews.add(second)
    service = PromotionService(store, reviews, evidence)
    with pytest.raises(PromotionRefused) as refused:
        service.promote(_request(second, item="impact_pay2", promotion_id="prm_2"))
    assert refused.value.code == "reconciliation_required"
    run = ReconciliationService(store).reconcile(
        PROJECT_ID, ATTACHMENT_ID, second.comparison, content_sha=second.content_sha, run_id="run_2"
    )
    assert [c.kind for c in run.candidates] == ["exact"]
    child = service.promote(_request(second, item="impact_pay2", promotion_id="prm_2"))

    assert child.parent_revision == original.behavior_revision
    history = store.list_revisions(PROJECT_ID, BEHAVIOR_ID)
    assert [r.behavior_revision for r in history] == [
        original.behavior_revision,
        child.behavior_revision,
    ]
    first_record = store.get_revision(PROJECT_ID, BEHAVIOR_ID, original.behavior_revision)
    assert first_record.evidence_refs == EVIDENCE
    assert first_record.source_comparison_sha == first.content_sha
    assert store.get_promotion(PROJECT_ID, "prm_1") == original


def test_promotion_is_refused_for_failed_unknown_absent_mismatched_and_lost(store) -> None:
    _attached(store)
    good = _first_review()
    failed = reviewed("run_failed", make_comparison([], status="failed"))
    added = reviewed(
        "run_added",
        make_comparison(
            [comparison_item("impact_new", before=None, after=good.comparison.behaviors[0].after)]
        ),
    )
    foreign = reviewed(
        "run_foreign",
        good.comparison,
        repository=RepositoryIdentity(
            provider_kind="github", host="github.com", repository_key="other/repo"
        ),
    )
    service, _ = _service(store, good, failed, added, foreign)
    cases = [
        (_request(failed, item="impact_pay"), "comparison_failed"),
        (_request(good, item="impact_missing"), "unknown_item"),
        (_request(added, item="impact_new", side="before"), "side_absent"),
        (_request(foreign), "repository_mismatch"),
        (
            _request(good, promotion_id="prm_x").model_copy(
                update={"comparison_content_sha": "0" * 64}
            ),
            "comparison_mismatch",
        ),
    ]
    for request, code in cases:
        with pytest.raises(PromotionRefused) as refused:
            service.promote(request)
        assert refused.value.code == code
    disabled, _ = _service(store, good, writes_enabled=False)
    with pytest.raises(PromotionRefused) as refused:
        disabled.promote(_request(good))
    assert refused.value.code == "writes_disabled"
    store.set_attachment_access(ATTACHMENT_ID, "access_lost")
    with pytest.raises(PromotionRefused) as refused:
        service.promote(_request(good))
    assert refused.value.code == "access_lost"
    assert store.list_behaviors(PROJECT_ID) == ()
    assert store.list_events(PROJECT_ID) == ()


def test_partial_comparison_items_promote_with_their_coverage_digest(store) -> None:
    _attached(store)
    review = _first_review()
    coverage = SnapshotCoverage(
        requested_paths=1, collected_paths=("src/payment.py",), file_limit_reached=True
    )
    partial = reviewed(
        "run_partial",
        make_comparison(review.comparison.behaviors, status="partial"),
        coverage=coverage,
    )
    service, _ = _service(store, partial)
    record = service.promote(_request(partial))
    assert record.comparison_status == "partial"
    assert record.coverage_digest == coverage.digest
    assert store.get_coverage(coverage.digest) == coverage


def test_promotion_ids_are_idempotent_and_cannot_be_reused(store) -> None:
    _attached(store)
    review = _first_review()
    service, _ = _service(store, review)
    first = service.promote(_request(review))
    assert service.promote(_request(review)) == first
    assert len(store.list_events(PROJECT_ID)) == 2
    with pytest.raises(PromotionRefused):
        service.promote(_request(review, side="before"))


def test_promotion_to_desired_leaves_current_untouched(store) -> None:
    _attached(store)
    review = _first_review()
    service, _ = _service(store, review)
    service.promote(_request(review, target_pointer="desired"))
    assert store.get_pointer(PROJECT_ID, BEHAVIOR_ID, "current") is None
    assert store.get_pointer(PROJECT_ID, BEHAVIOR_ID, "desired").version == 1


def test_promotion_makes_no_model_call() -> None:
    module = _ROOT / "packages" / "program" / "src" / "speccircuit_program" / "promotion.py"
    imported = {
        node.module or ""
        for node in ast.walk(ast.parse(module.read_text()))
        if isinstance(node, ast.ImportFrom)
    }
    assert not any("llm" in name or "provider" in name or "runtime" in name for name in imported)


# Identity-seeded analysis ------------------------------------------------------------
_SOURCE = "\n".join(f"line {number}" for number in range(1, 31)) + "\n"


def _ref(revision: str) -> SourceRef:
    return SourceRef(
        repo_relative_path="src/payment.py",
        revision=revision,
        start_line=10,
        end_line=20,
        symbol="pay",
        role="implementation",
    )


def _refresh(model: BehaviorModel, revision: str, prefix: str) -> list[UpdateStepCommand]:
    from support.program_fixtures import _walk

    patch_field = {
        "action": "action",
        "decision": "decision",
        "loop": "loop",
        "call": "call",
        "outcome": "outcome",
    }
    return [
        UpdateStepCommand.model_validate(
            {
                "commandId": f"{prefix}-{index}",
                "stepId": step.id,
                "patch": {
                    "stepType": patch_field[step.type],
                    "sourceRefs": [_ref(revision).model_dump(by_alias=True)],
                },
            }
        )
        for index, step in enumerate(_walk(model.body))
    ]


class _FreshAnalyzer:
    """Analyzer without the seeding capability."""

    def __init__(self, *, change_head: bool = True) -> None:
        self.change_head = change_head

    def identify_candidates(self, input, context):
        return BehaviorImpactAnalysis(
            candidates=(
                BehaviorImpactCandidate(
                    key="pay",
                    title="Process payment",
                    classification="behavior_modified",
                    rationale="Payment flow changed.",
                    confidence="high",
                    evidence=(_ref(input.base_sha), _ref(input.head_sha)),
                ),
            )
        )

    def build_behavior(self, candidate, input, side, context):
        return BehaviorDraft(
            title="Process payment",
            body=(OutcomeDraftStep(title="Return receipt", source_refs=(_ref(input.base_sha),)),),
        )

    def propose_head_mutation(self, candidate, base_model, input, context):
        commands = _refresh(base_model, input.head_sha, "head")
        if self.change_head:
            target = (
                "step_charge"
                if "step_charge" in {c.step_id for c in commands}
                else base_model.body[0].id
            )
            step_type = "call" if target == "step_charge" else base_model.body[0].type
            commands.append(
                UpdateStepCommand.model_validate(
                    {
                        "commandId": "head-change",
                        "stepId": target,
                        "patch": {"stepType": step_type, "title": "Charge card gateway"},
                    }
                )
            )
        return HeadMutationProposal(
            base_behavior_revision=base_model.revision,
            commands=tuple(commands),
            summary="Charge step renamed.",
            confidence="high",
        )


class _SeedingAnalyzer(_FreshAnalyzer):
    def propose_seeded_base(self, candidate, seed, input, context):
        return HeadMutationProposal(
            base_behavior_revision=seed.revision,
            commands=tuple(_refresh(seed, input.base_sha, "seed")),
            summary="Base still matches the promoted behavior.",
            confidence="high",
        )


def _analysis_input() -> BehaviorAnalysisInput:
    return BehaviorAnalysisInput(
        repository="acme/payments",
        base_sha=BASE_SHA,
        head_sha=HEAD_SHA,
        diff=PRDiff(
            text="diff --git a/src/payment.py b/src/payment.py\n",
            files=(ChangedFile(path="src/payment.py"),),
        ),
        base_sources={"src/payment.py": _SOURCE},
        head_sources={"src/payment.py": _SOURCE},
    )


def _context() -> OperationContext:
    return OperationContext(run_id="run_seeded", actor="behavior-analyzer")


def test_seeded_review_reproduces_the_promoted_revision_and_preserves_step_ids() -> None:
    seed = payment_behavior(revision="c" * 40)
    result = build_behavior_comparison_with_provenance(
        _SeedingAnalyzer(),
        _analysis_input(),
        _context(),
        8,
        seeds=(BehaviorSeed(project_behavior_id=seed.id, model=seed),),
    )
    (item,) = result.comparison.behaviors
    assert result.seeding == {item.id: "seeded"}
    assert item.before.id == seed.id
    assert item.before.revision == seed.revision
    from support.program_fixtures import _walk

    before_ids = {step.id for step in _walk(item.before.body)}
    after_ids = {step.id for step in _walk(item.after.body)}
    assert before_ids == after_ids == {step.id for step in _walk(seed.body)}
    assert [c.type for c in item.diff.changes] == ["step_changed"]


def test_seeding_failure_falls_back_to_fresh_analysis_and_is_recorded() -> None:
    seed = payment_behavior(revision="c" * 40)
    result = build_behavior_comparison_with_provenance(
        _FreshAnalyzer(),
        _analysis_input(),
        _context(),
        8,
        seeds=(BehaviorSeed(project_behavior_id=seed.id, model=seed),),
    )
    (item,) = result.comparison.behaviors
    assert result.seeding == {item.id: "seeding_failed"}
    assert item.before.id != seed.id


def test_unseeded_runs_report_no_seeding_and_are_unchanged() -> None:
    plain = build_behavior_comparison_with_provenance(
        _FreshAnalyzer(), _analysis_input(), _context(), 8
    )
    assert plain.seeding == {}
    again = build_behavior_comparison_with_provenance(
        _SeedingAnalyzer(), _analysis_input(), _context(), 8
    )
    assert again.comparison == plain.comparison
