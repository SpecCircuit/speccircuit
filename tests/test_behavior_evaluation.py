from __future__ import annotations

from pathlib import Path
from typing import Literal

import pytest

from speccircuit_core.behavior import ActionDraftStep, BehaviorDraft, BehaviorModel, SourceRef
from speccircuit_core.models import OperationContext
from speccircuit_pr_review import (
    BehaviorAnalysisInput,
    BehaviorImpactAnalysis,
    BehaviorImpactCandidate,
    evaluate_behavior_precision,
    load_precision_corpus,
)

_CORPUS = (
    Path(__file__).parents[1]
    / "evaluation"
    / "speccircuit"
    / "refactor_precision_v1.json"
)


class CorpusAnalyzer:
    """Credential-free analyzer whose policy can be made precise or deliberately noisy."""

    def __init__(self, *, claim_every_case: bool = False) -> None:
        self.claim_every_case = claim_every_case

    def identify_candidates(
        self, input: BehaviorAnalysisInput, context: OperationContext
    ) -> BehaviorImpactAnalysis:
        del context
        behavioral = input.repository.startswith("behavior/")
        if not behavioral and not self.claim_every_case:
            return BehaviorImpactAnalysis(
                non_behavioral_summary=("No externally observable behavior changed.",)
            )
        path = next(iter(input.head_sources))
        return BehaviorImpactAnalysis(
            candidates=(
                BehaviorImpactCandidate(
                    key="observable-change",
                    title="Observable change",
                    classification="behavior_added",
                    rationale="The fixture represents an observable change.",
                    confidence="high",
                    evidence=(
                        SourceRef(
                            repo_relative_path=path,
                            revision=input.head_sha,
                            start_line=1,
                            role="implementation",
                        ),
                    ),
                ),
            )
        )

    def build_behavior(
        self,
        candidate: BehaviorImpactCandidate,
        input: BehaviorAnalysisInput,
        side: Literal["base", "head"],
        context: OperationContext,
    ) -> BehaviorDraft:
        del candidate, context
        assert side == "head"
        path = next(iter(input.head_sources))
        return BehaviorDraft(
            title="Observable change",
            body=(
                ActionDraftStep(
                    key="observable-step",
                    title="Expose the changed result",
                    source_refs=(
                        SourceRef(
                            repo_relative_path=path,
                            revision=input.head_sha,
                            start_line=1,
                            role="implementation",
                        ),
                    ),
                ),
            ),
        )

    def propose_head_mutation(
        self,
        candidate: BehaviorImpactCandidate,
        base_model: BehaviorModel,
        input: BehaviorAnalysisInput,
        context: OperationContext,
    ):
        del candidate, base_model, input, context
        raise AssertionError("the evaluation fixture emits only added behaviors")


def test_curated_precision_corpus_is_credential_free_and_balanced() -> None:
    cases = load_precision_corpus(_CORPUS)

    assert len(cases) == 6
    assert sum(case.expected_behavioral for case in cases) == 2
    assert sum("refactor-only" in case.tags for case in cases) == 4
    assert all(case.input.base_sha != case.input.head_sha for case in cases)


def test_precision_harness_reports_no_false_refactor_claims_for_precise_analyzer() -> None:
    report = evaluate_behavior_precision(CorpusAnalyzer(), load_precision_corpus(_CORPUS))

    assert report.precision == pytest.approx(1.0)
    assert report.recall == pytest.approx(1.0)
    assert report.false_behavioral_claims == 0
    assert report.refactor_false_behavioral_claims == 0
    assert report.refactor_false_positive_rate == pytest.approx(0.0)


def test_precision_harness_exposes_refactor_false_positives() -> None:
    report = evaluate_behavior_precision(
        CorpusAnalyzer(claim_every_case=True), load_precision_corpus(_CORPUS)
    )

    assert report.true_positives == 2
    assert report.false_behavioral_claims == 4
    assert report.precision == pytest.approx(2 / 6)
    assert report.refactor_false_behavioral_claims == 4
    assert report.refactor_false_positive_rate == pytest.approx(1.0)
