"""Safe verification event payload builders.

Payloads carry identities, digests, statuses, counts, sizes, rationale codes, and scope
keys only. They never carry source, diffs, command output, report bodies, prompts,
filesystem paths, provider bodies, or secrets. ``SAFE_PAYLOAD_KEYS`` is the complete key
vocabulary and is asserted by tests.
"""

from __future__ import annotations

from pydantic import JsonValue

from speccircuit_core.execution import ExecutionAttempt, ExecutionResult

from .models import (
    CheckGateDecision,
    CheckPlan,
    ClaimSupportAssessment,
    NormalizedEvidence,
    VerificationRequest,
)
from .ports import PolicyActivationRecord

SAFE_PAYLOAD_KEYS: frozenset[str] = frozenset(
    {
        "request_id",
        "request_digest",
        "run_id",
        "attempt_id",
        "attempt_number",
        "plan_digest",
        "run_spec_digest",
        "environment_digest",
        "profile_id",
        "profile_version",
        "profile_digest",
        "policy_id",
        "policy_version",
        "policy_digest",
        "base_sha",
        "head_sha",
        "revision_artifact_digest",
        "claim_count",
        "check_count",
        "executable_check_count",
        "denied_check_count",
        "evidence_id",
        "evidence_digest",
        "check_id",
        "template_id",
        "template_version",
        "status",
        "rationale_codes",
        "stdout_size",
        "stderr_size",
        "truncated",
        "missing",
        "assessment_id",
        "assessment_digest",
        "claim_id",
        "decision_id",
        "decision_digest",
        "scope_key",
        "selection",
        "execution_status",
        "failure_code",
        "workspace_destroyed",
        "cancellation_requested",
        "kind",
        "resource_id",
        "version",
        "digest",
        "actor",
    }
)


def _checked(payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
    unknown = set(payload) - SAFE_PAYLOAD_KEYS
    if unknown:
        raise ValueError(f"unsafe verification event keys: {sorted(unknown)}")
    return payload


def verification_requested_payload(
    request: VerificationRequest, plan: CheckPlan
) -> dict[str, JsonValue]:
    artifact = request.source.revision_artifact
    return _checked(
        {
            "request_id": request.request_id,
            "request_digest": request.digest(),
            "run_id": request.run_id,
            "base_sha": request.source.base_sha,
            "head_sha": request.source.head_sha,
            "revision_artifact_digest": None if artifact is None else artifact.digest,
            "profile_id": request.profile_id,
            "profile_version": request.profile_version,
            "profile_digest": request.profile_digest,
            "policy_id": request.policy_id,
            "policy_version": request.policy_version,
            "policy_digest": request.policy_digest,
            "claim_count": len(request.claims),
            "plan_digest": plan.digest(),
            "check_count": len(plan.checks),
            "executable_check_count": len(plan.executable_checks),
            "denied_check_count": sum(c.disposition != "execute" for c in plan.checks),
        }
    )


def attempt_started_payload(attempt: ExecutionAttempt, *, plan_digest: str) -> dict[str, JsonValue]:
    return _checked(
        {
            "request_id": attempt.request_id,
            "attempt_id": attempt.attempt_id,
            "attempt_number": attempt.attempt_number,
            "run_spec_digest": attempt.run_spec_digest,
            "environment_digest": attempt.environment.digest,
            "plan_digest": plan_digest,
        }
    )


def evidence_recorded_payload(evidence: NormalizedEvidence) -> dict[str, JsonValue]:
    return _checked(
        {
            "request_id": evidence.request_id,
            "attempt_id": evidence.attempt_id,
            "evidence_id": evidence.evidence_id,
            "evidence_digest": evidence.digest,
            "check_id": evidence.check_id,
            "template_id": evidence.template_id,
            "template_version": evidence.template_version,
            "status": evidence.status,
            "rationale_codes": list(evidence.rationale_codes),
            "stdout_size": None if evidence.stdout is None else evidence.stdout.size_bytes,
            "stderr_size": None if evidence.stderr is None else evidence.stderr.size_bytes,
            "truncated": evidence.truncated,
            "missing": evidence.missing,
        }
    )


def claim_assessed_payload(
    assessment: ClaimSupportAssessment, *, attempt_id: str
) -> dict[str, JsonValue]:
    return _checked(
        {
            "request_id": assessment.request_id,
            "attempt_id": attempt_id,
            "assessment_id": assessment.assessment_id,
            "assessment_digest": assessment.digest,
            "claim_id": assessment.claim_id,
            "status": assessment.status,
            "rationale_codes": list(assessment.rationale_codes),
        }
    )


def gate_decided_payload(decision: CheckGateDecision, *, attempt_id: str) -> dict[str, JsonValue]:
    return _checked(
        {
            "request_id": decision.request_id,
            "attempt_id": attempt_id,
            "decision_id": decision.decision_id,
            "decision_digest": decision.digest,
            "scope_key": decision.scope.key,
            "status": decision.status,
            "rationale_codes": list(decision.rationale_codes),
            "policy_digest": decision.policy_digest,
        }
    )


def gate_selected_payload(decision: CheckGateDecision, *, selection: str) -> dict[str, JsonValue]:
    return _checked(
        {
            "request_id": decision.request_id,
            "decision_id": decision.decision_id,
            "decision_digest": decision.digest,
            "scope_key": decision.scope.key,
            "status": decision.status,
            "selection": selection,
        }
    )


def cancellation_requested_payload(request_id: str, attempt_id: str) -> dict[str, JsonValue]:
    return _checked({"request_id": request_id, "attempt_id": attempt_id})


def cancellation_completed_payload(
    request_id: str, attempt_id: str, *, status: str
) -> dict[str, JsonValue]:
    return _checked({"request_id": request_id, "attempt_id": attempt_id, "status": status})


def workspace_destroyed_payload(
    request_id: str, execution: ExecutionResult
) -> dict[str, JsonValue]:
    return _checked(
        {
            "request_id": request_id,
            "attempt_id": execution.attempt_id,
            "execution_status": execution.status,
            "failure_code": execution.failure_code,
            "workspace_destroyed": execution.workspace_destroyed,
            "cancellation_requested": execution.cancellation_requested,
        }
    )


def policy_activated_payload(record: PolicyActivationRecord) -> dict[str, JsonValue]:
    return _checked(
        {
            "kind": record.kind,
            "resource_id": record.resource_id,
            "version": record.version,
            "digest": record.digest,
            "actor": record.actor,
        }
    )


__all__ = [
    "SAFE_PAYLOAD_KEYS",
    "attempt_started_payload",
    "cancellation_completed_payload",
    "cancellation_requested_payload",
    "claim_assessed_payload",
    "evidence_recorded_payload",
    "gate_decided_payload",
    "gate_selected_payload",
    "policy_activated_payload",
    "verification_requested_payload",
    "workspace_destroyed_payload",
]
