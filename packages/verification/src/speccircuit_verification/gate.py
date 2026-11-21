"""Scoped protected machine gate decisions.

One decision per named protected requirement plus one for the publication scope. A
requirement is ``requirements_satisfied`` only when every check it names produced passing
evidence in this attempt; any failed check blocks it; a policy-denied check denies it;
anything else (unsupported, incomplete, infrastructure error, cancelled, missing) leaves it
``inconclusive``. A supported defect claim at or above the configured severity blocks. The
publication scope composes named requirement decisions and the defect rule; an empty
publication scope is ``inconclusive``, never vacuously satisfied.

``requirements_satisfied`` never accepts semantic behavior, declares defect absence, or
substitutes for the human review decision.
"""

from __future__ import annotations

from datetime import datetime

from .canonical import deterministic_id
from .models import (
    SEVERITY_ORDER,
    CheckGateDecision,
    ClaimSupportAssessment,
    GateScope,
    GateStatus,
    NormalizedEvidence,
    ProtectedRequirement,
    RationaleCode,
    Severity,
    VerificationPolicy,
    VerificationRequest,
    compute_gate_decision_digest,
)


def _supported_defects(
    assessments: tuple[ClaimSupportAssessment, ...], minimum: Severity | None
) -> tuple[ClaimSupportAssessment, ...]:
    if minimum is None:
        return ()
    threshold = SEVERITY_ORDER[minimum]
    return tuple(
        assessment
        for assessment in assessments
        if assessment.claim_kind == "defect"
        and assessment.status == "supported"
        and assessment.severity is not None
        and SEVERITY_ORDER[assessment.severity] >= threshold
    )


def _decision(
    request: VerificationRequest,
    policy: VerificationPolicy,
    *,
    profile_digest: str,
    scope: GateScope,
    status: GateStatus,
    codes: tuple[RationaleCode, ...],
    evidence_ids: tuple[str, ...],
    assessment_ids: tuple[str, ...],
    dependent_decision_ids: tuple[str, ...],
    recorded_at: datetime,
    attempt_id: str | None,
) -> CheckGateDecision:
    evidence_ids = tuple(sorted(set(evidence_ids)))
    assessment_ids = tuple(sorted(set(assessment_ids)))
    dependent_decision_ids = tuple(sorted(set(dependent_decision_ids)))
    values = {
        "decision_id": deterministic_id(
            "gate",
            request.request_id,
            attempt_id,
            scope.key,
            evidence_ids,
            assessment_ids,
            dependent_decision_ids,
        ),
        "request_id": request.request_id,
        "request_digest": request.digest(),
        "attempt_id": attempt_id,
        "scope": scope,
        "status": status,
        "rationale_codes": codes,
        "evidence_ids": evidence_ids,
        "assessment_ids": assessment_ids,
        "dependent_decision_ids": dependent_decision_ids,
        "policy_id": policy.policy_id,
        "policy_version": policy.version,
        "policy_digest": policy.digest(),
        "profile_digest": profile_digest,
        "digest": "0" * 64,
        "recorded_at": recorded_at,
    }
    draft = CheckGateDecision.model_construct(**values)
    values["digest"] = compute_gate_decision_digest(draft)
    return CheckGateDecision(**values)


def decide_requirement(
    request: VerificationRequest,
    policy: VerificationPolicy,
    requirement: ProtectedRequirement,
    evidence: tuple[NormalizedEvidence, ...],
    assessments: tuple[ClaimSupportAssessment, ...],
    *,
    profile_digest: str,
    recorded_at: datetime,
    attempt_id: str | None = None,
) -> CheckGateDecision:
    scope = GateScope(kind="protected_requirement", requirement_id=requirement.requirement_id)
    linked = tuple(
        sorted(
            (item for item in evidence if item.template_id in requirement.template_ids),
            key=lambda item: (item.check_id, item.evidence_id),
        )
    )
    defects = _supported_defects(assessments, requirement.block_on_supported_defect_min_severity)
    codes: list[RationaleCode] = ["check_required_by_requirement"]
    statuses = {item.status for item in linked}
    covered_templates = {item.template_id for item in linked}
    status: GateStatus
    if defects:
        status = "blocked"
        codes.append("gate_requirement_blocked_by_supported_defect")
    if "failed" in statuses:
        status = "blocked"
        codes.append("gate_requirement_blocked_by_failure")
    elif not defects and "policy_denied" in statuses:
        status = "policy_denied"
        codes.append("gate_requirement_policy_denied")
    elif not defects and (not linked or covered_templates != set(requirement.template_ids)):
        status = "inconclusive"
        codes.append("gate_requirement_evidence_missing")
    elif not defects and statuses == {"passed"}:
        status = "requirements_satisfied"
        codes.append("gate_requirement_satisfied")
    elif not defects:
        status = "inconclusive"
        codes.append("gate_requirement_inconclusive")
    for item in linked:
        for code in item.rationale_codes:
            if (
                code
                in {
                    "check_unsupported",
                    "check_incomplete",
                    "infrastructure_error",
                    "cancelled",
                    "report_missing",
                    "report_truncated",
                    "output_truncated",
                }
                and code not in codes
            ):
                codes.append(code)
    return _decision(
        request,
        policy,
        profile_digest=profile_digest,
        scope=scope,
        status=status,
        codes=tuple(codes),
        evidence_ids=tuple(item.evidence_id for item in linked),
        assessment_ids=tuple(item.assessment_id for item in defects),
        dependent_decision_ids=(),
        recorded_at=recorded_at,
        attempt_id=attempt_id,
    )


def decide_publication(
    request: VerificationRequest,
    policy: VerificationPolicy,
    requirement_decisions: tuple[CheckGateDecision, ...],
    assessments: tuple[ClaimSupportAssessment, ...],
    *,
    profile_digest: str,
    recorded_at: datetime,
    attempt_id: str | None = None,
) -> CheckGateDecision:
    scope = GateScope(kind="publication")
    rule = policy.publication
    by_requirement = {
        decision.scope.requirement_id: decision
        for decision in requirement_decisions
        if decision.scope.kind == "protected_requirement"
    }
    required = tuple(
        by_requirement[requirement_id]
        for requirement_id in rule.required_requirement_ids
        if requirement_id in by_requirement
    )
    defects = _supported_defects(assessments, rule.block_on_supported_defect_min_severity)
    codes: list[RationaleCode] = []
    status: GateStatus
    if not rule.required_requirement_ids and rule.block_on_supported_defect_min_severity is None:
        status = "inconclusive"
        codes.append("gate_no_requirements_in_scope")
    else:
        statuses = {decision.status for decision in required}
        missing = len(required) != len(rule.required_requirement_ids)
        if defects:
            status = "blocked"
            codes.append("gate_publication_blocked_by_supported_defect")
        elif "blocked" in statuses:
            status = "blocked"
            codes.append("gate_publication_requirement_not_satisfied")
        elif "policy_denied" in statuses:
            status = "policy_denied"
            codes.append("gate_publication_requirement_not_satisfied")
        elif missing or "inconclusive" in statuses:
            status = "inconclusive"
            codes.append("gate_publication_requirement_not_satisfied")
        elif not rule.required_requirement_ids:
            # Only the defect rule is in scope and no supported defect reached it. That
            # is not evidence of anything except the absence of a blocking assessment.
            status = "inconclusive"
            codes.append("gate_no_requirements_in_scope")
        else:
            status = "requirements_satisfied"
            codes.append("gate_requirement_satisfied")
    return _decision(
        request,
        policy,
        profile_digest=profile_digest,
        scope=scope,
        status=status,
        codes=tuple(codes),
        evidence_ids=tuple(
            evidence_id for decision in required for evidence_id in decision.evidence_ids
        ),
        assessment_ids=tuple(item.assessment_id for item in defects),
        dependent_decision_ids=tuple(decision.decision_id for decision in required),
        recorded_at=recorded_at,
        attempt_id=attempt_id,
    )


def decide_gates(
    request: VerificationRequest,
    policy: VerificationPolicy,
    evidence: tuple[NormalizedEvidence, ...],
    assessments: tuple[ClaimSupportAssessment, ...],
    *,
    profile_digest: str,
    recorded_at: datetime,
    attempt_id: str | None = None,
) -> tuple[CheckGateDecision, ...]:
    """Decide every requirement scope, then the publication scope, deterministically."""

    if policy.digest() != request.policy_digest:
        raise ValueError("policy does not match the request")
    requirement_decisions = tuple(
        decide_requirement(
            request,
            policy,
            requirement,
            evidence,
            assessments,
            profile_digest=profile_digest,
            recorded_at=recorded_at,
            attempt_id=attempt_id,
        )
        for requirement in policy.requirements
    )
    publication = decide_publication(
        request,
        policy,
        requirement_decisions,
        assessments,
        profile_digest=profile_digest,
        recorded_at=recorded_at,
        attempt_id=attempt_id,
    )
    return (*requirement_decisions, publication)


__all__ = ["decide_gates", "decide_publication", "decide_requirement"]
