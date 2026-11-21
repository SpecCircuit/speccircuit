"""One deterministic pass from request and execution result to layered records."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Literal

from pydantic import Field

from speccircuit_core.execution import ContractModel, ExecutionAttempt, ExecutionResult

from .assessment import assess_claims
from .evidence import normalize_evidence
from .gate import decide_gates
from .models import (
    CheckGateDecision,
    CheckPlan,
    ClaimSupportAssessment,
    NormalizedEvidence,
    ReportSummary,
    VerificationPolicy,
    VerificationProfile,
    VerificationRequest,
)
from .planning import plan_checks


class VerificationOutcome(ContractModel):
    """Plan, evidence, assessments, and decisions for one attempt; four separate layers."""

    plan: CheckPlan
    evidence: tuple[NormalizedEvidence, ...] = Field(default_factory=tuple)
    assessments: tuple[ClaimSupportAssessment, ...] = Field(default_factory=tuple)
    decisions: tuple[CheckGateDecision, ...] = Field(default_factory=tuple)
    authority: Literal["evidence_only"] = "evidence_only"

    def decision_for(self, scope_key: str) -> CheckGateDecision | None:
        return next((d for d in self.decisions if d.scope.key == scope_key), None)


def evaluate_attempt(
    request: VerificationRequest,
    profile: VerificationProfile,
    policy: VerificationPolicy,
    attempt: ExecutionAttempt,
    execution: ExecutionResult | None,
    reports: Mapping[str, tuple[ReportSummary, ...]],
    *,
    recorded_at: datetime,
    plan: CheckPlan | None = None,
) -> VerificationOutcome:
    """Plan (or reuse a plan), normalize evidence, assess claims, and decide gates."""

    resolved_plan = plan or plan_checks(request, profile, policy)
    evidence = normalize_evidence(
        request, resolved_plan, attempt, execution, reports, recorded_at=recorded_at
    )
    assessments = assess_claims(
        request,
        evidence,
        policy_digest=policy.digest(),
        recorded_at=recorded_at,
        attempt_id=attempt.attempt_id,
    )
    decisions = decide_gates(
        request,
        policy,
        evidence,
        assessments,
        profile_digest=profile.digest(),
        recorded_at=recorded_at,
        attempt_id=attempt.attempt_id,
    )
    return VerificationOutcome(
        plan=resolved_plan,
        evidence=evidence,
        assessments=assessments,
        decisions=decisions,
    )


__all__ = ["VerificationOutcome", "evaluate_attempt"]
