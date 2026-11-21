"""Credential-free precision evaluation for behavior-impact analyzers."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from speccircuit_core.models import OperationContext

from .behavior_analysis import BehaviorAnalysisInput, BehaviorAnalyzer
from .behavior_pipeline import build_behavior_comparison


class PrecisionCase(BaseModel):
    """One curated immutable revision comparison and its binary behavior label."""

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    name: str = Field(min_length=1, max_length=200)
    input: BehaviorAnalysisInput
    expected_behavioral: bool
    tags: tuple[str, ...] = ()


class PrecisionOutcome(BaseModel):
    """Analyzer outcome for one corpus case."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    expected_behavioral: bool
    predicted_behavioral: bool
    comparison_status: str


class PrecisionReport(BaseModel):
    """Deterministic binary precision and refactor false-positive measurements."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    case_count: int
    true_positives: int
    false_behavioral_claims: int
    false_negatives: int
    true_negatives: int
    refactor_case_count: int
    refactor_false_behavioral_claims: int
    precision: float
    recall: float
    refactor_false_positive_rate: float
    outcomes: tuple[PrecisionOutcome, ...]


def load_precision_corpus(path: str | Path) -> tuple[PrecisionCase, ...]:
    """Load a strict curated corpus without provider credentials or network access."""

    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or set(payload) != {"schemaVersion", "cases"}:
        raise ValueError("precision corpus must contain only schemaVersion and cases")
    if payload["schemaVersion"] != 1 or not isinstance(payload["cases"], list):
        raise ValueError("unsupported precision corpus schema")
    cases = tuple(PrecisionCase.model_validate(item) for item in payload["cases"])
    names = [case.name for case in cases]
    if not cases or len(names) != len(set(names)):
        raise ValueError("precision corpus must contain uniquely named cases")
    return cases


def evaluate_behavior_precision(
    analyzer: BehaviorAnalyzer,
    cases: tuple[PrecisionCase, ...],
    *,
    max_candidates: int = 8,
) -> PrecisionReport:
    """Measure false behavioral claims, emphasizing cases tagged refactor-only."""

    outcomes: list[PrecisionOutcome] = []
    for index, case in enumerate(cases, start=1):
        comparison = build_behavior_comparison(
            analyzer,
            case.input,
            OperationContext(
                run_id=f"precision-evaluation-{index}",
                actor="precision-evaluation",
                step=1,
            ),
            max_candidates,
        )
        outcomes.append(
            PrecisionOutcome(
                name=case.name,
                expected_behavioral=case.expected_behavioral,
                predicted_behavioral=bool(comparison.behaviors),
                comparison_status=comparison.status,
            )
        )

    true_positives = sum(
        item.expected_behavioral and item.predicted_behavioral for item in outcomes
    )
    false_positives = sum(
        not item.expected_behavioral and item.predicted_behavioral for item in outcomes
    )
    false_negatives = sum(
        item.expected_behavioral and not item.predicted_behavioral for item in outcomes
    )
    true_negatives = sum(
        not item.expected_behavioral and not item.predicted_behavioral for item in outcomes
    )
    refactor_names = {
        case.name for case in cases if "refactor-only" in case.tags
    }
    refactor_false_positives = sum(
        item.name in refactor_names and item.predicted_behavioral for item in outcomes
    )
    predicted_positive = true_positives + false_positives
    actual_positive = true_positives + false_negatives
    refactor_count = len(refactor_names)
    return PrecisionReport(
        case_count=len(cases),
        true_positives=true_positives,
        false_behavioral_claims=false_positives,
        false_negatives=false_negatives,
        true_negatives=true_negatives,
        refactor_case_count=refactor_count,
        refactor_false_behavioral_claims=refactor_false_positives,
        precision=true_positives / predicted_positive if predicted_positive else 1.0,
        recall=true_positives / actual_positive if actual_positive else 1.0,
        refactor_false_positive_rate=(
            refactor_false_positives / refactor_count if refactor_count else 0.0
        ),
        outcomes=tuple(outcomes),
    )


__all__ = [
    "PrecisionCase",
    "PrecisionOutcome",
    "PrecisionReport",
    "evaluate_behavior_precision",
    "load_precision_corpus",
]
