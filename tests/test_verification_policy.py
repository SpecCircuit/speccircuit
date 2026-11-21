"""Verification kernel tests: planning, evidence status, claim support, scoped gates (VK2).

The golden fixture pins every deterministic digest for the seeded scenarios. Regenerate it
deliberately with ``UPDATE_VERIFICATION_GOLDEN=1`` after an intentional contract change.
"""

from __future__ import annotations

import json
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from speccircuit_core.execution import (
    ArtifactRef,
    CommandResult,
    ExecutionAttempt,
    ExecutionResult,
    ReportArtifact,
    SourceRevision,
    canonical_json,
)
from speccircuit_verification import (
    CheckParameter,
    CheckProposal,
    ClaimCitation,
    GateScope,
    PlanningError,
    ProtectedCheckTemplate,
    ProtectedRegistry,
    ProtectedResourceError,
    ReportSummary,
    VerificationClaim,
    VerificationOutcome,
    VerificationProfile,
    VerificationRequest,
    VerificationTarget,
    build_run_spec,
    evaluate_attempt,
    load_profiles_from_root,
    plan_checks,
)
from support.execution_fakes import InMemoryArtifactStore

GOLDEN = Path(__file__).parent / "fixtures" / "verification" / "golden" / "pilot_scenarios.json"
BASE = "a" * 40
HEAD = "b" * 40
NOW = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)
LATER = NOW + timedelta(hours=3)
REGISTRY = ProtectedRegistry.installed()
PROFILE = REGISTRY.profile("pilot.python", 1)
POLICY = REGISTRY.policy("pilot.python", 1)
STORE = InMemoryArtifactStore()
ARCHIVE = STORE.store(
    b"deterministic archive bytes",
    media_type="application/x-tar",
    classification="revision_archive",
)
BEHAVIOR_REVISION = "e" * 64


def citation(origin_id: str) -> ClaimCitation:
    return ClaimCitation(
        origin="review_finding",
        origin_id=origin_id,
        review_result_sha="f" * 64,
        file="src/checkout.py",
        start_line=10,
        end_line=12,
    )


def target(kind: str = "step") -> VerificationTarget:
    return VerificationTarget(
        kind=kind,
        behavior_id="behavior_checkout",
        behavior_revision=BEHAVIOR_REVISION,
        step_id="step_authorize" if kind not in {"behavior", "general"} else None,
        branch="yes" if kind == "decision_branch" else None,
    )


def reproduce(test_target: str) -> CheckProposal:
    return CheckProposal(
        template_id="python.pytest.reproduce",
        parameters=(CheckParameter(name="test_target", value=test_target),),
    )


FALSE_FINDING = VerificationClaim(
    claim_id="claim-false-finding",
    kind="defect",
    statement="authorizePayment double-charges when the gateway retries",
    citation=citation("finding-1"),
    severity="high",
    target=target(),
    proposed_checks=(reproduce("tests/test_checkout.py::test_no_double_charge"),),
)
TRUE_DEFECT = VerificationClaim(
    claim_id="claim-true-defect",
    kind="defect",
    statement="refund path drops the audit record",
    citation=citation("finding-2"),
    severity="high",
    target=target("decision_branch"),
    proposed_checks=(reproduce("tests/test_refund.py::test_audit_record_kept"),),
)
CONFORMANCE = VerificationClaim(
    claim_id="claim-suite",
    kind="conformance",
    statement="the repository suite still passes",
    citation=citation("finding-3"),
    target=None,
    proposed_checks=(CheckProposal(template_id="python.pytest"),),
)


def request(
    *claims: VerificationClaim,
    repository: str = "speccircuit/fixtures",
    profile: VerificationProfile = PROFILE,
) -> VerificationRequest:
    return VerificationRequest(
        request_id="req-pilot",
        run_id="run-pilot",
        source=SourceRevision(
            repository=repository, base_sha=BASE, head_sha=HEAD, revision_artifact=ARCHIVE
        ),
        claims=tuple(claims),
        profile_id=profile.profile_id,
        profile_version=profile.version,
        profile_digest=profile.digest(),
        policy_id=POLICY.policy_id,
        policy_version=POLICY.version,
        policy_digest=POLICY.digest(),
        environment=profile.environment,
        limits=profile.limits,
        deadline=NOW + timedelta(minutes=30),
    )


def attempt(req: VerificationRequest, number: int = 1) -> ExecutionAttempt:
    return ExecutionAttempt(
        attempt_id=f"att-{number}",
        request_id=req.request_id,
        run_spec_digest=build_run_spec(req, plan_checks(req, PROFILE, POLICY)).digest(),
        attempt_number=number,
        environment=req.environment.identity(),
        created_at=NOW,
    )


def report_ref(name: str) -> ArtifactRef:
    return STORE.store(
        f"<testsuite name={name!r}/>".encode(),
        media_type="application/xml",
        classification="report",
    )


def junit(path: str, *, tests: int, failures: int = 0, errors: int = 0) -> ReportSummary:
    return ReportSummary(
        kind="junit_xml",
        path=path,
        state="present",
        parse_status="parsed",
        tests=tests,
        failures=failures,
        errors=errors,
        failure_names=("tests/test_refund.py::test_audit_record_kept",) if failures else (),
        artifact=report_ref(path),
    )


Outcome = dict[str, object]


def execute(
    req: VerificationRequest,
    outcomes: dict[str, Outcome],
    *,
    status: str = "completed",
    cancellation_requested: bool = False,
    number: int = 1,
) -> tuple[ExecutionAttempt, ExecutionResult | None, dict[str, tuple[ReportSummary, ...]]]:
    """Script one execution: ``outcomes`` maps template IDs to exit codes and reports."""

    plan = plan_checks(req, PROFILE, POLICY)
    current = attempt(req, number)
    if status == "missing":
        return current, None, {}
    commands: list[CommandResult] = []
    reports: dict[str, tuple[ReportSummary, ...]] = {}
    for index, check in enumerate(plan.executable_checks):
        outcome = outcomes.get(check.template_id)
        if outcome is None:
            commands.append(
                CommandResult(
                    command_index=index,
                    template_id=check.template_id,
                    template_version=check.template_version,
                    status="not_started",
                    duration_ms=0,
                )
            )
            continue
        report_summaries = tuple(outcome.get("reports", ()))
        reports[check.check_id] = report_summaries
        stdout = STORE.store(
            f"stdout for {check.check_id}".encode(),
            media_type="text/plain",
            classification="command_stdout",
        )
        commands.append(
            CommandResult(
                command_index=index,
                template_id=check.template_id,
                template_version=check.template_version,
                status=outcome.get("status", "exited"),
                exit_code=outcome.get("exit_code"),
                signal=outcome.get("signal"),
                limit_exceeded=outcome.get("limit_exceeded"),
                duration_ms=int(outcome.get("duration_ms", 100)),
                stdout=stdout,
                stdout_truncated=bool(outcome.get("stdout_truncated", False)),
                reports=tuple(
                    ReportArtifact(
                        kind=summary.kind,
                        path=summary.path,
                        state=summary.state,
                        artifact=summary.artifact,
                    )
                    for summary in report_summaries
                ),
            )
        )
    result = ExecutionResult(
        attempt_id=current.attempt_id,
        run_spec_digest=current.run_spec_digest,
        status=status,
        commands=tuple(commands),
        started_at=NOW,
        finished_at=NOW + timedelta(seconds=30),
        cancellation_requested=cancellation_requested,
        workspace_destroyed=True,
        failure_code="podman_create_failed" if status == "infrastructure_error" else None,
    )
    return current, result, reports


SUITE = ".speccircuit-verification/junit-pytest.xml"
REPRO = ".speccircuit-verification/junit-reproduce.xml"


def healthy_outcomes(*, true_defect_reproduces: bool) -> dict[str, Outcome]:
    return {
        "python.compileall": {"exit_code": 0},
        "python.pytest": {"exit_code": 0, "reports": (junit(SUITE, tests=12),)},
        "python.pytest.reproduce": {
            "exit_code": 1 if true_defect_reproduces else 0,
            "reports": (junit(REPRO, tests=1, failures=1 if true_defect_reproduces else 0),),
        },
    }


def evaluate(
    req: VerificationRequest,
    outcomes: dict[str, Outcome],
    *,
    status: str = "completed",
    cancellation_requested: bool = False,
    recorded_at: datetime = NOW,
    number: int = 1,
) -> VerificationOutcome:
    current, result, reports = execute(
        req, outcomes, status=status, cancellation_requested=cancellation_requested, number=number
    )
    return evaluate_attempt(req, PROFILE, POLICY, current, result, reports, recorded_at=recorded_at)


def statuses(outcome: VerificationOutcome) -> dict[str, str]:
    return {item.check_id: item.status for item in outcome.evidence}


def by_template(outcome: VerificationOutcome) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {}
    for item in outcome.evidence:
        grouped.setdefault(item.template_id, []).append(item.status)
    return grouped


def gate(outcome: VerificationOutcome, key: str) -> str:
    decision = outcome.decision_for(key)
    assert decision is not None, key
    return decision.status


def assessment(outcome: VerificationOutcome, claim_id: str) -> str:
    return next(a.status for a in outcome.assessments if a.claim_id == claim_id)


# --- installed protected resources -------------------------------------------------------


def test_installed_profile_and_policy_are_strict_versioned_and_digested() -> None:
    assert PROFILE.profile_id == "pilot.python" and PROFILE.version == 1
    assert POLICY.policy_id == "pilot.python" and POLICY.version == 1
    assert PROFILE.digest() == ProtectedRegistry.installed().profile("pilot.python", 1).digest()
    assert {template.template_id for template in PROFILE.templates} == {
        "python.compileall",
        "python.pytest",
        "python.pytest.reproduce",
        "node.test",
    }
    assert PROFILE.environment.network_mode == "none"
    assert PROFILE.environment.image_digest.startswith("sha256:")
    assert POLICY.denied_capabilities == ("credentials", "host_filesystem", "network_egress")
    with pytest.raises(ProtectedResourceError):
        ProtectedRegistry.installed().profile("pilot.python", 2)
    with pytest.raises(ProtectedResourceError):
        ProtectedRegistry.installed().policy("repo.policy", 1)


def test_templates_reject_shell_mutable_images_env_and_unknown_parameters() -> None:
    base = PROFILE.template("python.compileall").model_dump(by_alias=True)
    with pytest.raises(ValidationError, match="shell interpreters"):
        ProtectedCheckTemplate(**{**base, "argv": ["sh", "-c", "python3 -m compileall ."]})
    with pytest.raises(ValidationError, match="cannot be parameterized"):
        ProtectedCheckTemplate(**{**base, "argv": ["{tool}", "-m", "compileall"]})
    with pytest.raises(ValidationError, match="undeclared"):
        ProtectedCheckTemplate(**{**base, "argv": ["python3", "{module}"]})
    with pytest.raises(ValidationError):
        ProtectedCheckTemplate(**{**base, "environment": {"PATH": "/tmp"}})
    with pytest.raises(ValidationError):
        ProtectedCheckTemplate(**{**base, "image": "python:latest"})
    profile = PROFILE.model_dump(by_alias=True)
    with pytest.raises(ValidationError):
        VerificationProfile(
            **{**profile, "environment": {**profile["environment"], "imageDigest": "python:3.12"}}
        )
    with pytest.raises(ValidationError):
        VerificationProfile(
            **{**profile, "environment": {**profile["environment"], "networkMode": "bridge"}}
        )
    with pytest.raises(ValidationError, match="unknown template"):
        VerificationProfile(
            **{**profile, "defaultChecks": [{"templateId": "repo.custom", "parameters": []}]}
        )


def test_operator_root_must_be_absolute_regular_and_not_world_writable(tmp_path: Path) -> None:
    root = tmp_path / "protected"
    root.mkdir()
    (root / "pilot.profile.json").write_text(
        json.dumps(PROFILE.model_dump(mode="json", by_alias=True)), encoding="utf-8"
    )
    loaded = load_profiles_from_root(root)
    assert loaded[0].digest() == PROFILE.digest()
    with pytest.raises(ProtectedResourceError, match="absolute"):
        load_profiles_from_root("relative/root")
    (root / "linked.profile.json").symlink_to(root / "pilot.profile.json")
    with pytest.raises(ProtectedResourceError, match="regular file"):
        load_profiles_from_root(root)
    (root / "linked.profile.json").unlink()
    (root / "pilot.profile.json").chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IWOTH | stat.S_IROTH)
    with pytest.raises(ProtectedResourceError, match="world-writable"):
        load_profiles_from_root(root)
    (root / "pilot.profile.json").chmod(stat.S_IRUSR | stat.S_IWUSR)
    (root / "broken.profile.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(ProtectedResourceError, match="not valid"):
        load_profiles_from_root(root)


# --- planning ----------------------------------------------------------------------------


def test_plan_expands_defaults_requirements_and_proposals_deterministically() -> None:
    req = request(FALSE_FINDING, TRUE_DEFECT, CONFORMANCE)
    plan = plan_checks(req, PROFILE, POLICY)
    assert plan == plan_checks(req, PROFILE, POLICY)
    assert plan.digest() == plan_checks(req, PROFILE, POLICY).digest()
    origins = {(check.template_id, check.origin) for check in plan.checks}
    assert ("python.compileall", "profile_default") in origins
    assert ("python.pytest", "requirement") in origins
    suite = next(check for check in plan.checks if check.template_id == "python.pytest")
    assert suite.requirement_ids == ("req.python-suite",)
    assert suite.claim_ids == ("claim-suite",)
    assert suite.target is None
    reproductions = [c for c in plan.checks if c.template_id == "python.pytest.reproduce"]
    assert len(reproductions) == 2 and all(c.disposition == "execute" for c in reproductions)
    assert {c.claim_ids for c in reproductions} == {
        ("claim-false-finding",),
        ("claim-true-defect",),
    }
    assert {c.target.kind for c in reproductions} == {"step", "decision_branch"}
    for check in plan.executable_checks:
        assert check.command is not None
        assert check.command.argv[0] in {"python3", "node"}
        assert not any(" " in argument for argument in check.command.argv[:1])
    spec = build_run_spec(req, plan)
    assert spec is not None and len(spec.commands) == len(plan.executable_checks)
    assert spec.digest() == build_run_spec(req, plan).digest()
    argv = [c.command.argv for c in reproductions]
    assert any("tests/test_refund.py::test_audit_record_kept" in a for a in argv)


def test_plan_denies_unknown_templates_bad_parameters_and_unapproved_repositories() -> None:
    hostile = VerificationClaim(
        claim_id="claim-hostile",
        kind="defect",
        statement="anything",
        citation=citation("finding-9"),
        proposed_checks=(
            CheckProposal(template_id="repo.make-test"),
            CheckProposal(
                template_id="python.pytest.reproduce",
                parameters=(CheckParameter(name="test_target", value="-k evil"),),
            ),
            CheckProposal(
                template_id="python.pytest.reproduce",
                parameters=(
                    CheckParameter(name="test_target", value="tests/test_a.py"),
                    CheckParameter(name="image", value="python:latest"),
                ),
            ),
            CheckProposal(
                template_id="python.pytest.reproduce",
                parameters=(CheckParameter(name="test_target", value="../../etc/passwd"),),
            ),
            CheckProposal(
                template_id="python.compileall",
                parameters=(CheckParameter(name="shell", value="rm -rf /"),),
            ),
        ),
    )
    plan = plan_checks(request(hostile), PROFILE, POLICY)
    denied = {
        (check.template_id, check.parameters): check
        for check in plan.checks
        if check.disposition == "denied"
    }
    assert len(denied) == 5
    assert all(check.command is None for check in denied.values())
    unknown = next(c for c in denied.values() if c.template_id == "repo.make-test")
    assert "policy_denied_unknown_template" in unknown.rationale_codes
    for check in denied.values():
        if check.template_id != "repo.make-test":
            assert "policy_denied_parameters" in check.rationale_codes
    executable = {check.template_id for check in plan.executable_checks}
    assert executable == {"python.compileall", "python.pytest"}

    foreign = plan_checks(request(CONFORMANCE, repository="evil/repo"), PROFILE, POLICY)
    assert foreign.executable_checks == ()
    assert all("policy_denied_repository" in c.rationale_codes for c in foreign.checks)
    assert build_run_spec(request(CONFORMANCE, repository="evil/repo"), foreign) is None

    with pytest.raises(PlanningError, match="profile identity"):
        req = request(CONFORMANCE)
        plan_checks(
            VerificationRequest(**{**req.model_dump(by_alias=True), "profileDigest": "1" * 64}),
            PROFILE,
            POLICY,
        )


def test_plan_denies_templates_requesting_denied_capabilities() -> None:
    template = PROFILE.template("python.compileall").model_copy(
        update={"template_id": "python.network", "capabilities": ("network_egress",)}
    )
    template = ProtectedCheckTemplate.model_validate(template.model_dump(by_alias=True))
    profile = VerificationProfile.model_validate(
        {
            **PROFILE.model_dump(by_alias=True),
            "templates": [
                *[t.model_dump(by_alias=True) for t in PROFILE.templates],
                template.model_dump(by_alias=True),
            ],
        }
    )
    claim = CONFORMANCE.model_copy(
        update={"proposed_checks": (CheckProposal(template_id="python.network"),)}
    )
    req = request(
        VerificationClaim.model_validate(claim.model_dump(by_alias=True)), profile=profile
    )
    plan = plan_checks(req, profile, POLICY)
    network = next(c for c in plan.checks if c.template_id == "python.network")
    assert network.disposition == "denied"
    assert "policy_denied_capability" in network.rationale_codes


def test_plan_enforces_check_budget_visibly() -> None:
    claims = tuple(
        VerificationClaim(
            claim_id=f"claim-{index}",
            kind="defect",
            statement="x",
            citation=citation(f"finding-{index}"),
            proposed_checks=(reproduce(f"tests/test_{index}.py"),),
        )
        for index in range(40)
    )
    plan = plan_checks(request(*claims), PROFILE, POLICY)
    assert len(plan.checks) == 42
    assert len(plan.executable_checks) == POLICY.max_checks_per_request
    over_budget = [c for c in plan.checks if "policy_denied_check_budget" in c.rationale_codes]
    assert len(over_budget) == 10 and all(c.disposition == "denied" for c in over_budget)


# --- evidence, assessment, gates ---------------------------------------------------------


def test_seeded_false_finding_is_contradicted_and_true_defect_is_supported() -> None:
    req = request(FALSE_FINDING, TRUE_DEFECT, CONFORMANCE)
    plan = plan_checks(req, PROFILE, POLICY)
    current = attempt(req)
    outcomes = healthy_outcomes(true_defect_reproduces=True)
    commands: list[CommandResult] = []
    reports: dict[str, tuple[ReportSummary, ...]] = {}
    for index, check in enumerate(plan.executable_checks):
        if check.template_id == "python.pytest.reproduce":
            reproduces = "claim-true-defect" in check.claim_ids
            summary = junit(REPRO, tests=1, failures=1 if reproduces else 0)
            exit_code = 1 if reproduces else 0
            reports[check.check_id] = (summary,)
        else:
            outcome = outcomes[check.template_id]
            exit_code = int(outcome["exit_code"])
            reports[check.check_id] = tuple(outcome.get("reports", ()))
        commands.append(
            CommandResult(
                command_index=index,
                template_id=check.template_id,
                template_version=check.template_version,
                status="exited",
                exit_code=exit_code,
                duration_ms=50,
                reports=tuple(
                    ReportArtifact(kind=s.kind, path=s.path, state=s.state, artifact=s.artifact)
                    for s in reports[check.check_id]
                ),
            )
        )
    execution = ExecutionResult(
        attempt_id=current.attempt_id,
        run_spec_digest=current.run_spec_digest,
        status="completed",
        commands=tuple(commands),
        started_at=NOW,
        finished_at=NOW + timedelta(seconds=5),
        workspace_destroyed=True,
    )
    outcome = evaluate_attempt(req, PROFILE, POLICY, current, execution, reports, recorded_at=NOW)

    assert assessment(outcome, "claim-false-finding") == "contradicted"
    assert assessment(outcome, "claim-true-defect") == "supported"
    assert assessment(outcome, "claim-suite") == "supported"
    true_defect = next(a for a in outcome.assessments if a.claim_id == "claim-true-defect")
    assert "claim_supported_by_reproduction" in true_defect.rationale_codes
    assert true_defect.authority == "evidence_only"
    assert true_defect.target is not None and true_defect.target.kind == "decision_branch"
    assert true_defect.citation.origin_id == "finding-2"
    false_finding = next(a for a in outcome.assessments if a.claim_id == "claim-false-finding")
    assert "claim_contradicted_by_counterexample" in false_finding.rationale_codes
    # A contradicted defect claim proves nothing about defect absence: the suite gate does
    # not cite it, and the requirement is blocked by the separately supported defect.
    requirement = outcome.decision_for("protected_requirement:req.python-suite")
    assert requirement is not None and requirement.status == "blocked"
    assert "gate_requirement_blocked_by_supported_defect" in requirement.rationale_codes
    assert requirement.assessment_ids == (true_defect.assessment_id,)
    assert requirement.authority == "protected_machine_gate"
    publication = outcome.decision_for("publication")
    assert publication is not None and publication.status == "blocked"
    assert "gate_publication_blocked_by_supported_defect" in publication.rationale_codes
    assert publication.dependent_decision_ids == (requirement.decision_id,)
    assert by_template(outcome)["python.pytest"] == ["passed"]
    assert sorted(by_template(outcome)["python.pytest.reproduce"]) == ["failed", "passed"]


def test_passing_suite_satisfies_requirement_without_accepting_behavior() -> None:
    req = request(FALSE_FINDING, CONFORMANCE)
    outcome = evaluate(req, healthy_outcomes(true_defect_reproduces=False))
    assert gate(outcome, "protected_requirement:req.python-suite") == "requirements_satisfied"
    assert gate(outcome, "publication") == "requirements_satisfied"
    assert assessment(outcome, "claim-false-finding") == "contradicted"
    for decision in outcome.decisions:
        assert decision.authority == "protected_machine_gate"
        assert "semantic" not in canonical_json(decision)
    assert outcome.authority == "evidence_only"


@pytest.mark.parametrize(
    ("outcomes", "expected_suite", "expected_gate"),
    [
        (
            {"python.pytest": {"exit_code": 1, "reports": (junit(SUITE, tests=3, failures=1),)}},
            "failed",
            "blocked",
        ),
        ({"python.pytest": {"exit_code": 0, "reports": ()}}, "incomplete", "inconclusive"),
        (
            {
                "python.pytest": {
                    "exit_code": 0,
                    "reports": (
                        ReportSummary(
                            kind="junit_xml",
                            path=SUITE,
                            state="missing",
                            parse_status="not_parsed",
                        ),
                    ),
                }
            },
            "incomplete",
            "inconclusive",
        ),
        (
            {
                "python.pytest": {
                    "exit_code": 0,
                    "reports": (
                        ReportSummary(
                            kind="junit_xml",
                            path=SUITE,
                            state="present",
                            parse_status="parse_failed",
                            parse_error_code="xml_entity_expansion",
                            artifact=report_ref("bomb"),
                        ),
                    ),
                }
            },
            "incomplete",
            "inconclusive",
        ),
        (
            {
                "python.pytest": {
                    "exit_code": 0,
                    "reports": (
                        ReportSummary(
                            kind="junit_xml",
                            path=SUITE,
                            state="truncated",
                            parse_status="parsed",
                            tests=4,
                            artifact=report_ref("truncated"),
                        ),
                    ),
                }
            },
            "incomplete",
            "inconclusive",
        ),
        (
            {"python.pytest": {"exit_code": 0, "reports": (junit(SUITE, tests=0),)}},
            "incomplete",
            "inconclusive",
        ),
        (
            {"python.pytest": {"exit_code": 2, "reports": (junit(SUITE, tests=4),)}},
            "incomplete",
            "inconclusive",
        ),
        (
            {"python.pytest": {"status": "timed_out", "duration_ms": 900_000}},
            "incomplete",
            "inconclusive",
        ),
        (
            {"python.pytest": {"status": "limit_exceeded", "limit_exceeded": "memory"}},
            "incomplete",
            "inconclusive",
        ),
        ({"python.pytest": {"status": "signaled", "signal": 9}}, "incomplete", "inconclusive"),
        ({}, "incomplete", "inconclusive"),
    ],
)
def test_non_pass_suite_evidence_never_satisfies_the_requirement(
    outcomes: dict[str, Outcome], expected_suite: str, expected_gate: str
) -> None:
    req = request(CONFORMANCE)
    outcome = evaluate(req, {"python.compileall": {"exit_code": 0}, **outcomes})
    assert by_template(outcome)["python.pytest"] == [expected_suite]
    assert gate(outcome, "protected_requirement:req.python-suite") == expected_gate
    assert gate(outcome, "publication") == expected_gate
    if expected_suite == "incomplete":
        assert assessment(outcome, "claim-suite") == "inconclusive"
    suite = next(e for e in outcome.evidence if e.template_id == "python.pytest")
    assert "check_passed" not in suite.rationale_codes


def test_infrastructure_error_cancellation_and_policy_denial_stay_distinct() -> None:
    req = request(FALSE_FINDING, CONFORMANCE)
    infra = evaluate(req, {}, status="infrastructure_error")
    assert set(statuses(infra).values()) == {"infrastructure_error"}
    assert gate(infra, "protected_requirement:req.python-suite") == "inconclusive"
    assert gate(infra, "publication") == "inconclusive"
    assert assessment(infra, "claim-false-finding") == "inconclusive"
    assert all("infrastructure_error" in e.rationale_codes for e in infra.evidence)

    missing = evaluate(req, {}, status="missing")
    assert set(statuses(missing).values()) == {"infrastructure_error"}

    cancelled = evaluate(req, {}, status="cancelled", cancellation_requested=True)
    assert set(statuses(cancelled).values()) == {"cancelled"}
    assert gate(cancelled, "protected_requirement:req.python-suite") == "inconclusive"
    assert assessment(cancelled, "claim-false-finding") == "inconclusive"

    denied_request = request(FALSE_FINDING, CONFORMANCE, repository="evil/repo")
    plan = plan_checks(denied_request, PROFILE, POLICY)
    current = ExecutionAttempt(
        attempt_id="att-denied",
        request_id=denied_request.request_id,
        run_spec_digest="0" * 64,
        attempt_number=1,
        environment=denied_request.environment.identity(),
        created_at=NOW,
    )
    denied = evaluate_attempt(
        denied_request, PROFILE, POLICY, current, None, {}, recorded_at=NOW, plan=plan
    )
    assert set(statuses(denied).values()) == {"policy_denied"}
    assert all(e.process is None for e in denied.evidence)
    assert gate(denied, "protected_requirement:req.python-suite") == "policy_denied"
    assert gate(denied, "publication") == "policy_denied"
    assert assessment(denied, "claim-false-finding") == "inconclusive"
    assert {"infrastructure_error", "cancelled", "policy_denied"} == {
        next(iter(set(statuses(o).values()))) for o in (infra, cancelled, denied)
    }


def test_conflicting_reproductions_leave_the_claim_inconclusive() -> None:
    claim = VerificationClaim(
        claim_id="claim-conflict",
        kind="defect",
        statement="flaky defect",
        citation=citation("finding-7"),
        severity="critical",
        proposed_checks=(reproduce("tests/test_a.py"), reproduce("tests/test_b.py")),
    )
    req = request(claim)
    plan = plan_checks(req, PROFILE, POLICY)
    current = attempt(req)
    commands: list[CommandResult] = []
    reports: dict[str, tuple[ReportSummary, ...]] = {}
    for index, check in enumerate(plan.executable_checks):
        if check.template_id == "python.pytest.reproduce":
            fails = "tests/test_a.py" in check.command.argv
            reports[check.check_id] = (junit(REPRO, tests=1, failures=1 if fails else 0),)
            exit_code = 1 if fails else 0
        elif check.template_id == "python.pytest":
            reports[check.check_id] = (junit(SUITE, tests=5),)
            exit_code = 0
        else:
            exit_code = 0
        commands.append(
            CommandResult(
                command_index=index,
                template_id=check.template_id,
                template_version=check.template_version,
                status="exited",
                exit_code=exit_code,
                duration_ms=1,
            )
        )
    execution = ExecutionResult(
        attempt_id=current.attempt_id,
        run_spec_digest=current.run_spec_digest,
        status="completed",
        commands=tuple(commands),
        started_at=NOW,
        finished_at=NOW,
        workspace_destroyed=True,
    )
    outcome = evaluate_attempt(req, PROFILE, POLICY, current, execution, reports, recorded_at=NOW)
    conflict = outcome.assessments[0]
    assert conflict.status == "inconclusive"
    assert "claim_inconclusive_conflicting_evidence" in conflict.rationale_codes
    assert {c.contribution for c in conflict.evidence} == {"supports", "contradicts"}
    # Both results stay visible; the critical claim does not block because it is not supported.
    assert sorted(by_template(outcome)["python.pytest.reproduce"]) == ["failed", "passed"]
    assert gate(outcome, "protected_requirement:req.python-suite") == "requirements_satisfied"


def test_passing_regression_suite_does_not_contradict_a_defect_claim() -> None:
    claim = VerificationClaim(
        claim_id="claim-unlinked",
        kind="defect",
        statement="defect without reproduction",
        citation=citation("finding-8"),
        severity="high",
        proposed_checks=(CheckProposal(template_id="python.pytest"),),
    )
    outcome = evaluate(request(claim), healthy_outcomes(true_defect_reproduces=False))
    assessment_record = outcome.assessments[0]
    assert assessment_record.status == "inconclusive"
    assert "claim_inconclusive_non_decisive_evidence" in assessment_record.rationale_codes
    assert [c.contribution for c in assessment_record.evidence] == ["inconclusive"]


def test_identical_inputs_produce_byte_identical_records_and_timestamps_do_not_matter() -> None:
    req = request(FALSE_FINDING, TRUE_DEFECT, CONFORMANCE)
    first = evaluate(req, healthy_outcomes(true_defect_reproduces=False), recorded_at=NOW)
    second = evaluate(req, healthy_outcomes(true_defect_reproduces=False), recorded_at=NOW)
    assert canonical_json(first) == canonical_json(second)
    later = evaluate(req, healthy_outcomes(true_defect_reproduces=False), recorded_at=LATER)
    assert [e.digest for e in later.evidence] == [e.digest for e in first.evidence]
    assert [a.digest for a in later.assessments] == [a.digest for a in first.assessments]
    assert [d.digest for d in later.decisions] == [d.digest for d in first.decisions]
    assert [d.decision_id for d in later.decisions] == [d.decision_id for d in first.decisions]
    assert later.evidence[0].recorded_at != first.evidence[0].recorded_at
    retry = evaluate(req, healthy_outcomes(true_defect_reproduces=False), number=2)
    assert [e.evidence_id for e in retry.evidence] != [e.evidence_id for e in first.evidence]
    assert [e.attempt_number for e in retry.evidence] == [2] * len(retry.evidence)


def test_records_carry_complete_identity_and_reject_tampering() -> None:
    req = request(TRUE_DEFECT, CONFORMANCE)
    outcome = evaluate(req, healthy_outcomes(true_defect_reproduces=True))
    for evidence in outcome.evidence:
        assert evidence.request_digest == req.digest()
        assert evidence.profile_digest == PROFILE.digest()
        assert evidence.policy_digest == POLICY.digest()
        assert evidence.environment.image_digest == PROFILE.environment.image_digest
        assert evidence.source.revision_artifact == ARCHIVE
        assert evidence.template_version == 1
        flipped = "failed" if evidence.status != "failed" else "passed"
        with pytest.raises(ValidationError, match="digest does not match"):
            evidence.model_validate({**evidence.model_dump(by_alias=True), "status": flipped})
    for record in outcome.assessments:
        dumped = record.model_dump(by_alias=True)
        flipped = "supported" if record.status != "supported" else "contradicted"
        with pytest.raises(ValidationError, match="digest does not match"):
            type(record).model_validate({**dumped, "status": flipped})
    for record in outcome.decisions:
        dumped = record.model_dump(by_alias=True)
        flipped = "blocked" if record.status != "blocked" else "requirements_satisfied"
        with pytest.raises(ValidationError, match="digest does not match"):
            type(record).model_validate({**dumped, "status": flipped})
    assert GateScope(kind="publication").key == "publication"
    with pytest.raises(ValidationError):
        GateScope(kind="publication", requirement_id="req.python-suite")
    with pytest.raises(ValidationError):
        VerificationTarget(kind="step", behavior_id="b", behavior_revision=BEHAVIOR_REVISION)
    with pytest.raises(ValidationError):
        VerificationTarget(kind="decision_branch", step_id="s")


def test_publication_scope_without_requirements_is_inconclusive_not_vacuously_satisfied() -> None:
    policy_document = {
        **POLICY.model_dump(by_alias=True),
        "requirements": [],
        "publication": {"requiredRequirementIds": [], "blockOnSupportedDefectMinSeverity": None},
    }
    from speccircuit_verification import VerificationPolicy

    empty_policy = VerificationPolicy.model_validate(policy_document)
    req = VerificationRequest.model_validate(
        {
            **request(CONFORMANCE).model_dump(by_alias=True),
            "policyDigest": empty_policy.digest(),
        }
    )
    plan = plan_checks(req, PROFILE, empty_policy)
    current = ExecutionAttempt(
        attempt_id="att-empty",
        request_id=req.request_id,
        run_spec_digest=build_run_spec(req, plan).digest(),
        attempt_number=1,
        environment=req.environment.identity(),
        created_at=NOW,
    )
    outcome = evaluate_attempt(req, PROFILE, empty_policy, current, None, {}, recorded_at=NOW)
    assert [d.scope.kind for d in outcome.decisions] == ["publication"]
    assert outcome.decisions[0].status == "inconclusive"
    assert "gate_no_requirements_in_scope" in outcome.decisions[0].rationale_codes


def test_golden_pilot_scenarios_pin_every_deterministic_digest() -> None:
    scenarios = {
        "all_reproductions_fail_and_block": (
            request(FALSE_FINDING, TRUE_DEFECT, CONFORMANCE),
            healthy_outcomes(true_defect_reproduces=True),
        ),
        "healthy": (
            request(FALSE_FINDING, CONFORMANCE),
            healthy_outcomes(true_defect_reproduces=False),
        ),
        "suite_failed": (
            request(CONFORMANCE),
            {
                "python.compileall": {"exit_code": 0},
                "python.pytest": {"exit_code": 1, "reports": (junit(SUITE, tests=3, failures=1),)},
            },
        ),
    }
    actual: dict[str, object] = {
        "profile_digest": PROFILE.digest(),
        "policy_digest": POLICY.digest(),
    }
    for name, (req, outcomes) in scenarios.items():
        outcome = evaluate(req, outcomes)
        actual[name] = {
            "request_digest": req.digest(),
            "plan_digest": outcome.plan.digest(),
            "evidence": {e.check_id: [e.status, e.digest] for e in outcome.evidence},
            "assessments": {a.claim_id: [a.status, a.digest] for a in outcome.assessments},
            "decisions": {d.scope.key: [d.status, d.digest] for d in outcome.decisions},
        }
    if os.environ.get("UPDATE_VERIFICATION_GOLDEN") == "1":
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_text(json.dumps(actual, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    expected = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert actual == expected
