"""End-to-end SpecCircuit PR verification (step 6) and local verification stage (VK8).

Executes the real flow with the real kernel, store, artifact root, and JUnit normalizer;
only the sandbox executor and revision provider are scripted. No LLM call happens at
assessment or gate time: the scripted LLM has no turns left once the review step ends.
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import tarfile
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from speccircuit_adapters import (
    LocalArtifactRoot,
    SQLiteVerificationStore,
    normalize_command_reports,
)
from speccircuit_adapters.execution import EnvironmentRunExecutor, PodmanExecutionEnvironment
from speccircuit_adapters.vcs import GitHubRevisionArtifactProvider
from speccircuit_adapters.vcs.archive_policy import PREFIXED_ARCHIVE_MEDIA_TYPE
from speccircuit_core.events import EventType, Recorder, SQLiteEventStore
from speccircuit_core.execution import (
    ArtifactStore,
    CommandResult,
    ExecutionAttempt,
    ExecutionResult,
    ReportArtifact,
    RevisionUnsupportedError,
    RunSpec,
    SourceRevision,
)
from speccircuit_core.models import LLMContent, LLMTurn, LLMUsage
from speccircuit_core.projections import ProjectionStore
from speccircuit_pr_review import (
    COMPLETE_STEP_NAME,
    LOCAL_FLOW_NAME,
    PR_REVIEW_FLOW_NAME,
    VERIFICATION_RERUN_KEY,
    VERIFICATION_STEP_NAME,
    LegacyManifestError,
    LocalReviewDependencies,
    LocalReviewOrchestrator,
    PrReviewArtifactStore,
    PrReviewConfig,
    PrReviewDependencies,
    PrReviewOrchestrator,
    VerificationDependencies,
    VerificationRollout,
)
from speccircuit_verification import ProtectedRegistry, VerificationProfile
from speccircuit_verification.events import SAFE_PAYLOAD_KEYS
from support.db import migrated_path, migrated_url
from support.host_sandbox import HostProcessPodman
from test_pr_review import (
    FailingFixtureBehaviorAnalyzer,
    FakeKnowledgeStore,
    FixtureBehaviorAnalyzer,
    FixtureVcs,
    ScriptedLlm,
    scripted_turns,
)

REPOSITORY = "acme/widget"
FALSE_TARGET = "tests/test_checkout.py::test_no_double_charge"
TRUE_TARGET = "tests/test_refund.py::test_audit_record_kept"
NOW = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)


def _junit(*, passed: bool, name: str) -> bytes:
    classname, _, case = name.partition("::")
    body = "" if passed else '<failure message="assert 2 == 1">AssertionError</failure>'
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<testsuite name="pytest" tests="1"><testcase classname="{classname}" '
        f'name="{case}">{body}</testcase></testsuite>'
    ).encode()


def _suite_junit(passing: int = 3) -> bytes:
    cases = "".join(
        f'<testcase classname="tests.test_suite" name="test_{index}" />'
        for index in range(passing)
    )
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<testsuite name="pytest" tests="{passing}">{cases}</testsuite>'
    ).encode()


class ScriptedExecutor:
    """Runs no code: answers each approved command from the seeded scenario."""

    def __init__(
        self,
        *,
        failing_targets: frozenset[str] = frozenset({TRUE_TARGET}),
        raise_error: Exception | None = None,
        suite_passes: bool = True,
        unstartable_targets: frozenset[str] = frozenset(),
    ) -> None:
        self.failing_targets = failing_targets
        # Reproduction targets whose runner exits before writing its report, as a
        # JavaScript runner does when the repository's dependencies are not installed.
        self.unstartable_targets = unstartable_targets
        self.raise_error = raise_error
        self.suite_passes = suite_passes
        self.attempts: list[ExecutionAttempt] = []
        self.specs: list[RunSpec] = []
        self.cancelled: list[str] = []

    def execute(self, spec: RunSpec, attempt: ExecutionAttempt, artifacts: ArtifactStore):
        self.attempts.append(attempt)
        self.specs.append(spec)
        if self.raise_error is not None:
            raise self.raise_error
        commands: list[CommandResult] = []
        for index, command in enumerate(spec.commands):
            assert command.argv[0] in {"python3", "node"}
            reports: list[ReportArtifact] = []
            exit_code = 0
            for expected in command.expected_reports:
                if command.template_id.endswith(".reproduce"):
                    target = command.argv[-1]
                    if target in self.unstartable_targets:
                        reports.append(
                            ReportArtifact(kind=expected.kind, path=expected.path, state="missing")
                        )
                        exit_code = 1
                        continue
                    passed = target not in self.failing_targets
                    content = _junit(passed=passed, name=target)
                    exit_code = 0 if passed else 1
                else:
                    content = _suite_junit() if self.suite_passes else _junit(
                        passed=False, name="tests.test_suite::test_regressed"
                    )
                    exit_code = 0 if self.suite_passes else 1
                ref = artifacts.store(
                    content, media_type="application/xml", classification="report"
                )
                reports.append(
                    ReportArtifact(
                        kind=expected.kind, path=expected.path, state="present", artifact=ref
                    )
                )
            stdout = artifacts.store(
                f"ran {command.template_id}".encode(),
                media_type="text/plain",
                classification="command_stdout",
            )
            commands.append(
                CommandResult(
                    command_index=index,
                    template_id=command.template_id,
                    template_version=command.template_version,
                    status="exited",
                    exit_code=exit_code,
                    duration_ms=5,
                    stdout=stdout,
                    reports=tuple(reports),
                )
            )
        return ExecutionResult(
            attempt_id=attempt.attempt_id,
            run_spec_digest=spec.digest(),
            status="completed",
            commands=tuple(commands),
            started_at=NOW,
            finished_at=NOW,
            workspace_destroyed=True,
        )

    def cancel(self, attempt_id: str) -> bool:
        self.cancelled.append(attempt_id)
        return True


class ScriptedRevisionProvider:
    def __init__(self, *, unsupported: bool = False) -> None:
        self.unsupported = unsupported
        self.calls: list[SourceRevision] = []

    def materialize_revision(self, source: SourceRevision, artifacts) -> SourceRevision:
        self.calls.append(source)
        if self.unsupported:
            raise RevisionUnsupportedError("revision_provider_unsupported")
        ref = artifacts.store(
            f"archive:{source.head_sha}".encode(),
            media_type="application/x-tar",
            classification="revision_archive",
        )
        return SourceRevision(**{**source.model_dump(), "revision_artifact": ref})


def registry_for(repository: str = REPOSITORY) -> ProtectedRegistry:
    installed = ProtectedRegistry.installed()
    profile = installed.profile("pilot.python", 1)
    approved = VerificationProfile.model_validate(
        {**profile.model_dump(by_alias=True), "approvedRepositories": [repository]}
    )
    return ProtectedRegistry(profiles=(approved,), policies=installed.policies)


def review_turns(*findings: dict) -> tuple[LLMTurn, LLMTurn]:
    tool_turn, _ = scripted_turns()
    result = {
        "findings": list(findings),
        "summary": "Seeded findings.",
        "confidence": 0.9,
    }
    final_turn = LLMTurn(
        content=(LLMContent(type="text", text=json.dumps(result)),),
        stop_reason="end_turn",
        usage=LLMUsage(tokens_in=30, tokens_out=12, cost=0.03),
    )
    return tool_turn, final_turn


def finding(target: str, *, severity: str = "high", lines=(4, 4)) -> dict:
    return {
        "category": "correctness",
        "severity": severity,
        "file": "src/service.py",
        "lines": list(lines),
        "explanation": f"Reproduced by {target}.",
        "confidence": 0.9,
        "proposed_checks": [
            {"template_id": "python.pytest.reproduce", "parameters": {"test_target": target}}
        ],
    }


def build(
    tmp_path: Path,
    *,
    turns=None,
    executor=None,
    provider=None,
    rollout: VerificationRollout | None = None,
    analyzer=None,
    registry: ProtectedRegistry | None = None,
    clock=None,
):
    database = tmp_path / "step6.sqlite"
    events = SQLiteEventStore(migrated_url(database))
    store = SQLiteVerificationStore(migrated_path(database))
    artifact_root = tmp_path / "artifacts"
    executor = executor or ScriptedExecutor()
    provider = provider or ScriptedRevisionProvider()
    verification = VerificationDependencies(
        registry=registry or registry_for(),
        rollout=rollout or VerificationRollout(mode="shadow"),
        store=store,
        artifacts_for_run=lambda run_id: LocalArtifactRoot(artifact_root, run_id=run_id),
        revision_provider=provider,
        report_normalizer=lambda check, command, artifacts: normalize_command_reports(
            check, command, artifacts
        ),
        executor=executor,
        clock=clock or (lambda: NOW),
    )
    llm = ScriptedLlm(turns or review_turns(finding(FALSE_TARGET), finding(TRUE_TARGET)))
    from speccircuit_core.graph import GraphStore

    dependencies = PrReviewDependencies(
        vcs=FixtureVcs(),
        llm=llm,
        knowledge=FakeKnowledgeStore(),
        event_store=events,
        graph_store=GraphStore(migrated_path(database)),
        artifacts=PrReviewArtifactStore(migrated_path(database)),
        behavior_analyzer=analyzer or FixtureBehaviorAnalyzer(),
        verification=verification,
    )
    orchestrator = PrReviewOrchestrator(
        dependencies,
        PrReviewConfig(
            tool_call_budget=2, max_turns=3, max_source_files=4, model="fixture-model"
        ),
    )
    return orchestrator, store, events, executor, provider, llm


def step_output(events, run_id: str, name: str) -> dict:
    outputs = [
        event.payload["output"]
        for event in events.read(run_id)
        if str(event.type) == EventType.STEP_COMPLETED and event.payload["name"] == name
    ]
    assert outputs, f"no completed step named {name}"
    return outputs[-1]


def test_step_6_marks_false_finding_contradicted_and_true_defect_supported(
    tmp_path: Path,
) -> None:
    orchestrator, store, events, executor, provider, llm = build(tmp_path)
    vcs_url = FixtureVcs().metadata.url

    result = orchestrator.start(vcs_url, run_id="seeded")

    assert result.status == "completed"
    assert orchestrator.definition.name == PR_REVIEW_FLOW_NAME
    assert [step.name for step in orchestrator.definition.steps][5] == VERIFICATION_STEP_NAME
    assert llm.turns == []  # no LLM call at assessment or gate time
    output = step_output(events, "seeded", VERIFICATION_STEP_NAME)
    assert output["status"] == "completed"
    assert output["mode"] == "shadow" and output["gate_effect"] == "shadow"
    assert output["authority"] == "evidence_only"
    assert output["blocked_scopes"] == []

    assessments = output["claim_assessments"]
    assert sorted(assessments.values()) == ["contradicted", "supported"]
    stored = store.list_assessments(output["request_id"])
    by_target = {a.citation.origin_id: a for a in stored}
    assert by_target["finding-0"].status == "contradicted"
    assert by_target["finding-1"].status == "supported"
    assert by_target["finding-1"].severity == "high"
    # Grounding is conservative: the fixture's only behavior step cites src/service.py:4,
    # so both findings bind to that exact step of the after revision, no more.
    for assessment in stored:
        assert assessment.target is not None and assessment.target.kind == "step"
        assert assessment.citation.review_result_sha is not None
        assert assessment.citation.comparison_id is not None

    counts = output["check_status_counts"]
    assert counts == {"failed": 1, "passed": 3}
    gates = output["gate_decisions"]
    assert gates["protected_requirement:req.python-suite"] == "blocked"
    assert gates["publication"] == "blocked"
    requirement = next(
        d
        for d in store.list_gate_decisions(output["request_id"])
        if d.scope.key == "protected_requirement:req.python-suite"
    )
    assert "gate_requirement_blocked_by_supported_defect" in requirement.rationale_codes
    assert output["gate_selection"] == {
        "protected_requirement:req.python-suite": "selected",
        "publication": "selected",
    }
    assert output["selected_gate_decisions"] == gates
    # The suite itself passed; a blocked gate is not a claim that behavior is wrong, and a
    # contradicted defect claim is not a claim that the behavior is correct.
    evidence = store.list_evidence(output["request_id"])
    suite = next(e for e in evidence if e.template_id == "python.pytest")
    assert suite.status == "passed" and suite.reports[0].tests == 3
    assert all(e.environment.network_mode == "none" for e in evidence)
    assert all(e.source.revision_artifact is not None for e in evidence)
    assert executor.attempts[0].attempt_number == 1
    assert provider.calls[0].head_sha == "a" * 40

    complete = step_output(events, "seeded", COMPLETE_STEP_NAME)
    assert complete["verification"]["status"] == "completed"
    assert complete["verification"]["gate_effect"] == "shadow"
    assert "not human acceptance" in complete["summary"]

    recorded = list(events.read("seeded"))
    types = [str(event.type) for event in recorded]
    for expected in (
        EventType.VERIFICATION_REQUESTED,
        EventType.VERIFICATION_ATTEMPT_STARTED,
        EventType.VERIFICATION_EVIDENCE_RECORDED,
        EventType.VERIFICATION_CLAIM_ASSESSED,
        EventType.VERIFICATION_GATE_DECIDED,
        EventType.VERIFICATION_GATE_SELECTED,
        EventType.VERIFICATION_WORKSPACE_DESTROYED,
    ):
        assert expected in types
    serialized = json.dumps([event.payload for event in recorded])
    assert str(tmp_path) not in serialized
    assert "ran python" not in serialized
    assert "<testsuite" not in serialized
    for event in recorded:
        if str(event.type).startswith("verification_"):
            assert set(event.payload) <= SAFE_PAYLOAD_KEYS
    assert store.list_change_provenance("seeded")
    projections = ProjectionStore(migrated_url(tmp_path / 'proj.sqlite'))
    projections.rebuild(events)
    assert [s["status"] for s in projections.list_steps("seeded")] == (
        ["completed"] * 6 + ["skipped", "skipped", "completed"]
    )
    projections.close()


def test_healthy_run_satisfies_requirement_without_semantic_acceptance(tmp_path: Path) -> None:
    orchestrator, store, events, *_ = build(
        tmp_path,
        turns=review_turns(finding(FALSE_TARGET)),
        executor=ScriptedExecutor(failing_targets=frozenset()),
    )
    assert orchestrator.start(FixtureVcs().metadata.url, run_id="healthy").status == "completed"
    output = step_output(events, "healthy", VERIFICATION_STEP_NAME)
    assert output["selected_gate_decisions"] == {
        "protected_requirement:req.python-suite": "requirements_satisfied",
        "publication": "requirements_satisfied",
    }
    assert list(output["claim_assessments"].values()) == ["contradicted"]
    for decision in store.list_gate_decisions(output["request_id"]):
        assert decision.authority == "protected_machine_gate"
        assert "accept" not in " ".join(decision.rationale_codes)


def test_github_revision_provider_yields_real_evidence_not_unsupported(tmp_path: Path) -> None:
    """GitHub verification parity: the real tarball provider feeds the same kernel path."""

    head = FixtureVcs().metadata.source_revision
    downloads: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        downloads.append(request)
        if request.url.host == "api.github.com":
            assert request.url.path == f"/repos/{REPOSITORY}/tarball/{head}"
            return httpx.Response(
                302,
                headers={
                    "location": f"https://codeload.github.com/{REPOSITORY}/legacy.tar.gz/{head}"
                },
            )
        assert "authorization" not in request.headers
        return httpx.Response(
            200,
            content=b"\x1f\x8bopaque",
            headers={"content-type": "application/x-gzip"},
        )

    events_for_provider = SQLiteEventStore(migrated_url(tmp_path / 'provider.sqlite'))
    provider = GitHubRevisionArtifactProvider(
        recorder=Recorder(events_for_provider, "github-parity", "test"),
        client=httpx.Client(
            transport=httpx.MockTransport(handler),
            headers={"Authorization": "Bearer read-token"},
        ),
    )
    orchestrator, store, events, executor, *_ = build(tmp_path, provider=provider)
    result = orchestrator.start(FixtureVcs().metadata.url, run_id="github-parity")

    assert result.status == "completed"
    output = step_output(events, "github-parity", VERIFICATION_STEP_NAME)
    assert output["status"] == "completed"
    assert output.get("failure_code") is None
    assert sorted(output["claim_assessments"].values()) == ["contradicted", "supported"]
    evidence = store.list_evidence(output["request_id"])
    assert evidence
    for item in evidence:
        assert item.source.revision_artifact is not None
        assert item.source.revision_artifact.media_type == PREFIXED_ARCHIVE_MEDIA_TYPE
    assert executor.specs[0].source.revision_artifact.media_type == PREFIXED_ARCHIVE_MEDIA_TYPE
    assert [request.url.host for request in downloads] == [
        "api.github.com",
        "codeload.github.com",
    ]
    events_for_provider.close()


def test_unsupported_provider_is_explicit_and_never_pass(tmp_path: Path) -> None:
    orchestrator, store, events, executor, *_ = build(
        tmp_path, provider=ScriptedRevisionProvider(unsupported=True)
    )
    assert orchestrator.start(FixtureVcs().metadata.url, run_id="unsupported").status == "completed"
    output = step_output(events, "unsupported", VERIFICATION_STEP_NAME)
    assert output["status"] == "unsupported"
    assert output["failure_code"] == "revision_provider_unsupported"
    assert output["request_id"] is None and output["gate_decisions"] == {}
    assert executor.attempts == []
    assert store.list_requests("unsupported") == ()
    complete = step_output(events, "unsupported", COMPLETE_STEP_NAME)
    assert complete["verification"]["status"] == "unsupported"


def test_infrastructure_error_yields_explicit_evidence_and_inconclusive_gates(
    tmp_path: Path,
) -> None:
    orchestrator, store, events, *_ = build(
        tmp_path, executor=ScriptedExecutor(raise_error=RuntimeError("podman exploded"))
    )
    assert orchestrator.start(FixtureVcs().metadata.url, run_id="infra").status == "completed"
    output = step_output(events, "infra", VERIFICATION_STEP_NAME)
    assert output["status"] == "infrastructure_error"
    assert output["failure_code"] == "executor_raised_RuntimeError"
    assert set(output["check_statuses"].values()) == {"infrastructure_error"}
    assert set(output["claim_assessments"].values()) == {"inconclusive"}
    assert set(output["gate_decisions"].values()) == {"inconclusive"}
    # An infrastructure-error attempt cannot select a gate decision.
    assert set(output["gate_selection"].values()) == {"not_selectable"}
    assert output["selected_gate_decisions"] == {}
    attempt = store.list_attempts(output["request_id"])[0]
    assert attempt.status == "infrastructure_error"
    assert "exploded" not in json.dumps([e.payload for e in events.read("infra")])


def test_retry_after_infrastructure_error_creates_fresh_attempt_and_single_selection(
    tmp_path: Path,
) -> None:
    executor = ScriptedExecutor(raise_error=RuntimeError("first attempt fails"))
    orchestrator, store, events, executor, *_ = build(tmp_path, executor=executor)
    run_id = "retry"
    assert orchestrator.start(FixtureVcs().metadata.url, run_id=run_id).status == "completed"
    first = step_output(events, run_id, VERIFICATION_STEP_NAME)
    assert first["attempt_number"] == 1 and first["selected_gate_decisions"] == {}

    executor.raise_error = None
    selected = orchestrator.begin_step_rerun(run_id, steps=(VERIFICATION_STEP_NAME,))
    assert orchestrator.continue_run(run_id, rerun_steps=selected).status == "completed"
    second = step_output(events, run_id, VERIFICATION_STEP_NAME)
    assert second["request_id"] == first["request_id"]
    assert second["attempt_number"] == 2 and second["attempt_id"] != first["attempt_id"]
    assert [a.attempt_id for a in executor.attempts] == [first["attempt_id"], second["attempt_id"]]
    assert second["status"] == "completed"
    assert set(second["gate_selection"].values()) == {"selected"}
    selections = store.list_gate_selections(first["request_id"])
    assert len(selections) == 2
    assert {s.scope_key for s in selections} == {
        "protected_requirement:req.python-suite",
        "publication",
    }

    # A third run of the same request records new decisions but retains the active ones.
    selected = orchestrator.begin_step_rerun(run_id, steps=(VERIFICATION_STEP_NAME,))
    assert orchestrator.continue_run(run_id, rerun_steps=selected).status == "completed"
    third = step_output(events, run_id, VERIFICATION_STEP_NAME)
    assert third["attempt_number"] == 3
    assert set(third["gate_selection"].values()) <= {"already_selected", "retained_existing"}
    assert len(store.list_gate_selections(first["request_id"])) == 2
    assert len(store.list_attempts(first["request_id"])) == 3

    # An explicit re-run generation is a new immutable request with its own selection.
    selected = orchestrator.begin_step_rerun(
        run_id, steps=(VERIFICATION_STEP_NAME,), adjustments={VERIFICATION_RERUN_KEY: 1}
    )
    assert orchestrator.continue_run(run_id, rerun_steps=selected).status == "completed"
    fourth = step_output(events, run_id, VERIFICATION_STEP_NAME)
    assert fourth["request_id"] != first["request_id"]
    assert fourth["attempt_number"] == 1
    assert len(store.list_requests(run_id)) == 2


def test_blocking_mode_blocks_only_allowlisted_repositories_at_complete(tmp_path: Path) -> None:
    rollout = VerificationRollout(mode="blocking", blocking_repositories=(REPOSITORY,))
    orchestrator, store, events, *_ = build(tmp_path, rollout=rollout)
    result = orchestrator.start(FixtureVcs().metadata.url, run_id="blocked")
    assert result.status == "failed" and result.failed_step == 9
    output = step_output(events, "blocked", VERIFICATION_STEP_NAME)
    assert output["gate_effect"] == "blocking"
    assert sorted(output["blocked_scopes"]) == [
        "protected_requirement:req.python-suite",
        "publication",
    ]
    failed = next(
        event for event in events.read("blocked") if str(event.type) == EventType.STEP_FAILED
    )
    assert failed.payload == {
        "step": 9,
        "name": COMPLETE_STEP_NAME,
        "error_type": "ProtectedRequirementsNotSatisfied",
    }
    # Retrying re-executes only Complete, which reads the same selected decisions.
    assert orchestrator.retry("blocked").status == "failed"
    assert len(store.list_attempts(output["request_id"])) == 1

    other = VerificationRollout(mode="blocking", blocking_repositories=("other/repo",))
    orchestrator, _, events, *_ = build(tmp_path / "other", rollout=other)
    assert orchestrator.start(FixtureVcs().metadata.url, run_id="shadowed").status == "completed"
    assert step_output(events, "shadowed", VERIFICATION_STEP_NAME)["gate_effect"] == "shadow"

    with pytest.raises(ValueError, match="allowlist"):
        VerificationRollout(mode="blocking")


def test_disabled_mode_never_invokes_the_executor(tmp_path: Path) -> None:
    orchestrator, store, events, executor, provider, _ = build(
        tmp_path, rollout=VerificationRollout(mode="disabled")
    )
    assert orchestrator.start(FixtureVcs().metadata.url, run_id="off").status == "completed"
    output = step_output(events, "off", VERIFICATION_STEP_NAME)
    assert output["status"] == "disabled" and output["gate_effect"] == "none"
    assert executor.attempts == [] and provider.calls == []
    assert store.list_requests("off") == ()


def test_failed_comparison_does_not_fabricate_targets_or_coverage(tmp_path: Path) -> None:
    orchestrator, store, events, *_ = build(tmp_path, analyzer=FailingFixtureBehaviorAnalyzer())
    assert orchestrator.start(FixtureVcs().metadata.url, run_id="partial").status == "completed"
    output = step_output(events, "partial", VERIFICATION_STEP_NAME)
    assert output["status"] == "completed"
    for assessment in store.list_assessments(output["request_id"]):
        assert assessment.target is None
    for evidence in store.list_evidence(output["request_id"]):
        assert evidence.target is None


def test_unknown_or_hostile_proposals_are_denied_not_executed(tmp_path: Path) -> None:
    hostile = {
        **finding(TRUE_TARGET),
        "proposed_checks": [
            {"template_id": "repo.make", "parameters": {}},
            {"template_id": "python.pytest.reproduce", "parameters": {"test_target": "-k evil"}},
            {"template_id": "python.pytest.reproduce", "parameters": {"test_target": TRUE_TARGET}},
        ],
    }
    orchestrator, store, events, executor, *_ = build(tmp_path, turns=review_turns(hostile))
    assert orchestrator.start(FixtureVcs().metadata.url, run_id="hostile").status == "completed"
    output = step_output(events, "hostile", VERIFICATION_STEP_NAME)
    assert output["check_status_counts"] == {"failed": 1, "passed": 2, "policy_denied": 2}
    executed = {c.template_id for spec in executor.specs for c in spec.commands}
    assert executed == {"python.compileall", "python.pytest", "python.pytest.reproduce"}
    assert all("-k evil" not in c.argv for spec in executor.specs for c in spec.commands)
    assert list(output["claim_assessments"].values()) == ["supported"]


def test_unapproved_repository_is_policy_denied_end_to_end(tmp_path: Path) -> None:
    orchestrator, store, events, executor, *_ = build(tmp_path, registry=registry_for("else/where"))
    assert orchestrator.start(FixtureVcs().metadata.url, run_id="denied").status == "completed"
    output = step_output(events, "denied", VERIFICATION_STEP_NAME)
    assert set(output["check_statuses"].values()) == {"policy_denied"}
    assert output["run_spec_digest"] is None and executor.attempts == []
    assert output["selected_gate_decisions"] == {
        "protected_requirement:req.python-suite": "policy_denied",
        "publication": "policy_denied",
    }


def test_legacy_manifest_runs_are_refused_for_retry_rerun_and_recovery(tmp_path: Path) -> None:
    orchestrator, _, events, *_ = build(tmp_path)
    recorder = Recorder(events, "legacy", "flow")
    recorder.record(
        EventType.RUN_STARTED,
        {
            "flow_name": "pr-review-speccircuit-v2",
            "inputs": {"pr_url": FixtureVcs().metadata.url},
            "step_names": ["Collect PR Metadata"],
        },
    )
    recorder.record(EventType.RUN_FAILED, {"error": "step_failed", "failed_step": 1})
    with pytest.raises(LegacyManifestError, match="retired manifest pr-review-speccircuit-v2"):
        orchestrator.begin_retry("legacy")
    with pytest.raises(LegacyManifestError):
        orchestrator.begin_step_rerun("legacy", steps=(COMPLETE_STEP_NAME,))
    with pytest.raises(LegacyManifestError):
        orchestrator.retry("legacy")
    with pytest.raises(LegacyManifestError):
        orchestrator.begin_recovery("legacy")
    # The legacy run stays readable.
    assert [str(e.type) for e in events.read("legacy")] == ["run_started", "run_failed"]


class FakeLocalRepository:
    """Minimal ``RepositoryComparison`` over the PR fixture's file maps."""

    def __init__(self) -> None:
        self._vcs = FixtureVcs()

    def resolve_ref(self, ref: str) -> str:
        return {"main": "b" * 40, "feature": "a" * 40}[ref]

    def merge_base(self, base_sha: str, head_sha: str) -> str:
        return base_sha

    def diff(self, base_sha: str, head_sha: str):
        from speccircuit_core.models import RevisionDiff

        return RevisionDiff(base_revision=base_sha, head_revision=head_sha, diff=self._vcs.diff)

    def list_files(self, revision: str) -> tuple[str, ...]:
        return tuple(self._vcs.files)

    def read_file(self, revision: str, path: str):
        from speccircuit_core.models import OperationContext

        return self._vcs.get_file(
            self._vcs.metadata,
            path,
            OperationContext(run_id="local", actor="test", step=2),
            revision=revision,
        )


def test_local_flow_runs_the_same_verification_stage_before_complete(tmp_path: Path) -> None:
    database = tmp_path / "local.sqlite"
    events = SQLiteEventStore(migrated_url(database))
    store = SQLiteVerificationStore(migrated_path(database))
    executor = ScriptedExecutor()
    verification = VerificationDependencies(
        registry=registry_for("local/widget"),
        rollout=VerificationRollout(mode="shadow"),
        store=store,
        artifacts_for_run=lambda run_id: LocalArtifactRoot(tmp_path / "art", run_id=run_id),
        revision_provider=ScriptedRevisionProvider(),
        report_normalizer=lambda check, command, artifacts: normalize_command_reports(
            check, command, artifacts
        ),
        executor=executor,
        clock=lambda: NOW,
    )
    orchestrator = LocalReviewOrchestrator(
        LocalReviewDependencies(
            repository=FakeLocalRepository(),
            repository_label="local/widget",
            event_store=events,
            artifacts=PrReviewArtifactStore(migrated_path(database)),
            behavior_analyzer=FixtureBehaviorAnalyzer(),
            verification=verification,
        ),
        PrReviewConfig(max_source_files=4),
    )
    assert orchestrator.definition.name == LOCAL_FLOW_NAME
    assert [step.name for step in orchestrator.definition.steps] == [
        "Resolve immutable revisions",
        "Capture changed scope",
        "Behavior comparison",
        VERIFICATION_STEP_NAME,
        "Reconciliation",
        "Publication",
        COMPLETE_STEP_NAME,
    ]
    result = orchestrator.start(str(tmp_path), "main", "feature", run_id="local-run")
    assert result.status == "completed"
    output = step_output(events, "local-run", VERIFICATION_STEP_NAME)
    assert output["status"] == "completed" and output["claim_count"] == 0
    assert output["selected_gate_decisions"] == {
        "protected_requirement:req.python-suite": "requirements_satisfied",
        "publication": "requirements_satisfied",
    }
    assert executor.attempts[0].request_id == output["request_id"]
    complete = step_output(events, "local-run", COMPLETE_STEP_NAME)
    assert complete["verification"]["status"] == "completed"
    # The local flow reviews JS/TS only; this fixture's Python change yields no behavior
    # items, so there is nothing to ground and no provenance to fabricate.
    assert complete["comparison_item_count"] == 0
    assert store.list_change_provenance("local-run") == ()


# ------------------------------------------------- TypeScript/JavaScript pilot profile

TS_PROFILE_ID = "pilot.typescript"
TS_IMAGE_DIGEST = "sha256:" + "c" * 64
NODE_TARGET = "test/refund.test.mjs"
VITEST_TARGET = "src/cart.test.ts"
RSTEST_TARGET = "src/useTask.test.tsx"


def typescript_registry(
    repository: str = REPOSITORY, *, image_digest: str | None = None
) -> ProtectedRegistry:
    """The installed TypeScript profile as an operator copy approving ``repository``."""

    installed = ProtectedRegistry.installed()
    document = installed.profile(TS_PROFILE_ID, 1).model_dump(by_alias=True)
    document["approvedRepositories"] = [repository]
    if image_digest is not None:
        document["environment"] = {**document["environment"], "imageDigest": image_digest}
    return ProtectedRegistry(
        profiles=(VerificationProfile.model_validate(document),), policies=installed.policies
    )


def typescript_rollout(**overrides) -> VerificationRollout:
    values = {"mode": "shadow", "profile_id": TS_PROFILE_ID, "policy_id": TS_PROFILE_ID}
    values.update(overrides)
    return VerificationRollout(**values)


def ts_finding(template_id: str, target: str, *, directory: str | None = None) -> dict:
    parameters = {"test_target": target}
    if directory is not None:
        parameters["directory"] = directory
    return {
        **finding(target),
        "proposed_checks": [{"template_id": template_id, "parameters": parameters}],
    }


def linked_records(store, request_id: str) -> dict[str, tuple]:
    """``finding-N`` -> (its claim-support assessment, the evidence proposed by it)."""

    evidence = store.list_evidence(request_id)
    linked = {}
    for assessment in store.list_assessments(request_id):
        (own,) = [item for item in evidence if assessment.claim_id in item.claim_ids]
        # The link runs both ways: evidence names the claim, the assessment names the evidence.
        assert own.claim_ids == (assessment.claim_id,)
        assert [c.evidence_id for c in assessment.evidence] == [own.evidence_id]
        assert assessment.citation.origin == "review_finding"
        linked[assessment.citation.origin_id] = (assessment, own)
    assert len(linked) == len(evidence)
    return linked


def test_step_6_runs_reviewer_proposed_typescript_reproductions_in_shadow(
    tmp_path: Path,
) -> None:
    executor = ScriptedExecutor(failing_targets=frozenset({NODE_TARGET}))
    orchestrator, store, events, _, provider, llm = build(
        tmp_path,
        turns=review_turns(
            ts_finding("node.test.reproduce", NODE_TARGET),
            ts_finding("js.vitest.reproduce", VITEST_TARGET),
            ts_finding("js.rstest.reproduce", RSTEST_TARGET, directory="web"),
        ),
        executor=executor,
        registry=typescript_registry(),
        rollout=typescript_rollout(),
    )

    result = orchestrator.start(FixtureVcs().metadata.url, run_id="ts")

    assert result.status == "completed"
    assert llm.turns == []  # no LLM call at assessment or gate time
    output = step_output(events, "ts", VERIFICATION_STEP_NAME)
    assert output["status"] == "completed"
    assert output["mode"] == "shadow" and output["gate_effect"] == "shadow"
    assert output["authority"] == "evidence_only"
    assert output["blocked_scopes"] == []

    # Only what the reviewer proposed ran: the profile has no default checks, and every
    # command is the protected template's own vector with the typed target substituted.
    (spec,) = executor.specs
    assert (spec.profile_id, spec.profile_version) == (TS_PROFILE_ID, 1)
    assert spec.environment.network_mode == "none"
    assert provider.calls[0].head_sha == "a" * 40
    profile = typescript_registry().profile(TS_PROFILE_ID, 1)
    templates = {template.template_id: template for template in profile.templates}
    targets = {
        "node.test.reproduce": (NODE_TARGET, None),
        "js.vitest.reproduce": (VITEST_TARGET, None),
        "js.rstest.reproduce": (RSTEST_TARGET, "web"),
    }
    assert {command.template_id for command in spec.commands} == set(targets)
    for command in spec.commands:
        target, directory = targets[command.template_id]
        template = templates[command.template_id]
        assert command.argv == tuple(a.replace("{test_target}", target) for a in template.argv)
        assert command.argv[0] == "node" and command.working_directory == directory
        assert [r.path for r in command.expected_reports] == [
            r.path for r in template.expected_reports
        ]

    # Each piece of evidence is linked to the finding that proposed its check.
    linked = linked_records(store, output["request_id"])
    assert {key: (a.status, e.template_id, e.status) for key, (a, e) in linked.items()} == {
        "finding-0": ("supported", "node.test.reproduce", "failed"),
        "finding-1": ("contradicted", "js.vitest.reproduce", "passed"),
        "finding-2": ("contradicted", "js.rstest.reproduce", "passed"),
    }
    for assessment, evidence in linked.values():
        assert assessment.authority == "evidence_only"
        assert evidence.check_kind == "reproduction"
        assert evidence.source.revision_artifact is not None

    # The policy names no protected requirement, so the only gate is the publication
    # scope. A supported high-severity defect blocks it; in shadow that has no effect.
    assert output["gate_decisions"] == {"publication": "blocked"}
    assert output["selected_gate_decisions"] == {"publication": "blocked"}
    complete = step_output(events, "ts", COMPLETE_STEP_NAME)
    assert complete["verification"]["gate_effect"] == "shadow"


def test_typescript_reproduction_whose_runner_cannot_start_is_incomplete_not_a_verdict(
    tmp_path: Path,
) -> None:
    # Without the operator's dependency archive Vitest cannot start and writes no report.
    executor = ScriptedExecutor(unstartable_targets=frozenset({VITEST_TARGET}))
    orchestrator, store, events, *_ = build(
        tmp_path,
        turns=review_turns(ts_finding("js.vitest.reproduce", VITEST_TARGET)),
        executor=executor,
        registry=typescript_registry(),
        rollout=typescript_rollout(),
    )

    assert orchestrator.start(FixtureVcs().metadata.url, run_id="nodeps").status == "completed"

    output = step_output(events, "nodeps", VERIFICATION_STEP_NAME)
    assessment, evidence = linked_records(store, output["request_id"])["finding-0"]
    assert evidence.status == "incomplete"
    assert "report_missing" in evidence.rationale_codes
    assert assessment.status == "inconclusive"
    assert output["gate_decisions"] == {"publication": "inconclusive"}
    (decision,) = store.list_gate_decisions(output["request_id"])
    assert decision.rationale_codes == ("gate_no_requirements_in_scope",)


def test_typescript_repository_is_approved_only_by_the_protected_profile(
    tmp_path: Path,
) -> None:
    installed = ProtectedRegistry.installed()
    assert REPOSITORY not in installed.profile(TS_PROFILE_ID, 1).approved_repositories
    turns = review_turns(ts_finding("node.test.reproduce", NODE_TARGET))
    # The blocking allowlist is the only repository list among the settings. Naming the
    # repository there does not approve it: approval is the protected profile's alone.
    for name, rollout in (
        ("shadow", typescript_rollout()),
        ("allowlisted", typescript_rollout(mode="blocking", blocking_repositories=(REPOSITORY,))),
    ):
        executor = ScriptedExecutor()
        orchestrator, store, events, *_ = build(
            tmp_path / name, turns=turns, executor=executor, registry=installed, rollout=rollout
        )
        orchestrator.start(FixtureVcs().metadata.url, run_id=name)
        output = step_output(events, name, VERIFICATION_STEP_NAME)
        assert output["check_status_counts"] == {"policy_denied": 1}
        assert executor.specs == []
        (evidence,) = store.list_evidence(output["request_id"])
        assert evidence.process is None
        assert list(output["claim_assessments"].values()) == ["inconclusive"]

    # The same request under an operator copy of the profile that names the repository runs.
    executor = ScriptedExecutor()
    orchestrator, _, events, *_ = build(
        tmp_path / "approved",
        turns=turns,
        executor=executor,
        registry=typescript_registry(),
        rollout=typescript_rollout(),
    )
    orchestrator.start(FixtureVcs().metadata.url, run_id="approved")
    output = step_output(events, "approved", VERIFICATION_STEP_NAME)
    assert output["check_status_counts"] == {"passed": 1}
    assert len(executor.specs) == 1


# The cases below run the approved vectors for real, as host processes, through the Podman
# adapter's own materialize/prepare/read steps (see ``support.host_sandbox``). They prove
# the templates and the adapter agree with a real Node.js; the container itself is
# covered by the podman-marked suites.

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

_LOCKFILE = b'{"lockfileVersion": 3}\n'
_NODE_TEST_HEADER = (
    "import test from 'node:test';\n"
    "import assert from 'node:assert';\n"
    "import { cents } from 'tiny-money';\n"
)
_TINY_MONEY = {
    "node_modules/tiny-money/package.json": (
        b'{"name": "tiny-money", "version": "1.0.0", "type": "module", "exports": "./index.js"}'
    ),
    "node_modules/tiny-money/index.js": (
        b"export const cents = (value) => Math.round(value * 100);\n"
    ),
}
# Stand-ins for the two runners that need a registry to install. Each checks that it was
# started the way the protected template starts the real runner, then reports one test.
_VITEST_STAND_IN = b"""
import { writeFileSync } from 'node:fs';
const [command, reporter, output, target] = process.argv.slice(2);
if (command !== 'run' || reporter !== '--reporter=junit' || !target) process.exit(2);
if (!output || !output.startsWith('--outputFile=')) process.exit(2);
writeFileSync(
  output.slice('--outputFile='.length),
  `<?xml version="1.0"?><testsuites><testsuite name="vitest">` +
    `<testcase classname="${target}" name="keeps the total"/></testsuite></testsuites>`,
);
"""
_RSTEST_STAND_IN = b"""
const [command, reporter, target] = process.argv.slice(2);
if (command !== 'run' || reporter !== '--reporter=junit' || !target) process.exit(2);
process.stdout.write(
  'Rstest stand-in\\n<?xml version="1.0"?><testsuites><testsuite name="rstest">' +
    '<testcase classname="' + target + '" name="report loads after success">' +
    '<failure message="expected 1 to be 2"/></testcase></testsuite></testsuites>\\ndone\\n',
);
process.exit(1);
"""


def _tar(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as bundle:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            bundle.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class TarRevisionProvider:
    """Materializes one fixed revision archive, as a provider tarball would be."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.payload = _tar(files)

    def materialize_revision(self, source: SourceRevision, artifacts) -> SourceRevision:
        ref = artifacts.store(
            self.payload, media_type="application/x-tar", classification="revision_archive"
        )
        return SourceRevision(**{**source.model_dump(), "revision_artifact": ref})


def host_executor(tmp_path: Path, dependencies: dict[str, bytes]) -> EnvironmentRunExecutor:
    """The real executor and Podman adapter over host processes, with offline dependencies."""

    dependency_root = tmp_path / "dependencies"
    dependency_root.mkdir()
    archive = dependency_root / f"{hashlib.sha256(_LOCKFILE).hexdigest()}.tar"
    archive.write_bytes(_tar(dependencies))
    environment = PodmanExecutionEnvironment(
        podman_executable="/usr/bin/podman",
        image_digest=TS_IMAGE_DIGEST,
        workspace_root=tmp_path / "markers",
        runner=HostProcessPodman(tmp_path / "workspace"),
        dependency_root=dependency_root,
    )
    return EnvironmentRunExecutor(environment)


def run_on_host(tmp_path: Path, revision: dict[str, bytes], dependencies, *findings: dict):
    orchestrator, store, events, *_ = build(
        tmp_path,
        turns=review_turns(*findings),
        executor=host_executor(tmp_path, dependencies),
        provider=TarRevisionProvider({"package-lock.json": _LOCKFILE, **revision}),
        registry=typescript_registry(image_digest=TS_IMAGE_DIGEST),
        rollout=typescript_rollout(),
        clock=lambda: datetime.now(UTC),  # the executor enforces a real deadline
    )
    assert orchestrator.start(FixtureVcs().metadata.url, run_id="host").status == "completed"
    output = step_output(events, "host", VERIFICATION_STEP_NAME)
    assert output["gate_effect"] == "shadow" and output["blocked_scopes"] == []
    return output, linked_records(store, output["request_id"])


@needs_node
def test_typescript_reproductions_execute_through_the_adapter_with_offline_dependencies(
    tmp_path: Path,
) -> None:
    revision = {
        # Both node:test files import a package that exists only in the dependency archive.
        NODE_TARGET: (
            _NODE_TEST_HEADER
            + "test('refund keeps the audit record', () => assert.equal(cents(1.1), 111));\n"
        ).encode(),
        "test/sum.test.mjs": (
            _NODE_TEST_HEADER + "test('adds', () => assert.equal(cents(1), 100));\n"
        ).encode(),
        VITEST_TARGET: b"// run by the Vitest stand-in\n",
        f"web/{RSTEST_TARGET}": b"// run by the Rstest stand-in\n",
    }
    dependencies = {
        **_TINY_MONEY,
        "node_modules/vitest/vitest.mjs": _VITEST_STAND_IN,
        # A workspace package: the check runs in web/, so its runner is installed there.
        "web/node_modules/@rstest/core/bin/rstest.js": _RSTEST_STAND_IN,
    }

    output, linked = run_on_host(
        tmp_path,
        revision,
        dependencies,
        ts_finding("node.test.reproduce", NODE_TARGET),
        ts_finding("node.test.reproduce", "test/sum.test.mjs"),
        ts_finding("js.vitest.reproduce", VITEST_TARGET),
        ts_finding("js.rstest.reproduce", RSTEST_TARGET, directory="web"),
    )

    assert {key: (a.status, e.template_id, e.status) for key, (a, e) in linked.items()} == {
        "finding-0": ("supported", "node.test.reproduce", "failed"),
        "finding-1": ("contradicted", "node.test.reproduce", "passed"),
        "finding-2": ("contradicted", "js.vitest.reproduce", "passed"),
        "finding-3": ("supported", "js.rstest.reproduce", "failed"),
    }
    reports = {key: evidence.reports[0] for key, (_, evidence) in linked.items()}
    assert all(report.parse_status == "parsed" and report.tests == 1 for report in reports.values())
    # Node's own JUnit output names the failing test; nothing else in the run failed.
    assert reports["finding-0"].failure_names == ("test::refund keeps the audit record",)
    assert reports["finding-1"].failures == 0
    assert reports["finding-3"].failure_names == (f"{RSTEST_TARGET}::report loads after success",)
    assert output["check_status_counts"] == {"failed": 2, "passed": 2}
    # Every report was written into a directory the revision does not contain.
    workspace = tmp_path / "workspace"
    assert (workspace / ".speccircuit-verification" / "junit-vitest.xml").is_file()
    assert (workspace / "web" / ".speccircuit-verification" / "junit-rstest.xml").is_file()


@needs_node
def test_a_report_the_check_did_not_write_is_never_its_evidence(tmp_path: Path) -> None:
    planted = (
        b'<?xml version="1.0"?><testsuites><testsuite name="vitest">'
        b'<testcase classname="planted" name="always passes"/></testsuite></testsuites>'
    )
    revision = {
        NODE_TARGET: (
            _NODE_TEST_HEADER
            + "test('refund keeps the audit record', () => assert.equal(cents(1.1), 111));\n"
        ).encode(),
        VITEST_TARGET: b"// Vitest is not installed for this revision\n",
        # The reviewed revision ships a passing report at the path Vitest would write.
        ".speccircuit-verification/junit-vitest.xml": planted,
    }

    output, linked = run_on_host(
        tmp_path,
        revision,
        _TINY_MONEY,
        ts_finding("node.test.reproduce", NODE_TARGET),
        # Same template and report path as the check before it, but no such test file:
        # Node exits without a report, and the failed report above must not be reused.
        ts_finding("node.test.reproduce", "test/absent.test.mjs"),
        ts_finding("js.vitest.reproduce", VITEST_TARGET),
    )

    assert {key: (a.status, e.status) for key, (a, e) in linked.items()} == {
        "finding-0": ("supported", "failed"),
        "finding-1": ("inconclusive", "incomplete"),
        "finding-2": ("inconclusive", "incomplete"),
    }
    for key in ("finding-1", "finding-2"):
        _, evidence = linked[key]
        assert "report_missing" in evidence.rationale_codes
        assert evidence.reports[0].state == "missing" and evidence.reports[0].tests == 0
    assert output["check_status_counts"] == {"failed": 1, "incomplete": 2}
