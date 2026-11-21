"""Verification overlay, deterministic text projection, and provenance pipeline (VK3).

The golden projection is pinned at ``tests/fixtures/verification/golden/``. Regenerate it
deliberately with ``UPDATE_VERIFICATION_GOLDEN=1`` after an intentional format change.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from speccircuit_core.behavior import (
    ActionStep,
    BehaviorModel,
    CallStep,
    DecisionStep,
    LoopStep,
    OutcomeStep,
    SourceRef,
    render_drakon,
)
from speccircuit_core.execution import EnvironmentSpec, SourceRevision
from speccircuit_core.models import ChangedFile, OperationContext, PRDiff
from speccircuit_verification import (
    CHECK_STATUSES,
    CLAIM_SUPPORT_STATUSES,
    GATE_STATUSES,
    CheckGateDecision,
    ClaimCitation,
    ClaimSupportAssessment,
    GateScope,
    HumanReviewDecisionRef,
    NormalizedEvidence,
    ProcessSummary,
    VerificationTarget,
    compute_assessment_digest,
    compute_evidence_digest,
    compute_gate_decision_digest,
)
from speccircuit_verification.overlay import (
    OVERLAY_FORMAT_VERSION,
    VerificationOverlay,
    build_verification_overlay,
)
from speccircuit_verification.projection import (
    VERIFICATION_TEXT_FORMAT_VERSION,
    render_verification_text,
)
from support.execution_fakes import InMemoryArtifactStore

GOLDEN = Path(__file__).parent / "fixtures" / "verification" / "golden" / "verification_text_v1.txt"
BASE_SHA = "a" * 40
HEAD_SHA = "b" * 40
NOW = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)
REQUEST_DIGEST = "1" * 64
PROFILE_DIGEST = "2" * 64
POLICY_DIGEST = "3" * 64
STORE = InMemoryArtifactStore()
ARCHIVE = STORE.store(b"archive", media_type="application/x-tar", classification="revision_archive")
SOURCE = SourceRevision(
    repository="speccircuit/fixtures",
    base_sha=BASE_SHA,
    head_sha=HEAD_SHA,
    revision_artifact=ARCHIVE,
)
ENVIRONMENT = EnvironmentSpec(
    adapter="podman-rootless",
    platform="linux-amd64",
    image_digest="sha256:" + "c" * 64,
    toolchain_version="fixture",
).identity()


def _source(revision: str = HEAD_SHA) -> SourceRef:
    return SourceRef(
        repo_relative_path="src/payment.ts",
        revision=revision,
        start_line=10,
        end_line=20,
        role="implementation",
    )


def model() -> BehaviorModel:
    return BehaviorModel(
        id="behavior_payment",
        title="Process payment",
        description="Charge once and report the result",
        body=(
            ActionStep(id="step_start", title="Validate payment", source_refs=(_source(),)),
            DecisionStep(
                id="decision_authorized",
                question="Payment authorized?",
                yes=(
                    LoopStep(
                        id="loop_retry",
                        title="Retry transient failures",
                        max_iterations=3,
                        body=(
                            CallStep(id="step_charge", title="Charge gateway"),
                            OutcomeStep(
                                id="step_retry_success",
                                title="Continue",
                                outcome_kind="success",
                            ),
                        ),
                    ),
                ),
                no=(OutcomeStep(id="step_denied", title="Return failure", outcome_kind="failure"),),
            ),
            OutcomeStep(id="step_done", title="Return receipt", outcome_kind="return"),
        ),
    )


MODEL = model()


def target(kind: str, step_id: str | None = None, branch: str | None = None, *, revision=None):
    return VerificationTarget(
        kind=kind,
        behavior_id=MODEL.id,
        behavior_revision=revision or MODEL.revision,
        step_id=step_id,
        branch=branch,
    )


def evidence(
    check_id: str,
    status: str,
    *,
    target_value: VerificationTarget | None,
    kind: str = "reproduction",
    missing: bool = False,
    truncated: bool = False,
    claim_ids: tuple[str, ...] = (),
    request_id: str = "req-1",
) -> NormalizedEvidence:
    values = {
        "evidence_id": f"evd-{check_id}",
        "request_id": request_id,
        "request_digest": REQUEST_DIGEST,
        "check_id": check_id,
        "template_id": "python.pytest.reproduce" if kind == "reproduction" else "python.pytest",
        "template_version": 1,
        "check_kind": kind,
        "evidence_kind": "junit_xml",
        "attempt_id": "att-1",
        "attempt_number": 1,
        "source": SOURCE,
        "environment": ENVIRONMENT,
        "profile_digest": PROFILE_DIGEST,
        "policy_digest": POLICY_DIGEST,
        "status": status,
        "rationale_codes": (),
        "process": None
        if status in {"policy_denied", "unsupported", "queued", "running"}
        else ProcessSummary(
            status="exited", exit_code=0 if status == "passed" else 1, duration_ms=5
        ),
        "missing": missing,
        "truncated": truncated,
        "claim_ids": claim_ids,
        "target": target_value,
        "digest": "0" * 64,
        "recorded_at": NOW,
    }
    draft = NormalizedEvidence.model_construct(**values)
    values["digest"] = compute_evidence_digest(draft)
    return NormalizedEvidence(**values)


def assessment(
    claim_id: str, status: str, *, target_value: VerificationTarget | None, request_id="req-1"
) -> ClaimSupportAssessment:
    values = {
        "assessment_id": f"asm-{claim_id}",
        "request_id": request_id,
        "request_digest": REQUEST_DIGEST,
        "claim_id": claim_id,
        "claim_kind": "defect",
        "severity": "high",
        "citation": ClaimCitation(origin="review_finding", origin_id=f"finding-{claim_id}"),
        "target": target_value,
        "status": status,
        "rationale_codes": (),
        "evidence": (),
        "policy_digest": POLICY_DIGEST,
        "digest": "0" * 64,
        "recorded_at": NOW,
    }
    draft = ClaimSupportAssessment.model_construct(**values)
    values["digest"] = compute_assessment_digest(draft)
    return ClaimSupportAssessment(**values)


def decision(scope: GateScope, status: str) -> CheckGateDecision:
    values = {
        "decision_id": f"gate-{scope.key.replace(':', '-').replace('.', '-')}",
        "request_id": "req-1",
        "request_digest": REQUEST_DIGEST,
        "scope": scope,
        "status": status,
        "rationale_codes": (),
        "policy_id": "pilot.python",
        "policy_version": 1,
        "policy_digest": POLICY_DIGEST,
        "profile_digest": PROFILE_DIGEST,
        "digest": "0" * 64,
        "recorded_at": NOW,
    }
    draft = CheckGateDecision.model_construct(**values)
    values["digest"] = compute_gate_decision_digest(draft)
    return CheckGateDecision(**values)


def full_overlay() -> VerificationOverlay:
    statuses = list(CHECK_STATUSES)
    records = [
        evidence(
            "chk-step", "failed", target_value=target("step", "step_start"), claim_ids=("c1",)
        ),
        evidence(
            "chk-yes",
            "passed",
            target_value=target("decision_branch", "decision_authorized", "yes"),
        ),
        evidence(
            "chk-no",
            "incomplete",
            target_value=target("decision_branch", "decision_authorized", "no"),
            missing=True,
        ),
        evidence("chk-loop", "infrastructure_error", target_value=target("loop", "loop_retry")),
        evidence("chk-outcome", "policy_denied", target_value=target("outcome", "step_done")),
        evidence("chk-suite", "passed", target_value=None, kind="regression"),
        evidence("chk-behavior", "unsupported", target_value=target("behavior")),
        evidence(
            "chk-cancelled", "cancelled", target_value=target("step", "step_charge"), truncated=True
        ),
        evidence("chk-queued", "queued", target_value=target("general")),
        evidence("chk-running", "running", target_value=target("general")),
    ]
    assert {item.status for item in records} == set(statuses)
    assessments = [
        assessment("c1", "supported", target_value=target("step", "step_start")),
        assessment(
            "c2",
            "contradicted",
            target_value=target("decision_branch", "decision_authorized", "yes"),
        ),
        assessment("c3", "inconclusive", target_value=None),
    ]
    assert {item.status for item in assessments} == set(CLAIM_SUPPORT_STATUSES)
    decisions = [
        decision(
            GateScope(kind="protected_requirement", requirement_id="req.python-suite"), "blocked"
        ),
        decision(
            GateScope(kind="protected_requirement", requirement_id="req.static"),
            "requirements_satisfied",
        ),
        decision(
            GateScope(kind="protected_requirement", requirement_id="req.node"), "inconclusive"
        ),
        decision(GateScope(kind="publication"), "policy_denied"),
    ]
    assert {item.status for item in decisions} == set(GATE_STATUSES)
    return build_verification_overlay(
        MODEL,
        evidence=records,
        assessments=assessments,
        decisions=decisions,
        human_decision=HumanReviewDecisionRef(
            run_id="run-1", request_id="req-1", attention_request_id="attn-1", decision="adjust"
        ),
    )


def test_overlay_binds_every_record_to_the_exact_revision_and_infers_no_coverage() -> None:
    overlay = full_overlay()
    assert overlay.format == OVERLAY_FORMAT_VERSION
    assert overlay.behavior_revision == MODEL.revision
    assert overlay.request_id == "req-1"
    assert overlay.authority == "evidence_only"
    # Targets without records have no marker: the receipt outcome only has a denied check,
    # and step_retry_success / step_denied have nothing at all.
    assert overlay.marker_for_step("step_retry_success") is None
    assert overlay.marker_for_step("step_denied") is None
    # Repository-wide checks and unmapped assessments live only in the general bucket.
    general = overlay.general_marker
    assert general is not None
    assert {item.check_id for item in general.evidence} == {
        "chk-suite",
        "chk-queued",
        "chk-running",
    }
    assert [item.claim_id for item in general.assessments] == ["c3"]
    assert overlay.behavior_marker is not None
    assert overlay.behavior_marker.states == ("check:unsupported",)
    branch = overlay.marker_for_branch("decision_authorized", "no")
    assert branch is not None and branch.states == ("check:incomplete", "evidence:missing")
    cancelled = overlay.marker_for_step("step_charge")
    assert cancelled is not None and cancelled.states == ("check:cancelled", "evidence:truncated")
    step = overlay.marker_for_step("step_start")
    assert step is not None and step.states == ("check:failed", "claim:supported")
    assert dict(overlay.summary.check_statuses) == {status: 1 for status in CHECK_STATUSES} | {
        "passed": 2
    }
    assert dict(overlay.summary.claim_statuses) == {
        "supported": 1,
        "contradicted": 1,
        "inconclusive": 1,
    }
    assert dict(overlay.summary.gate_statuses) == {status: 1 for status in GATE_STATUSES}
    assert overlay.summary.missing_evidence == 1
    assert overlay.summary.truncated_evidence == 1
    assert overlay.summary.grounded_targets == 6
    assert overlay.summary.general_records == 4
    all_states = {state for marker in overlay.markers for state in marker.states}
    assert len(all_states) == len(CHECK_STATUSES) + len(CLAIM_SUPPORT_STATUSES) + 2


def test_overlay_rejects_foreign_revisions_absent_steps_and_mixed_requests() -> None:
    other = "f" * 64
    with pytest.raises(ValueError, match="another behavior revision"):
        build_verification_overlay(
            MODEL,
            evidence=[evidence("x", "passed", target_value=target("behavior", revision=other))],
        )
    with pytest.raises(ValueError, match="absent from the behavior revision"):
        build_verification_overlay(
            MODEL, evidence=[evidence("x", "passed", target_value=target("step", "step_ghost"))]
        )
    with pytest.raises(ValueError, match="decision_branch target must name a decision"):
        build_verification_overlay(
            MODEL,
            evidence=[
                evidence("x", "passed", target_value=target("decision_branch", "step_start", "yes"))
            ],
        )
    with pytest.raises(ValueError, match="one verification request"):
        build_verification_overlay(
            MODEL,
            evidence=[
                evidence("x", "passed", target_value=None, request_id="req-1"),
                evidence("y", "passed", target_value=None, request_id="req-2"),
            ],
        )
    overlay = full_overlay()
    with pytest.raises(ValidationError, match="another behavior revision"):
        VerificationOverlay.model_validate(
            {**overlay.model_dump(by_alias=True), "behaviorRevision": other}
        )
    empty = build_verification_overlay(MODEL)
    assert empty.markers == () and empty.gates == () and empty.request_id is None


def test_verification_text_is_deterministic_distinct_per_state_and_pinned() -> None:
    overlay = full_overlay()
    text = render_verification_text(MODEL, overlay)
    assert text == render_verification_text(MODEL, overlay)
    assert text.startswith(f"DRAKON verification\nformat={VERIFICATION_TEXT_FORMAT_VERSION}\n")
    for status in (*CHECK_STATUSES, *CLAIM_SUPPORT_STATUSES, *GATE_STATUSES):
        assert f"status={status}" in text or f'"status":"{status}"' in text, status
    assert '"missing"' in text and '"truncated"' in text
    assert "human_decision:\n  {" in text
    assert "2026" not in text  # no timestamps
    assert "/" not in text.split("tree:")[1].split("evidence:")[0].replace("src/payment.ts", "")
    # The plain tree is embedded verbatim, so the standalone rendering is unaffected.
    for line in render_drakon(MODEL).splitlines():
        assert f"  {line}" in text
    if os.environ.get("UPDATE_VERIFICATION_GOLDEN") == "1":
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_text(text, encoding="utf-8")
    assert text == GOLDEN.read_text(encoding="utf-8")
    assert text.encode("utf-8") == GOLDEN.read_bytes()


def test_verification_text_without_records_matches_plain_tree_plus_empty_sections() -> None:
    empty = build_verification_overlay(MODEL)
    text = render_verification_text(MODEL, empty)
    assert "verification:" not in text.split("behavior:")[0]
    assert "behavior:\n  <none>\ngeneral:\n  <none>\nevidence:\n  <none>\n" in text
    assert "assessments:\n  <none>\ngates:\n  <none>\nhuman_decision:\n  <none>\n" in text
    assert render_drakon(MODEL) == render_drakon(model())
    other = BehaviorModel.model_validate(
        {**MODEL.model_dump(by_alias=True, exclude={"revision"}), "title": "Other"}
    )
    with pytest.raises(ValueError, match="does not match the behavior revision"):
        render_verification_text(other, empty)


def test_pipeline_returns_separate_provenance_without_changing_the_comparison() -> None:
    from speccircuit_core.behavior import (
        ActionDraftStep,
        ActionStepPatch,
        BehaviorDraft,
        ReplaceBehaviorCommand,
        UpdateStepCommand,
        compute_comparison_content_sha,
    )
    from speccircuit_pr_review import (
        BehaviorAnalysisInput,
        BehaviorImpactAnalysis,
        BehaviorImpactCandidate,
        HeadMutationProposal,
        build_behavior_comparison,
    )
    from speccircuit_pr_review.behavior_pipeline import (
        build_behavior_comparison_from_snapshots_with_provenance,
        build_behavior_comparison_with_provenance,
    )

    def source(revision: str) -> SourceRef:
        return SourceRef(
            repo_relative_path="src/service.py",
            revision=revision,
            start_line=1,
            role="implementation",
        )

    class Analyzer:
        def __init__(self, *, replace: bool) -> None:
            self.replace = replace

        def identify_candidates(self, input, context):
            return BehaviorImpactAnalysis(
                candidates=(
                    BehaviorImpactCandidate(
                        key="run",
                        title="Run",
                        classification="behavior_modified",
                        rationale="run changed",
                        confidence="high",
                        evidence=(source(BASE_SHA), source(HEAD_SHA)),
                    ),
                )
            )

        def build_behavior(self, item, input, side, context):
            revision = input.base_sha if side == "base" else input.head_sha
            return BehaviorDraft(
                title="Run",
                body=(ActionDraftStep(key="a", title="Before", source_refs=(source(revision),)),),
            )

        def propose_head_mutation(self, item, base_model, input, context):
            head = source(input.head_sha)
            if self.replace:
                commands = (
                    ReplaceBehaviorCommand(
                        command_id="replace-run",
                        confidence="low",
                        replacement=BehaviorDraft(
                            title="Run",
                            body=(ActionDraftStep(title="After", source_refs=(head,)),),
                        ),
                    ),
                )
            else:
                commands = (
                    UpdateStepCommand(
                        command_id="update-run",
                        step_id=base_model.body[0].id,
                        patch=ActionStepPatch(title="After", source_refs=(head,)),
                        evidence=(head,),
                    ),
                )
            return HeadMutationProposal(
                base_behavior_revision=base_model.revision,
                commands=commands,
                summary="Updated run.",
                confidence="medium",
            )

    analysis_input = BehaviorAnalysisInput(
        repository="acme/widget",
        base_sha=BASE_SHA,
        head_sha=HEAD_SHA,
        diff=PRDiff(
            text="diff --git a/src/service.py b/src/service.py\n",
            files=(ChangedFile(path="src/service.py"),),
        ),
        base_sources={"src/service.py": "before\n"},
        head_sources={"src/service.py": "after\n"},
    )
    context = OperationContext(run_id="r", actor="test", step=4)
    plain = build_behavior_comparison(Analyzer(replace=False), analysis_input, context, 4)
    result = build_behavior_comparison_with_provenance(
        Analyzer(replace=False), analysis_input, context, 4
    )
    assert result.comparison == plain
    assert compute_comparison_content_sha(result.comparison) == compute_comparison_content_sha(
        plain
    )
    assert result.comparison.schema_version == 1
    assert len(result.provenance) == 1
    provenance = result.provenance[0]
    assert provenance.item_id == plain.behaviors[0].id
    assert provenance.comparison_content_sha == compute_comparison_content_sha(plain)
    assert [c.command_id for c in provenance.commands] == ["update-run"]
    assert provenance.commands[0].target.kind == "step"
    assert provenance.commands[0].evidence == (source(HEAD_SHA),)
    assert provenance.target_revision == plain.behaviors[0].after.revision
    assert not provenance.replacement_used

    lowered = build_behavior_comparison_from_snapshots_with_provenance(
        Analyzer(replace=True),
        repository="acme/widget",
        base_sha=BASE_SHA,
        head_sha=HEAD_SHA,
        diff=analysis_input.diff,
        base_sources=analysis_input.base_sources,
        head_sources=analysis_input.head_sources,
        context=context,
        max_candidates=4,
    )
    assert lowered.comparison.status == "complete"
    assert lowered.provenance[0].replacement_used
    assert lowered.provenance[0].comparability == "lowered"
    assert lowered.provenance[0].commands[0].target.kind == "behavior"
