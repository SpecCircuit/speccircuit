"""Read-only verification projections for the API and CLI.

Everything here derives from the exact stored records (requests, attempts, evidence,
assessments, decisions, selections, provenance) and the persisted behavior comparison.
Nothing is aggregated into a more favorable gate, no coverage is inferred, and no
filesystem path or raw output reaches the wire: raw evidence bytes are served only through
the bounded, escaped stream endpoint.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Literal

from pydantic import JsonValue

from speccircuit_adapters import LocalArtifactRoot
from speccircuit_core.behavior import BehaviorComparison
from speccircuit_core.execution import ArtifactIntegrityError, ArtifactRef, compute_digest
from speccircuit_pr_review import VERIFICATION_STEP_NAME, verification_summary
from speccircuit_verification import (
    NormalizedEvidence,
    VerificationRequest,
    VerificationStore,
    build_verification_overlay,
    render_verification_text,
)

VerificationState = Literal[
    "disabled",
    "skipped",
    "pending",
    "unsupported",
    "infrastructure_error",
    "available",
    "not_verified",
]
EvidenceStream = Literal["stdout", "stderr", "report"]


def _artifact(ref: ArtifactRef | None) -> dict[str, JsonValue] | None:
    if ref is None:
        return None
    return {
        "digest": ref.digest,
        "sizeBytes": ref.size_bytes,
        "mediaType": ref.media_type,
        "classification": ref.classification,
    }


def _evidence_view(evidence: NormalizedEvidence) -> dict[str, JsonValue]:
    body = evidence.model_dump(mode="json", by_alias=True)
    body["stdout"] = _artifact(evidence.stdout)
    body["stderr"] = _artifact(evidence.stderr)
    body["reports"] = [
        {**report.model_dump(mode="json", by_alias=True), "artifact": _artifact(report.artifact)}
        for report in evidence.reports
    ]
    body["source"] = {
        **evidence.source.model_dump(mode="json", by_alias=True),
        "revisionArtifact": _artifact(evidence.source.revision_artifact),
    }
    return body


def _request_view(store: VerificationStore, request: VerificationRequest) -> dict[str, JsonValue]:
    attempts = store.list_attempts(request.request_id)
    evidence = store.list_evidence(request.request_id)
    assessments = store.list_assessments(request.request_id)
    decisions = store.list_gate_decisions(request.request_id)
    selections = store.list_gate_selections(request.request_id)
    body = request.model_dump(mode="json", by_alias=True)
    body["source"] = {
        **request.source.model_dump(mode="json", by_alias=True),
        "revisionArtifact": _artifact(request.source.revision_artifact),
    }
    body["requestDigest"] = request.digest()
    body["attempts"] = [
        {
            **record.attempt.model_dump(mode="json", by_alias=True),
            "status": record.status,
            "cancellationRequested": record.cancellation_requested,
            "failureCode": record.failure_code,
            "planDigest": record.plan_digest,
            "createdAt": record.created_at.isoformat(),
            "updatedAt": record.updated_at.isoformat(),
            "isTerminal": record.is_terminal,
        }
        for record in attempts
    ]
    body["evidence"] = [_evidence_view(item) for item in evidence]
    body["assessments"] = [item.model_dump(mode="json", by_alias=True) for item in assessments]
    body["decisions"] = [item.model_dump(mode="json", by_alias=True) for item in decisions]
    body["selectedDecisions"] = {
        selection.scope_key: selection.decision_id for selection in selections
    }
    latest_attempt = max((r.attempt.attempt_number for r in attempts), default=0)
    body["latestAttemptNumber"] = latest_attempt
    body["stale"] = any(
        d.attempt_id is not None
        and d.decision_id in body["selectedDecisions"].values()
        and next((r.attempt.attempt_number for r in attempts if r.attempt_id == d.attempt_id), 0)
        < latest_attempt
        for d in decisions
    )
    return body


def _projections(
    comparison: BehaviorComparison | None,
    requests: Sequence[VerificationRequest],
    store: VerificationStore,
) -> tuple[list[dict[str, JsonValue]], list[dict[str, JsonValue]]]:
    """Overlay and deterministic text per after-revision behavior, per request."""

    overlays: list[dict[str, JsonValue]] = []
    texts: list[dict[str, JsonValue]] = []
    if comparison is None:
        return overlays, texts
    for request in requests:
        evidence = store.list_evidence(request.request_id)
        assessments = store.list_assessments(request.request_id)
        selected = store.selected_gate_decisions(request.request_id)
        for item in comparison.behaviors:
            model = item.after
            if model is None:
                continue
            overlay = build_verification_overlay(
                model,
                evidence=tuple(e for e in evidence if _targets(e.target, model)),
                assessments=tuple(a for a in assessments if _targets(a.target, model)),
                decisions=selected,
                request_id=request.request_id,
            )
            overlays.append(
                {
                    "requestId": request.request_id,
                    "itemId": item.id,
                    **overlay.model_dump(mode="json", by_alias=True),
                }
            )
            texts.append(
                {
                    "requestId": request.request_id,
                    "itemId": item.id,
                    "behaviorId": model.id,
                    "behaviorRevision": model.revision,
                    "format": "drakon_verification_text_v1",
                    "content": render_verification_text(model, overlay),
                }
            )
    return overlays, texts


def _targets(target, model) -> bool:
    if target is None:
        return True
    if target.behavior_id is None:
        return True
    return target.behavior_id == model.id and target.behavior_revision == model.revision


def decision_digest(
    requests: Sequence[VerificationRequest], store: VerificationStore
) -> str | None:
    """Deterministic digest over the selected decisions and all assessments per request.

    Renderer-enabled and headless operation must produce the same value for the same
    stored records; it excludes timestamps by construction (record digests already do).
    """

    if not requests:
        return None
    payload = {
        request.request_id: {
            "selected": {
                d.scope.key: d.digest for d in store.selected_gate_decisions(request.request_id)
            },
            "assessments": sorted(a.digest for a in store.list_assessments(request.request_id)),
            "evidence": sorted(e.digest for e in store.list_evidence(request.request_id)),
        }
        for request in requests
    }
    return compute_digest(payload)


def build_verification_view(
    *,
    run_id: str,
    steps: Sequence[Mapping[str, object]],
    store: VerificationStore,
    comparison: BehaviorComparison | None,
    mode: str,
    sandbox_ready: bool,
    sandbox_reason: str | None,
    graphical_drakon_enabled: bool,
) -> dict[str, JsonValue]:
    step = next((s for s in steps if s.get("name") == VERIFICATION_STEP_NAME), None)
    step_status = None if step is None else str(step.get("status"))
    payload = step.get("payload") if step is not None else None
    output = payload.get("output") if isinstance(payload, dict) else None
    summary = verification_summary(output if isinstance(output, dict) else None)
    requests = store.list_requests(run_id)
    state: VerificationState
    # Recorded evidence wins over the current rollout mode: after a rollback to disabled,
    # runs verified earlier must stay inspectable rather than reading as "disabled".
    if requests:
        state = "available"
    elif mode == "disabled":
        state = "disabled"
    elif step_status == "skipped":
        state = "skipped"
    elif step_status == "running" or step_status is None:
        state = "pending"
    elif summary["status"] in {"unsupported", "infrastructure_error"}:
        state = summary["status"]  # type: ignore[assignment]
    else:
        state = "not_verified"
    overlays, texts = _projections(comparison, requests, store)
    return {
        "runId": run_id,
        "state": state,
        "mode": mode,
        "gateEffect": summary["gate_effect"],
        "authority": "evidence_only",
        "sandboxReady": sandbox_ready,
        "sandboxUnavailabilityReason": sandbox_reason,
        "graphicalDrakonEnabled": graphical_drakon_enabled,
        "stepStatus": step_status,
        "stepOutput": summary,
        "requests": [_request_view(store, request) for request in requests],
        "provenance": [
            json.loads(record.body_json) for record in store.list_change_provenance(run_id)
        ],
        "humanDecision": None,
        "overlays": overlays,
        "textProjections": texts,
        "decisionDigest": decision_digest(requests, store),
    }


def find_evidence(
    store: VerificationStore, run_id: str, evidence_id: str
) -> NormalizedEvidence | None:
    for request in store.list_requests(run_id):
        for evidence in store.list_evidence(request.request_id):
            if evidence.evidence_id == evidence_id:
                return evidence
    return None


def read_evidence_stream(
    *,
    artifact_root,
    run_id: str,
    evidence: NormalizedEvidence,
    stream: EvidenceStream,
    report_index: int = 0,
    max_bytes: int,
) -> dict[str, JsonValue]:
    """Return a bounded, decoded view of one retained evidence artifact."""

    ref: ArtifactRef | None
    if stream == "stdout":
        ref = evidence.stdout
    elif stream == "stderr":
        ref = evidence.stderr
    else:
        if report_index < 0 or report_index >= len(evidence.reports):
            ref = None
        else:
            ref = evidence.reports[report_index].artifact
    if ref is None:
        return {
            "evidenceId": evidence.evidence_id,
            "stream": stream,
            "state": "missing",
            "content": "",
            "truncated": False,
            "artifact": None,
        }
    store = LocalArtifactRoot(artifact_root, run_id=run_id)
    try:
        content = store.read(ref)
    except ArtifactIntegrityError:
        return {
            "evidenceId": evidence.evidence_id,
            "stream": stream,
            "state": "integrity_error",
            "content": "",
            "truncated": False,
            "artifact": _artifact(ref),
        }
    truncated = len(content) > max_bytes
    text = content[:max_bytes].decode("utf-8", errors="replace")
    return {
        "evidenceId": evidence.evidence_id,
        "stream": stream,
        "state": "available",
        "content": text,
        "truncated": truncated,
        "viewBytes": min(len(content), max_bytes),
        "artifact": _artifact(ref),
    }


__all__ = [
    "EvidenceStream",
    "VerificationState",
    "build_verification_view",
    "decision_digest",
    "find_evidence",
    "read_evidence_stream",
]
