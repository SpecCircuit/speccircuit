"""Deterministic claim-support assessment from normalized evidence.

Rules (product-owned, no LLM in the loop):

* A ``defect`` claim is supported by a linked ``reproduction`` check that *failed* and
  contradicted by a linked ``reproduction`` check that *passed*. Regression, static, and
  generic checks neither support nor contradict a defect claim: a passing suite does not
  prove defect absence.
* A ``conformance`` claim is supported by any linked check that passed and contradicted
  by any linked check that failed.
* Any other evidence state (unsupported, incomplete, infrastructure error, policy denied,
  cancelled, queued, running) contributes ``inconclusive``.
* Mixed support and contradiction stays ``inconclusive`` with a conflict code; decisive
  evidence missing entirely stays ``inconclusive``.

No outcome asserts semantic truth, behavior conformance, defect absence, or acceptance.
"""

from __future__ import annotations

from datetime import datetime

from .canonical import deterministic_id
from .models import (
    ClaimSupportAssessment,
    ClaimSupportStatus,
    EvidenceContribution,
    EvidenceContributionKind,
    NormalizedEvidence,
    RationaleCode,
    VerificationClaim,
    VerificationRequest,
    compute_assessment_digest,
)


def contribution_for(
    claim: VerificationClaim, evidence: NormalizedEvidence
) -> EvidenceContributionKind:
    """Classify one evidence record's contribution to one claim."""

    if evidence.status not in {"passed", "failed"}:
        return "inconclusive"
    if claim.kind == "defect":
        if evidence.check_kind != "reproduction":
            return "inconclusive"
        return "supports" if evidence.status == "failed" else "contradicts"
    return "supports" if evidence.status == "passed" else "contradicts"


def assess_claim(
    request: VerificationRequest,
    claim: VerificationClaim,
    evidence: tuple[NormalizedEvidence, ...],
    *,
    policy_digest: str,
    recorded_at: datetime,
    attempt_id: str | None = None,
) -> ClaimSupportAssessment:
    """Assess one claim against the evidence linked to it for one attempt."""

    linked = tuple(
        sorted(
            (item for item in evidence if claim.claim_id in item.claim_ids),
            key=lambda item: (item.check_id, item.evidence_id),
        )
    )
    contributions = tuple(
        EvidenceContribution(
            evidence_id=item.evidence_id,
            check_id=item.check_id,
            check_kind=item.check_kind,
            check_status=item.status,
            contribution=contribution_for(claim, item),
        )
        for item in linked
    )
    supports = [c for c in contributions if c.contribution == "supports"]
    contradicts = [c for c in contributions if c.contribution == "contradicts"]
    codes: list[RationaleCode] = []
    status: ClaimSupportStatus
    if not contributions:
        status = "inconclusive"
        codes.append("claim_inconclusive_no_evidence")
    elif supports and contradicts:
        status = "inconclusive"
        codes.append("claim_inconclusive_conflicting_evidence")
    elif supports:
        status = "supported"
        codes.append(
            "claim_supported_by_reproduction"
            if claim.kind == "defect"
            else "claim_supported_by_conformance"
        )
    elif contradicts:
        status = "contradicted"
        codes.append(
            "claim_contradicted_by_counterexample"
            if claim.kind == "defect"
            else "claim_contradicted_by_failure"
        )
    else:
        status = "inconclusive"
        codes.append("claim_inconclusive_non_decisive_evidence")
    for item in linked:
        for code in item.rationale_codes:
            if (
                code
                in {
                    "check_unsupported",
                    "check_incomplete",
                    "infrastructure_error",
                    "cancelled",
                    "output_truncated",
                    "report_truncated",
                    "report_missing",
                }
                and code not in codes
            ):
                codes.append(code)
            if code.startswith("policy_denied") and code not in codes:
                codes.append(code)
    values = {
        "assessment_id": deterministic_id(
            "asm",
            request.request_id,
            attempt_id,
            claim.claim_id,
            [c.evidence_id for c in contributions],
        ),
        "request_id": request.request_id,
        "request_digest": request.digest(),
        "attempt_id": attempt_id,
        "claim_id": claim.claim_id,
        "claim_kind": claim.kind,
        "severity": claim.severity,
        "citation": claim.citation,
        "target": claim.target,
        "status": status,
        "rationale_codes": tuple(codes),
        "evidence": contributions,
        "policy_digest": policy_digest,
        "digest": "0" * 64,
        "recorded_at": recorded_at,
    }
    draft = ClaimSupportAssessment.model_construct(**values)
    values["digest"] = compute_assessment_digest(draft)
    return ClaimSupportAssessment(**values)


def assess_claims(
    request: VerificationRequest,
    evidence: tuple[NormalizedEvidence, ...],
    *,
    policy_digest: str,
    recorded_at: datetime,
    attempt_id: str | None = None,
) -> tuple[ClaimSupportAssessment, ...]:
    return tuple(
        assess_claim(
            request,
            claim,
            evidence,
            policy_digest=policy_digest,
            recorded_at=recorded_at,
            attempt_id=attempt_id,
        )
        for claim in request.claims
    )


__all__ = ["assess_claim", "assess_claims", "contribution_for"]
