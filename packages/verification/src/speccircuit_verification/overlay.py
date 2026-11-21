"""Verification overlay: exact records keyed by target over one behavior revision.

The overlay is a pure projection of ``NormalizedEvidence``, ``ClaimSupportAssessment``,
``CheckGateDecision``, and an optional human-decision reference. It never infers
coverage: a target with no records has no marker, a repository-wide check appears only
in the behavior-level or ``general`` bucket, and every distinct check, claim-support, and
gate state is preserved as its own label. The overlay changes nothing canonical.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from typing import Literal

from pydantic import Field, model_validator

from speccircuit_core.behavior import BehaviorModel, BehaviorStep, DecisionStep, LoopStep
from speccircuit_core.execution import ContractModel, Identifier, Sha256Hex

from .models import (
    CheckGateDecision,
    CheckKind,
    CheckStatus,
    ClaimKind,
    ClaimSupportAssessment,
    ClaimSupportStatus,
    GateStatus,
    HumanReviewDecisionRef,
    NormalizedEvidence,
    VerificationTarget,
)

OVERLAY_FORMAT_VERSION = "verification_overlay_v1"


def _step_ids(model: BehaviorModel) -> dict[str, BehaviorStep]:
    found: dict[str, BehaviorStep] = {}

    def visit(steps: tuple[BehaviorStep, ...]) -> None:
        for step in steps:
            found[step.id] = step
            if isinstance(step, DecisionStep):
                visit(step.yes)
                visit(step.no)
            elif isinstance(step, LoopStep):
                visit(step.body)

    visit(model.body)
    return found


class EvidenceMarker(ContractModel):
    evidence_id: Identifier
    check_id: Identifier
    template_id: Identifier
    check_kind: CheckKind
    status: CheckStatus
    missing: bool = False
    truncated: bool = False
    digest: Sha256Hex


class AssessmentMarker(ContractModel):
    assessment_id: Identifier
    claim_id: Identifier
    claim_kind: ClaimKind
    status: ClaimSupportStatus
    digest: Sha256Hex


class GateMarker(ContractModel):
    decision_id: Identifier
    scope_key: str = Field(min_length=1, max_length=256)
    status: GateStatus
    digest: Sha256Hex


class TargetMarker(ContractModel):
    """Every record bound to one exact target; present only when a record exists."""

    target: VerificationTarget
    evidence: tuple[EvidenceMarker, ...] = Field(default_factory=tuple)
    assessments: tuple[AssessmentMarker, ...] = Field(default_factory=tuple)

    @model_validator(mode="after")
    def validate_marker(self) -> TargetMarker:
        if not self.evidence and not self.assessments:
            raise ValueError("a target marker requires at least one record")
        return self

    @property
    def states(self) -> tuple[str, ...]:
        """Distinct state labels in deterministic order; never a single collapsed value."""

        labels: list[str] = []
        for marker in self.evidence:
            labels.append(f"check:{marker.status}")
            if marker.missing:
                labels.append("evidence:missing")
            if marker.truncated:
                labels.append("evidence:truncated")
        labels.extend(f"claim:{marker.status}" for marker in self.assessments)
        return tuple(sorted(set(labels)))


class OverlaySummary(ContractModel):
    check_statuses: tuple[tuple[CheckStatus, int], ...] = Field(default_factory=tuple)
    claim_statuses: tuple[tuple[ClaimSupportStatus, int], ...] = Field(default_factory=tuple)
    gate_statuses: tuple[tuple[GateStatus, int], ...] = Field(default_factory=tuple)
    missing_evidence: int = Field(default=0, ge=0, strict=True)
    truncated_evidence: int = Field(default=0, ge=0, strict=True)
    grounded_targets: int = Field(default=0, ge=0, strict=True)
    general_records: int = Field(default=0, ge=0, strict=True)


class VerificationOverlay(ContractModel):
    """Exact verification state over one behavior revision; no coverage is implied."""

    format: Literal["verification_overlay_v1"] = OVERLAY_FORMAT_VERSION
    behavior_id: Identifier
    behavior_revision: Sha256Hex
    request_id: Identifier | None = None
    markers: tuple[TargetMarker, ...] = Field(default_factory=tuple)
    gates: tuple[GateMarker, ...] = Field(default_factory=tuple)
    human_decision: HumanReviewDecisionRef | None = None
    summary: OverlaySummary = Field(default_factory=OverlaySummary)
    authority: Literal["evidence_only"] = "evidence_only"

    @model_validator(mode="after")
    def validate_overlay(self) -> VerificationOverlay:
        keys = [_target_key(marker.target) for marker in self.markers]
        if len(keys) != len(set(keys)):
            raise ValueError("overlay markers must be unique per target")
        for marker in self.markers:
            target = marker.target
            if target.behavior_id != self.behavior_id or (
                target.behavior_revision != self.behavior_revision
            ):
                raise ValueError("overlay marker is bound to another behavior revision")
        return self

    def marker_for(self, target: VerificationTarget) -> TargetMarker | None:
        key = _target_key(target)
        return next((m for m in self.markers if _target_key(m.target) == key), None)

    def marker_for_step(self, step_id: str) -> TargetMarker | None:
        return next(
            (
                m
                for m in self.markers
                if m.target.step_id == step_id and m.target.kind != "decision_branch"
            ),
            None,
        )

    def marker_for_branch(self, decision_id: str, branch: str) -> TargetMarker | None:
        return next(
            (
                m
                for m in self.markers
                if m.target.kind == "decision_branch"
                and m.target.step_id == decision_id
                and m.target.branch == branch
            ),
            None,
        )

    @property
    def behavior_marker(self) -> TargetMarker | None:
        return next((m for m in self.markers if m.target.kind == "behavior"), None)

    @property
    def general_marker(self) -> TargetMarker | None:
        return next((m for m in self.markers if m.target.kind == "general"), None)


def _target_key(target: VerificationTarget) -> str:
    return f"{target.kind}:{target.step_id or ''}:{target.branch or ''}"


def _bind(
    target: VerificationTarget | None, model: BehaviorModel, steps: dict[str, BehaviorStep]
) -> VerificationTarget:
    """Validate that a record target is bound to ``model`` or fold it into ``general``."""

    if target is None:
        return VerificationTarget(
            kind="general", behavior_id=model.id, behavior_revision=model.revision
        )
    if target.behavior_id is None:
        return VerificationTarget(
            kind="general", behavior_id=model.id, behavior_revision=model.revision
        )
    if target.behavior_id != model.id or target.behavior_revision != model.revision:
        raise ValueError("verification target is bound to another behavior revision")
    if target.step_id is not None:
        step = steps.get(target.step_id)
        if step is None:
            raise ValueError("verification target step is absent from the behavior revision")
        if target.kind == "decision_branch" and not isinstance(step, DecisionStep):
            raise ValueError("decision_branch target must name a decision step")
        if target.kind == "loop" and not isinstance(step, LoopStep):
            raise ValueError("loop target must name a loop step")
    return target


def build_verification_overlay(
    model: BehaviorModel,
    *,
    evidence: Sequence[NormalizedEvidence] = (),
    assessments: Sequence[ClaimSupportAssessment] = (),
    decisions: Sequence[CheckGateDecision] = (),
    human_decision: HumanReviewDecisionRef | None = None,
    request_id: str | None = None,
) -> VerificationOverlay:
    """Derive the overlay for one exact behavior revision from exact records only."""

    model = BehaviorModel.model_validate(model)
    steps = _step_ids(model)
    grouped: dict[str, tuple[VerificationTarget, list[EvidenceMarker], list[AssessmentMarker]]] = {}
    request_ids: set[str] = set()

    def bucket(target: VerificationTarget):
        key = _target_key(target)
        if key not in grouped:
            grouped[key] = (target, [], [])
        return grouped[key]

    for item in sorted(evidence, key=lambda e: (e.check_id, e.evidence_id)):
        request_ids.add(item.request_id)
        target = _bind(item.target, model, steps)
        bucket(target)[1].append(
            EvidenceMarker(
                evidence_id=item.evidence_id,
                check_id=item.check_id,
                template_id=item.template_id,
                check_kind=item.check_kind,
                status=item.status,
                missing=item.missing,
                truncated=item.truncated,
                digest=item.digest,
            )
        )
    for item in sorted(assessments, key=lambda a: (a.claim_id, a.assessment_id)):
        request_ids.add(item.request_id)
        target = _bind(item.target, model, steps)
        bucket(target)[2].append(
            AssessmentMarker(
                assessment_id=item.assessment_id,
                claim_id=item.claim_id,
                claim_kind=item.claim_kind,
                status=item.status,
                digest=item.digest,
            )
        )
    gates = tuple(
        GateMarker(
            decision_id=item.decision_id,
            scope_key=item.scope.key,
            status=item.status,
            digest=item.digest,
        )
        for item in sorted(decisions, key=lambda d: (d.scope.key, d.decision_id))
    )
    for item in decisions:
        request_ids.add(item.request_id)
    if request_id is not None:
        request_ids.add(request_id)
    if len(request_ids) > 1:
        raise ValueError("overlay records must belong to one verification request")
    markers = tuple(
        TargetMarker(target=target, evidence=tuple(ev), assessments=tuple(asm))
        for _, (target, ev, asm) in sorted(grouped.items())
    )
    check_counts = Counter(marker.status for m in markers for marker in m.evidence)
    claim_counts = Counter(marker.status for m in markers for marker in m.assessments)
    gate_counts = Counter(marker.status for marker in gates)
    summary = OverlaySummary(
        check_statuses=tuple(sorted(check_counts.items())),
        claim_statuses=tuple(sorted(claim_counts.items())),
        gate_statuses=tuple(sorted(gate_counts.items())),
        missing_evidence=sum(marker.missing for m in markers for marker in m.evidence),
        truncated_evidence=sum(marker.truncated for m in markers for marker in m.evidence),
        grounded_targets=sum(m.target.kind not in {"behavior", "general"} for m in markers),
        general_records=sum(
            len(m.evidence) + len(m.assessments) for m in markers if m.target.kind == "general"
        ),
    )
    return VerificationOverlay(
        behavior_id=model.id,
        behavior_revision=model.revision,
        request_id=next(iter(request_ids), None),
        markers=markers,
        gates=gates,
        human_decision=human_decision,
        summary=summary,
    )


__all__ = [
    "OVERLAY_FORMAT_VERSION",
    "AssessmentMarker",
    "EvidenceMarker",
    "GateMarker",
    "OverlaySummary",
    "TargetMarker",
    "VerificationOverlay",
    "build_verification_overlay",
]
