"""Verification stage binding review claims to the verification kernel.

The stage never executes repository code itself. It builds one immutable
``VerificationRequest`` from persisted review output, plans protected checks, hands the
``RunSpec`` to the injected ``RunExecutor``, normalizes evidence through the injected
report normalizer, evaluates the deterministic kernel, persists every layered record, and
selects at most one gate decision per protected scope. The returned step output carries
identities and exact statuses only: it is never an acceptance of semantic behavior.

Rollout modes:

* ``disabled``: nothing is requested or executed and no executor may be invoked;
* ``shadow``: everything runs and is recorded, and the gate has no effect;
* ``blocking``: for explicitly allowlisted repositories, an unmet, inconclusive, or
  policy-denied selected decision for the named protected requirements blocks the run at
  the completion step. ``requirements_satisfied`` still never labels a change accepted.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import JsonValue

from speccircuit_core.behavior import (
    BehaviorComparison,
    BehaviorModel,
    DecisionStep,
    LoopStep,
    OutcomeStep,
    compute_comparison_content_sha,
)
from speccircuit_core.events import EventType, Recorder
from speccircuit_core.execution import (
    ArtifactStore,
    CommandResult,
    EnvironmentSpec,
    ExecutionAttempt,
    ExecutionResult,
    ResourceLimits,
    RevisionArtifactProvider,
    RevisionMaterializationError,
    RevisionUnsupportedError,
    RunExecutor,
    SourceRevision,
    canonical_json,
    compute_digest,
)
from speccircuit_core.runtime import ReviewFinding, ReviewResult
from speccircuit_verification import (
    BehaviorChangeProvenance,
    ChangeProvenanceRecord,
    CheckParameter,
    CheckProposal,
    ClaimCitation,
    GateSelectionConflict,
    GateSelectionRejected,
    PlannedCheck,
    ProtectedRegistry,
    ReportSummary,
    VerificationClaim,
    VerificationOutcome,
    VerificationRequest,
    VerificationStore,
    VerificationTarget,
    build_run_spec,
    deterministic_id,
    evaluate_attempt,
    plan_checks,
)
from speccircuit_verification.events import (
    attempt_started_payload,
    claim_assessed_payload,
    evidence_recorded_payload,
    gate_decided_payload,
    gate_selected_payload,
    verification_requested_payload,
    workspace_destroyed_payload,
)

RolloutMode = Literal["disabled", "shadow", "blocking"]
ReportNormalizer = Callable[[PlannedCheck, CommandResult, ArtifactStore], tuple[ReportSummary, ...]]
VERIFICATION_STAGE_VERSION = 1
MAX_STATEMENT_LENGTH = 4_000
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_SAFE_CODE = re.compile(r"[^A-Za-z0-9._:-]+")


def _utc_now() -> datetime:
    return datetime.now(UTC)


class ProtectedRequirementsNotSatisfied(RuntimeError):
    """Blocking rollout: a named protected requirement is not satisfied for this run."""

    def __init__(self, blocked_scopes: Sequence[str]) -> None:
        super().__init__(
            "protected requirements not satisfied: " + ", ".join(sorted(blocked_scopes))
        )
        self.blocked_scopes = tuple(sorted(blocked_scopes))


@dataclass(frozen=True, slots=True)
class VerificationRollout:
    """Frozen rollout configuration; blocking needs an explicit repository allowlist."""

    mode: RolloutMode = "shadow"
    blocking_repositories: tuple[str, ...] = ()
    profile_id: str = "pilot.python"
    profile_version: int = 1
    policy_id: str = "pilot.python"
    policy_version: int = 1
    deadline_seconds: int = 1_800

    def __post_init__(self) -> None:
        if self.mode not in {"disabled", "shadow", "blocking"}:
            raise ValueError("verification mode must be disabled, shadow, or blocking")
        if self.mode == "blocking" and not self.blocking_repositories:
            raise ValueError("blocking mode requires an explicit repository allowlist")
        if not 1 <= self.deadline_seconds <= 86_400:
            raise ValueError("deadline_seconds must be between 1 and 86400")

    def blocks(self, repository: str) -> bool:
        return self.mode == "blocking" and repository in self.blocking_repositories


@dataclass(frozen=True, slots=True)
class VerificationDependencies:
    """Injected capabilities; the flow never imports concrete execution code."""

    registry: ProtectedRegistry
    rollout: VerificationRollout
    store: VerificationStore
    artifacts_for_run: Callable[[str], ArtifactStore]
    revision_provider: RevisionArtifactProvider
    report_normalizer: ReportNormalizer
    executor: RunExecutor | None = None
    environment: EnvironmentSpec | None = None
    limits: ResourceLimits | None = None
    clock: Callable[[], datetime] = field(default=_utc_now)
    actor: str = "verification"


def proposable_templates_prompt(dependencies: VerificationDependencies | None) -> str:
    """The reviewer-facing list of check templates the active profile installs.

    A reviewer that does not know which templates exist can only guess, and a guessed
    template ID is denied. Reproduction templates are listed because their failure can
    support a defect claim; generic templates are listed separately as evidence-only
    observations, such as recording what a changed script rewrites or what a test the
    reviewer wrote reports.
    """

    if dependencies is None or dependencies.rollout.mode == "disabled":
        return ""
    try:
        profile = dependencies.registry.profile(
            dependencies.rollout.profile_id, dependencies.rollout.profile_version
        )
    except Exception:  # an unknown profile proposes nothing; the stage reports it
        return ""
    listed: dict[str, list[str]] = {"reproduction": [], "generic": []}
    for template in profile.templates:
        if template.kind not in listed:
            continue
        parameters = ", ".join(
            f"{parameter.name} ({parameter.type}"
            f"{', required' if parameter.required else ''}"
            f"{f', pattern {parameter.pattern}' if parameter.pattern else ''})"
            for parameter in template.parameters
        )
        listed[template.kind].append(
            f"- {template.template_id}: {template.title}. Parameters: {parameters}."
        )
    if not any(listed.values()):
        return ""
    text = (
        "Check templates installed for this repository's verification profile "
        f"({profile.profile_id} v{profile.version})."
    )
    if listed["reproduction"]:
        text += (
            " A proposed reproduction runs an existing test file in a network-free "
            "sandbox; a failing test there supports the defect, a passing one contradicts "
            "it. Propose one only when the snapshot holds a test file that exercises the "
            "defect's input:\n" + "\n".join(listed["reproduction"])
        )
    if listed["generic"]:
        text += "\nObservation templates record evidence without judging a claim."
        if profile.template("js.script.transform") is not None:
            text += (
                " Propose js.script.transform on a finding about a changed codemod, "
                "migration, or generator: it runs the script on a sandboxed copy of the "
                "head revision and stores which files it rewrote and how. In its "
                "arguments, separate tokens with spaces and write a leading + for -- "
                "(\"+dry-run +only close,add apps/Core\" runs the script with --dry-run "
                "--only close,add apps/Core)."
            )
        if profile.template("js.rstest.authored") is not None:
            text += (
                " Propose js.rstest.authored on a finding that no existing test exercises, "
                "with a test you write for it: test_source is the whole Rstest file on one "
                "line (no line breaks; separate statements with semicolons), at most 4096 "
                "characters, asserting the correct behavior so it fails while the defect is "
                "present. test_path names a new file in an existing directory beside the "
                "code under test, ending in .speccircuit-repro.test.ts (or .tsx, .js); write "
                "imports relative to it. The sandbox writes the file, refuses a path that "
                "exists or leaves the workspace, runs it on the head revision, and records "
                "which tests failed. You write test source only, never commands or "
                "configuration, and the result is evidence that does not by itself support "
                "or contradict the finding."
            )
        text += ":\n" + "\n".join(listed["generic"])
    return text + "\n\n"


@dataclass(frozen=True, slots=True)
class VerificationInput:
    """Everything a stage run reads; all of it comes from persisted run artifacts."""

    run_id: str
    repository: str
    base_sha: str
    head_sha: str
    findings: tuple[ReviewFinding, ...]
    review_result_sha: str | None
    comparison: BehaviorComparison | None
    recorder: Recorder
    generation: int = 0


def change_provenance_record(
    run_id: str, provenance: BehaviorChangeProvenance
) -> ChangeProvenanceRecord:
    """Wrap one provenance body for insert-once storage; the digest covers the body."""

    body = json.loads(canonical_json(provenance))
    return ChangeProvenanceRecord(
        provenance_id=deterministic_id("prov", run_id, provenance.digest),
        run_id=run_id,
        comparison_id=provenance.comparison_id,
        digest=compute_digest(body),
        body_json=canonical_json(body),
    )


def review_result_sha(payload: Mapping[str, JsonValue]) -> str:
    """Digest the persisted review result payload so claims cite an exact review."""

    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def latest_review_result(events: Sequence) -> tuple[ReviewResult | None, str | None]:
    """Return the most recent persisted review result and its payload digest."""

    for event in reversed(list(events)):
        if str(event.type) == EventType.REVIEW_RESULT:
            try:
                return ReviewResult.model_validate(event.payload), review_result_sha(event.payload)
            except ValueError:
                return None, review_result_sha(event.payload)
    return None, None


def _safe_code(value: object) -> str:
    text = _SAFE_CODE.sub("_", str(value)).strip("_")[:128] or "unspecified"
    return text if _IDENTIFIER.fullmatch(text) else "unspecified"


def _lines_overlap(
    start: int | None, end: int | None, other_start: int | None, other_end: int | None
) -> bool:
    if start is None or other_start is None:
        return start is None and other_start is None
    return start <= (other_end or other_start) and other_start <= (end or start)


def _walk(model: BehaviorModel):
    def visit(steps):
        for step in steps:
            yield step
            if isinstance(step, DecisionStep):
                yield from visit(step.yes)
                yield from visit(step.no)
            elif isinstance(step, LoopStep):
                yield from visit(step.body)

    yield from visit(model.body)


def ground_finding_target(
    finding: ReviewFinding,
    comparison: BehaviorComparison | None,
    *,
    head_sha: str,
) -> VerificationTarget | None:
    """Map a finding to at most one exact semantic target, or ``general``/``None``.

    A finding is grounded to a step only when exactly one head-revision step cites the
    finding's file with overlapping lines. Several candidate steps in one behavior fall
    back to a behavior-bound ``general`` target; candidates across behaviors, or no
    candidates, yield no target. Nothing here infers coverage.
    """

    if comparison is None or finding.file is None:
        return None
    start, end = finding.lines if finding.lines is not None else (None, None)
    matches: list[tuple[BehaviorModel, object]] = []
    for item in comparison.behaviors:
        model = item.after
        if model is None:
            continue
        for step in _walk(model):
            for ref in step.source_refs:
                if ref.revision != head_sha or ref.repo_relative_path != finding.file:
                    continue
                if _lines_overlap(start, end, ref.start_line, ref.end_line):
                    matches.append((model, step))
                    break
    if not matches:
        return None
    behaviors = {model.id for model, _ in matches}
    if len(behaviors) > 1:
        return None
    model, step = matches[0]
    if len(matches) > 1:
        return VerificationTarget(
            kind="general", behavior_id=model.id, behavior_revision=model.revision
        )
    if isinstance(step, LoopStep):
        kind = "loop"
    elif isinstance(step, OutcomeStep):
        kind = "outcome"
    else:
        kind = "step"
    return VerificationTarget(
        kind=kind,
        behavior_id=model.id,
        behavior_revision=model.revision,
        step_id=step.id,
    )


def _citation_path(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        ClaimCitation(origin="review_finding", origin_id="probe", file=value)
    except ValueError:
        return None
    return value


def claims_from_findings(
    findings: Sequence[ReviewFinding],
    *,
    review_result_sha: str | None,
    comparison: BehaviorComparison | None,
    head_sha: str,
) -> tuple[VerificationClaim, ...]:
    """Turn persisted findings into defect claims with typed protected proposals only."""

    claims: list[VerificationClaim] = []
    seed = review_result_sha or "no-review-result"
    comparison_sha = None if comparison is None else compute_comparison_content_sha(comparison)
    for index, finding in enumerate(findings):
        start, end = finding.lines if finding.lines is not None else (None, None)
        file = _citation_path(finding.file)
        citation = ClaimCitation(
            origin="review_finding",
            origin_id=f"finding-{index}",
            comparison_id=None if comparison is None else comparison.id,
            comparison_content_sha=comparison_sha,
            review_result_sha=review_result_sha,
            file=file,
            start_line=start if file is not None else None,
            end_line=end if file is not None else None,
        )
        proposals = tuple(
            CheckProposal(
                template_id=proposal.template_id,
                parameters=tuple(
                    CheckParameter(name=name, value=value)
                    for name, value in sorted(proposal.parameters.items())
                ),
            )
            for proposal in finding.proposed_checks
        )
        statement = finding.explanation.strip()[:MAX_STATEMENT_LENGTH] or "finding"
        claims.append(
            VerificationClaim(
                claim_id=deterministic_id("claim", seed, index),
                kind="defect",
                statement=statement,
                citation=citation,
                severity=finding.severity,
                target=ground_finding_target(finding, comparison, head_sha=head_sha),
                proposed_checks=proposals,
            )
        )
    return tuple(claims)


class VerificationStage:
    """Run one verification attempt for a review and persist the layered records."""

    def __init__(self, dependencies: VerificationDependencies) -> None:
        self.dependencies = dependencies

    @property
    def rollout(self) -> VerificationRollout:
        return self.dependencies.rollout

    def run(self, inputs: VerificationInput) -> dict[str, JsonValue]:
        rollout = self.rollout
        if rollout.mode == "disabled":
            return {
                "stage_version": VERIFICATION_STAGE_VERSION,
                "status": "disabled",
                "mode": "disabled",
                "gate_effect": "none",
                "authority": "evidence_only",
                "summary": "Verification is disabled; no checks were requested or executed.",
            }
        deps = self.dependencies
        registry = deps.registry
        profile = registry.profile(rollout.profile_id, rollout.profile_version)
        policy = registry.policy(rollout.policy_id, rollout.policy_version)
        environment = deps.environment or profile.environment
        artifacts = deps.artifacts_for_run(inputs.run_id)
        recorder = inputs.recorder.for_actor(deps.actor)
        comparison = inputs.comparison
        claims = claims_from_findings(
            inputs.findings,
            review_result_sha=inputs.review_result_sha,
            comparison=comparison,
            head_sha=inputs.head_sha,
        )
        base_output: dict[str, JsonValue] = {
            "stage_version": VERIFICATION_STAGE_VERSION,
            "mode": rollout.mode,
            "profile_id": profile.profile_id,
            "profile_version": profile.version,
            "profile_digest": profile.digest(),
            "policy_id": policy.policy_id,
            "policy_version": policy.version,
            "policy_digest": policy.digest(),
            "claim_count": len(claims),
            "authority": "evidence_only",
            "gate_effect": "blocking" if rollout.blocks(inputs.repository) else "shadow",
        }

        source = SourceRevision(
            repository=inputs.repository, base_sha=inputs.base_sha, head_sha=inputs.head_sha
        )
        try:
            source = deps.revision_provider.materialize_revision(source, artifacts)
        except RevisionUnsupportedError as error:
            return self._without_request(
                base_output, status="unsupported", reason=_safe_code(error)
            )
        except RevisionMaterializationError as error:
            return self._without_request(
                base_output, status="infrastructure_error", reason=_safe_code(error)
            )
        if source.revision_artifact is None:
            return self._without_request(
                base_output,
                status="infrastructure_error",
                reason="revision_artifact_missing",
            )

        now = deps.clock()
        request = VerificationRequest(
            request_id=deterministic_id(
                "vreq",
                inputs.run_id,
                inputs.base_sha,
                inputs.head_sha,
                inputs.review_result_sha,
                None if comparison is None else compute_comparison_content_sha(comparison),
                profile.digest(),
                policy.digest(),
                inputs.generation,
            ),
            run_id=inputs.run_id,
            source=source,
            comparison_id=None if comparison is None else comparison.id,
            comparison_content_sha=(
                None if comparison is None else compute_comparison_content_sha(comparison)
            ),
            claims=claims,
            profile_id=profile.profile_id,
            profile_version=profile.version,
            profile_digest=profile.digest(),
            policy_id=policy.policy_id,
            policy_version=policy.version,
            policy_digest=policy.digest(),
            environment=environment,
            limits=deps.limits or profile.limits,
            deadline=now + timedelta(seconds=rollout.deadline_seconds),
        )
        store = deps.store
        # The request identity is deterministic over its inputs; a retry, recovery, or
        # re-execution of this step must reuse the immutable stored request (whose only
        # clock-dependent field is its original deadline) rather than write a rival body.
        existing = store.load_request(request.request_id)
        if existing is not None:
            request = existing
        plan = plan_checks(request, profile, policy)
        run_spec = build_run_spec(
            request, plan, deadline=now + timedelta(seconds=rollout.deadline_seconds)
        )
        store.save_request(inputs.run_id, request)
        attempt_number = len(store.list_attempts(request.request_id)) + 1
        attempt = ExecutionAttempt(
            attempt_id=deterministic_id("att", request.request_id, attempt_number),
            request_id=request.request_id,
            run_spec_digest=run_spec.digest() if run_spec is not None else plan.digest(),
            attempt_number=attempt_number,
            environment=environment.identity(),
            created_at=now,
        )
        store.create_attempt(inputs.run_id, attempt, plan_digest=plan.digest())
        recorder.record(
            EventType.VERIFICATION_REQUESTED, verification_requested_payload(request, plan)
        )
        recorder.record(
            EventType.VERIFICATION_ATTEMPT_STARTED,
            attempt_started_payload(attempt, plan_digest=plan.digest()),
        )
        store.mark_attempt_running(attempt.attempt_id)

        execution: ExecutionResult | None = None
        failure_code: str | None = None
        if run_spec is None:
            execution = None
        elif deps.executor is None:
            failure_code = "executor_unavailable"
        else:
            try:
                execution = deps.executor.execute(run_spec, attempt, artifacts)
            except Exception as error:  # noqa: BLE001 - mapped to explicit infrastructure evidence
                failure_code = _safe_code(f"executor_raised_{type(error).__name__}")
        if execution is not None and execution.attempt_id != attempt.attempt_id:
            execution = None
            failure_code = "executor_attempt_mismatch"

        reports: dict[str, tuple[ReportSummary, ...]] = {}
        if execution is not None:
            executable = plan.executable_checks
            for result in execution.commands:
                if result.command_index >= len(executable) or result.status == "not_started":
                    continue
                check = executable[result.command_index]
                reports[check.check_id] = deps.report_normalizer(check, result, artifacts)

        recorded_at = deps.clock()
        outcome = evaluate_attempt(
            request,
            profile,
            policy,
            attempt,
            execution,
            reports,
            recorded_at=recorded_at,
            plan=plan,
        )
        self._persist(inputs.run_id, attempt, outcome, recorder)

        if execution is not None:
            recorder.record(
                EventType.VERIFICATION_WORKSPACE_DESTROYED,
                workspace_destroyed_payload(request.request_id, execution),
            )
        if run_spec is None or (execution is not None and execution.status == "completed"):
            attempt_status = "completed"
        elif execution is not None and execution.status == "cancelled":
            attempt_status = "cancelled"
        else:
            attempt_status = "infrastructure_error"
            failure_code = failure_code or (
                execution.failure_code if execution is not None else "execution_missing"
            )
        store.mark_attempt_terminal(attempt.attempt_id, attempt_status, failure_code=failure_code)

        selections = self._select(request.request_id, outcome, attempt_status, recorder)
        selected = {
            d.scope.key: d.status for d in store.selected_gate_decisions(request.request_id)
        }
        blocked = (
            self._blocked_scopes(policy, selected) if rollout.blocks(inputs.repository) else ()
        )
        statuses = {e.check_id: e.status for e in outcome.evidence}
        counts: dict[str, int] = {}
        for status in statuses.values():
            counts[status] = counts.get(status, 0) + 1
        return {
            **base_output,
            "status": attempt_status,
            "failure_code": failure_code,
            "request_id": request.request_id,
            "request_digest": request.digest(),
            "attempt_id": attempt.attempt_id,
            "attempt_number": attempt_number,
            "plan_digest": plan.digest(),
            "run_spec_digest": None if run_spec is None else run_spec.digest(),
            "environment_digest": attempt.environment.digest,
            "revision_artifact_digest": source.revision_artifact.digest,
            "check_statuses": statuses,
            "check_status_counts": dict(sorted(counts.items())),
            "claim_assessments": {a.claim_id: a.status for a in outcome.assessments},
            "gate_decisions": {d.scope.key: d.status for d in outcome.decisions},
            "gate_selection": selections,
            "selected_gate_decisions": selected,
            "blocked_scopes": list(blocked),
            "summary": self._summary(attempt_status, counts, outcome, selected, blocked),
        }

    @staticmethod
    def _without_request(
        base: dict[str, JsonValue], *, status: str, reason: str
    ) -> dict[str, JsonValue]:
        return {
            **base,
            "status": status,
            "failure_code": reason,
            "request_id": None,
            "attempt_id": None,
            "check_statuses": {},
            "check_status_counts": {},
            "claim_assessments": {},
            "gate_decisions": {},
            "gate_selection": {},
            "selected_gate_decisions": {},
            "blocked_scopes": [],
            "summary": (
                f"Verification could not start: {status} ({reason}). No check ran and no "
                "protected gate decision exists for this run."
            ),
        }

    def _persist(
        self,
        run_id: str,
        attempt: ExecutionAttempt,
        outcome: VerificationOutcome,
        recorder: Recorder,
    ) -> None:
        store = self.dependencies.store
        for evidence in outcome.evidence:
            store.save_evidence(run_id, evidence)
            recorder.record(
                EventType.VERIFICATION_EVIDENCE_RECORDED, evidence_recorded_payload(evidence)
            )
        for assessment in outcome.assessments:
            store.save_assessment(run_id, assessment, attempt_id=attempt.attempt_id)
            recorder.record(
                EventType.VERIFICATION_CLAIM_ASSESSED,
                claim_assessed_payload(assessment, attempt_id=attempt.attempt_id),
            )
        for decision in outcome.decisions:
            store.save_gate_decision(run_id, decision, attempt_id=attempt.attempt_id)
            recorder.record(
                EventType.VERIFICATION_GATE_DECIDED,
                gate_decided_payload(decision, attempt_id=attempt.attempt_id),
            )

    def _select(
        self,
        request_id: str,
        outcome: VerificationOutcome,
        attempt_status: str,
        recorder: Recorder,
    ) -> dict[str, str]:
        selections: dict[str, str] = {}
        if attempt_status != "completed":
            return {d.scope.key: "not_selectable" for d in outcome.decisions}
        for decision in outcome.decisions:
            try:
                result = self.dependencies.store.select_gate_decision(
                    request_id, decision.scope.key, decision.decision_id
                )
            except GateSelectionConflict:
                selections[decision.scope.key] = "retained_existing"
                continue
            except GateSelectionRejected:
                selections[decision.scope.key] = "rejected"
                continue
            selections[decision.scope.key] = result
            recorder.record(
                EventType.VERIFICATION_GATE_SELECTED,
                gate_selected_payload(decision, selection=result),
            )
        return selections

    @staticmethod
    def _blocked_scopes(policy, selected: Mapping[str, str]) -> tuple[str, ...]:
        scopes = [
            f"protected_requirement:{requirement_id}"
            for requirement_id in policy.publication.required_requirement_ids
        ]
        scopes.append("publication")
        return tuple(scope for scope in scopes if selected.get(scope) != "requirements_satisfied")

    @staticmethod
    def _summary(
        attempt_status: str,
        counts: Mapping[str, int],
        outcome: VerificationOutcome,
        selected: Mapping[str, str],
        blocked: Sequence[str],
    ) -> str:
        checks = ", ".join(f"{status}={count}" for status, count in sorted(counts.items()))
        claims = ", ".join(f"{a.claim_id}={a.status}" for a in outcome.assessments) or "none"
        gates = ", ".join(f"{scope}={status}" for scope, status in sorted(selected.items()))
        effect = f"; blocked scopes: {', '.join(blocked)}" if blocked else ""
        return (
            f"Verification attempt {attempt_status}: checks [{checks or 'none'}]; claim "
            f"support [{claims}]; selected gates [{gates or 'none'}]{effect}. These records "
            "are executable evidence and scoped machine gates, not semantic acceptance."
        )


def verification_digest(output: Mapping[str, JsonValue]) -> str:
    """Digest of the deterministic identities in a stage output (no timestamps)."""

    keys = (
        "request_digest",
        "plan_digest",
        "check_statuses",
        "claim_assessments",
        "gate_decisions",
        "selected_gate_decisions",
    )
    return compute_digest({key: output.get(key) for key in keys})


__all__ = [
    "VERIFICATION_STAGE_VERSION",
    "ProtectedRequirementsNotSatisfied",
    "ReportNormalizer",
    "RolloutMode",
    "VerificationDependencies",
    "VerificationInput",
    "VerificationRollout",
    "VerificationStage",
    "change_provenance_record",
    "claims_from_findings",
    "ground_finding_target",
    "latest_review_result",
    "proposable_templates_prompt",
    "review_result_sha",
    "verification_digest",
]
