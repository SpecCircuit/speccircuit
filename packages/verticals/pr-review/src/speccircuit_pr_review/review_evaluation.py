"""Measure review findings against a person's judgement, not against intuition.

A *case* is one pull request at exact revisions plus every review run of it worth
comparing: the run exported from production and the replays made since, each with the
findings it reported. A maintainer labels each finding ``accepted``, ``rejected``, or
``duplicate``, and links accepted ones to the defects they found. The expected defects
live in a separate file next to the case (``<case>.expected.json``) so that nothing a
replay reads can see them, and a case counts toward recall only once its ground truth is
marked complete.

``score_cases`` reports, per cohort (the models and profile a run used) and per finding
category:

- accepted precision: accepted / (accepted + rejected), unlabelled findings excluded and
  label coverage reported beside it;
- correct-fix rate: of the accepted findings that proposed an edit and whose edit a
  person judged, the share judged ``correct``, with fix coverage reported beside it. A
  finding can name a real defect and still propose an edit that does not work;
- known-defect recall: expected defects some finding matched, over cases whose ground
  truth is complete only;
- duplicate rate, complete-report rate, and cost per accepted finding.

A metric whose denominator is zero is ``None``, never 0 or 1.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from speccircuit_core.events import Event, EventType

CASE_SCHEMA_VERSION = 1
FindingLabel = Literal["unreviewed", "accepted", "rejected", "duplicate"]
LABELS: tuple[str, ...] = ("unreviewed", "accepted", "rejected", "duplicate")
FixLabel = Literal["unreviewed", "correct", "wrong"]
FIX_LABELS: tuple[str, ...] = ("unreviewed", "correct", "wrong")


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CaseFinding(_Model):
    id: str
    category: str
    severity: str
    anchor: str | None = None
    summary: str
    label: FindingLabel = "unreviewed"
    # Expected-defect ids an accepted finding found.
    matches: list[str] = Field(default_factory=list)
    note: str | None = None
    # Whether the finding proposed an edit; None in a case exported before this was kept.
    suggests_change: bool | None = None
    # A person's verdict on that edit, kept only for an accepted finding: applied as
    # written, does it fix the defect and pass the repository's own checks?
    fix: FixLabel = "unreviewed"


class CaseRun(_Model):
    run_id: str
    source: Literal["export", "replay"]
    models: list[str] = Field(default_factory=list)
    profile: str | None = None
    profile_sha: str | None = None
    status: str
    complete: bool | None = None
    gaps: list[str] = Field(default_factory=list)
    withheld: int = 0
    cost: float = 0.0
    cost_source: str | None = None
    findings: list[CaseFinding] = Field(default_factory=list)

    @property
    def cohort(self) -> str:
        models = "+".join(sorted(set(self.models))) or "unknown-model"
        return f"{models} · {self.profile or 'built-in'}@{(self.profile_sha or '-')[:12]}"


class EvaluationCase(_Model):
    schema_version: int = CASE_SCHEMA_VERSION
    name: str
    pr_url: str
    source_revision: str
    target_revision: str
    review_profile: str | None = None
    runs: list[CaseRun] = Field(default_factory=list)


class ExpectedDefect(_Model):
    id: str
    description: str
    anchor: str | None = None
    category: str | None = None


class ExpectedDefects(_Model):
    schema_version: int = CASE_SCHEMA_VERSION
    ground_truth_complete: bool = False
    expected_defects: list[ExpectedDefect] = Field(default_factory=list)


def expected_path(case_path: Path) -> Path:
    name = case_path.name.removesuffix(".json")
    return case_path.with_name(f"{name}.expected.json")


def load_case(path: Path) -> EvaluationCase:
    return EvaluationCase.model_validate_json(path.read_text(encoding="utf-8"))


def load_expected(case_path: Path) -> ExpectedDefects | None:
    path = expected_path(case_path)
    if not path.exists():
        return None
    return ExpectedDefects.model_validate_json(path.read_text(encoding="utf-8"))


def save_json(path: Path, model: BaseModel) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(model.model_dump(mode="json"), indent=2, ensure_ascii=False)
    path.write_text(text + "\n", encoding="utf-8")


def _step_outputs(events: Sequence[Event]) -> dict[str, Mapping[str, Any]]:
    outputs: dict[str, Mapping[str, Any]] = {}
    for event in events:
        if str(event.type) == EventType.STEP_COMPLETED:
            output = event.payload.get("output")
            name = event.payload.get("name")
            if isinstance(name, str) and isinstance(output, Mapping):
                outputs[name] = output
    return outputs


def _inputs(events: Sequence[Event]) -> Mapping[str, Any]:
    for event in events:
        if str(event.type) in {EventType.RUN_ADMITTED, EventType.RUN_STARTED}:
            inputs = event.payload.get("inputs")
            if isinstance(inputs, Mapping):
                return inputs
    raise ValueError("the run has no recorded inputs")


def case_run(
    run_id: str, events: Iterable[Event], *, source: Literal["export", "replay"]
) -> CaseRun:
    """One run's reported findings and outcome, read from its event log."""

    recorded = list(events)
    outputs = _step_outputs(recorded)
    review = next(
        (
            event.payload
            for event in reversed(recorded)
            if str(event.type) == EventType.REVIEW_RESULT
        ),
        None,
    )
    code_review = outputs.get("Code review", {})
    profile = code_review.get("review_profile")
    profile_name = profile.get("name") if isinstance(profile, Mapping) else None
    profile_sha = profile.get("sha") if isinstance(profile, Mapping) else None
    units = code_review.get("review_units")
    models = sorted(
        {
            str(unit["model"])
            for unit in (units if isinstance(units, list) else [])
            if isinstance(unit, Mapping) and unit.get("model")
        }
    )
    cost = 0.0
    sources: set[str] = set()
    for event in recorded:
        if str(event.type) == EventType.TOKENS_USED:
            cost += float(event.cost or 0.0)
            source_name = event.payload.get("cost_source")
            if isinstance(source_name, str):
                sources.add(source_name)
    findings = []
    for index, finding in enumerate((review or {}).get("findings", [])):
        if not isinstance(finding, Mapping):
            continue
        summary = finding.get("summary") or str(finding.get("explanation", "")).split("\n")[0]
        findings.append(
            CaseFinding(
                id=f"{run_id[:8]}-{index + 1}",
                category=str(finding.get("category", "")),
                severity=str(finding.get("severity", "")),
                anchor=finding.get("anchor") or finding.get("file"),
                summary=str(summary)[:600],
                suggests_change=bool(finding.get("suggested_change")),
            )
        )
    terminal = next(
        (
            str(event.type)
            for event in reversed(recorded)
            if str(event.type) in {EventType.RUN_COMPLETED, EventType.RUN_FAILED}
        ),
        "incomplete",
    )
    gaps = code_review.get("gaps")
    withheld = (review or {}).get("withheld")
    return CaseRun(
        run_id=run_id,
        source=source,
        models=models,
        profile=profile_name if isinstance(profile_name, str) else None,
        profile_sha=profile_sha if isinstance(profile_sha, str) else None,
        status=terminal,
        complete=code_review.get("complete") if "complete" in code_review else None,
        gaps=[str(gap.get("code")) for gap in gaps if isinstance(gap, Mapping)]
        if isinstance(gaps, list)
        else [],
        withheld=len(withheld) if isinstance(withheld, list) else 0,
        cost=round(cost, 6),
        cost_source=(
            "unavailable"
            if "unavailable" in sources or not sources
            else "provider"
            if sources == {"provider"}
            else "configured"
        ),
        findings=findings,
    )


def new_case(name: str, run_id: str, events: Iterable[Event]) -> EvaluationCase:
    """A case for the pull request one run reviewed, holding that run as its export."""

    recorded = list(events)
    inputs = _inputs(recorded)
    metadata = _step_outputs(recorded).get("Collect PR Metadata", {})
    source = metadata.get("source_revision")
    target = metadata.get("target_revision")
    if not isinstance(source, str) or not isinstance(target, str):
        raise ValueError("the run never pinned its revisions; it cannot be replayed")
    profile = inputs.get("review_profile")
    return EvaluationCase(
        name=name,
        pr_url=str(inputs["pr_url"]),
        source_revision=source,
        target_revision=target,
        review_profile=profile if isinstance(profile, str) else None,
        runs=[case_run(run_id, recorded, source="export")],
    )


def label_finding(
    case: EvaluationCase,
    finding_id: str,
    label: FindingLabel,
    *,
    matches: Sequence[str] = (),
    note: str | None = None,
    fix: FixLabel | None = None,
) -> EvaluationCase:
    for run in case.runs:
        for finding in run.findings:
            if finding.id == finding_id:
                if fix in ("correct", "wrong") and finding.suggests_change is False:
                    raise ValueError(f"finding {finding_id} proposed no change to judge")
                finding.label = label
                finding.matches = list(matches) if label == "accepted" else []
                finding.fix = fix if fix and label == "accepted" else "unreviewed"
                finding.note = note
                return case
    raise KeyError(f"no finding {finding_id} in case {case.name}")


def _ratio(numerator: float, denominator: float) -> float | None:
    return None if denominator == 0 else round(numerator / denominator, 4)


def _empty() -> dict[str, Any]:
    return {
        "runs": 0,
        "complete_runs": 0,
        "findings": 0,
        "labels": {label: 0 for label in LABELS},
        "fixes": {label: 0 for label in FIX_LABELS},
        "cost": 0.0,
        "expected": 0,
        "found": 0,
    }


def _metrics(totals: Mapping[str, Any]) -> dict[str, Any]:
    labels = totals["labels"]
    judged = labels["accepted"] + labels["rejected"]
    fixes = totals["fixes"]
    judged_fixes = fixes["correct"] + fixes["wrong"]
    return {
        "runs": totals["runs"],
        "findings": totals["findings"],
        "labels": dict(labels),
        "label_coverage": _ratio(totals["findings"] - labels["unreviewed"], totals["findings"]),
        "accepted_precision": _ratio(labels["accepted"], judged),
        "fixes": dict(fixes),
        "fix_coverage": _ratio(judged_fixes, sum(fixes.values())),
        "correct_fix_rate": _ratio(fixes["correct"], judged_fixes),
        "duplicate_rate": _ratio(labels["duplicate"], totals["findings"]),
        "known_defect_recall": _ratio(totals["found"], totals["expected"]),
        "complete_report_rate": _ratio(totals["complete_runs"], totals["runs"]),
        "cost": round(totals["cost"], 4),
        "cost_per_accepted": _ratio(totals["cost"], labels["accepted"]),
    }


def score_cases(
    cases: Sequence[tuple[EvaluationCase, ExpectedDefects | None]],
) -> dict[str, Any]:
    """Metrics per cohort, and per category within each cohort."""

    cohorts: dict[str, dict[str, Any]] = defaultdict(_empty)
    categories: dict[str, dict[str, dict[str, Any]]] = defaultdict(lambda: defaultdict(_empty))
    for case, expected in cases:
        complete_truth = expected is not None and expected.ground_truth_complete
        expected_ids = (
            {defect.id for defect in expected.expected_defects} if complete_truth else set()
        )
        for run in case.runs:
            totals = cohorts[run.cohort]
            totals["runs"] += 1
            totals["complete_runs"] += bool(run.complete)
            totals["cost"] += run.cost
            found: set[str] = set()
            for finding in run.findings:
                # An accepted finding with an edit to judge: one it is known to have
                # proposed, or one a person already gave a verdict on.
                proposes_fix = finding.label == "accepted" and (
                    bool(finding.suggests_change) or finding.fix != "unreviewed"
                )
                for bucket in (totals, categories[run.cohort][finding.category]):
                    bucket["findings"] += 1
                    bucket["labels"][finding.label] += 1
                    bucket["fixes"][finding.fix] += proposes_fix
                if finding.label == "accepted":
                    found.update(set(finding.matches) & expected_ids)
            totals["expected"] += len(expected_ids)
            totals["found"] += len(found)
    return {
        "cases": len(cases),
        "cases_with_complete_ground_truth": sum(
            1
            for _case, expected in cases
            if expected is not None and expected.ground_truth_complete
        ),
        "cohorts": {
            cohort: {
                **_metrics(totals),
                "by_category": {
                    name: {
                        key: value
                        for key, value in _metrics(bucket).items()
                        if key
                        in {
                            "findings",
                            "labels",
                            "accepted_precision",
                            "fixes",
                            "correct_fix_rate",
                            "duplicate_rate",
                        }
                    }
                    for name, bucket in sorted(categories[cohort].items())
                },
            }
            for cohort, totals in sorted(cohorts.items())
        },
    }


__all__ = [
    "CASE_SCHEMA_VERSION",
    "CaseFinding",
    "CaseRun",
    "EvaluationCase",
    "ExpectedDefect",
    "ExpectedDefects",
    "case_run",
    "expected_path",
    "label_finding",
    "load_case",
    "load_expected",
    "new_case",
    "save_json",
    "score_cases",
]
