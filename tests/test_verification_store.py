"""Verification persistence, gate selection, artifact root, and safe events (VK4)."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from speccircuit_adapters.verification import (
    ALL_TABLES,
    SAFE_PAYLOAD_KEYS,
    ArtifactBoundError,
    ArtifactRootError,
    LocalArtifactRoot,
    SQLiteVerificationStore,
    attempt_started_payload,
    cancellation_completed_payload,
    cancellation_requested_payload,
    claim_assessed_payload,
    evidence_recorded_payload,
    gate_decided_payload,
    gate_selected_payload,
    policy_activated_payload,
    verification_requested_payload,
    workspace_destroyed_payload,
)
from speccircuit_core.events import EventType, NewEvent
from speccircuit_core.execution import (
    ArtifactIntegrityError,
    ArtifactRef,
    ArtifactStore,
    CommandResult,
    ExecutionAttempt,
    ExecutionResult,
    SourceRevision,
    compute_digest,
)
from speccircuit_core.sqlite import SchemaNotInitializedError
from speccircuit_verification import (
    CheckProposal,
    ClaimCitation,
    ProtectedRegistry,
    ReportSummary,
    VerificationClaim,
    VerificationOutcome,
    VerificationRequest,
    build_run_spec,
    evaluate_attempt,
    plan_checks,
)
from speccircuit_verification.ports import (
    ChangeProvenanceRecord,
    GateSelectionConflict,
    GateSelectionRejected,
    PolicyActivationRecord,
    VerificationArtifactRoot,
    VerificationStore,
)
from support.db import migrated_path
from support.execution_fakes import InMemoryArtifactStore

BASE = "a" * 40
HEAD = "b" * 40
NOW = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)
REGISTRY = ProtectedRegistry.installed()
PROFILE = REGISTRY.profile("pilot.python", 1)
POLICY = REGISTRY.policy("pilot.python", 1)
MEMORY = InMemoryArtifactStore()
ARCHIVE = MEMORY.store(
    b"archive bytes", media_type="application/x-tar", classification="revision_archive"
)
SUITE = ".speccircuit-verification/junit-pytest.xml"


def claim() -> VerificationClaim:
    return VerificationClaim(
        claim_id="claim-suite",
        kind="conformance",
        statement="the suite passes",
        citation=ClaimCitation(origin="review_finding", origin_id="finding-1"),
        proposed_checks=(CheckProposal(template_id="python.pytest"),),
    )


def request(run_id: str = "run-1", request_id: str = "req-1") -> VerificationRequest:
    return VerificationRequest(
        request_id=request_id,
        run_id=run_id,
        source=SourceRevision(
            repository="speccircuit/fixtures",
            base_sha=BASE,
            head_sha=HEAD,
            revision_artifact=ARCHIVE,
        ),
        claims=(claim(),),
        profile_id=PROFILE.profile_id,
        profile_version=PROFILE.version,
        profile_digest=PROFILE.digest(),
        policy_id=POLICY.policy_id,
        policy_version=POLICY.version,
        policy_digest=POLICY.digest(),
        environment=PROFILE.environment,
        limits=PROFILE.limits,
        deadline=NOW + timedelta(minutes=30),
    )


def attempt(req: VerificationRequest, number: int) -> ExecutionAttempt:
    plan = plan_checks(req, PROFILE, POLICY)
    return ExecutionAttempt(
        attempt_id=f"{req.request_id}-att-{number}",
        request_id=req.request_id,
        run_spec_digest=build_run_spec(req, plan).digest(),
        attempt_number=number,
        environment=req.environment.identity(),
        created_at=NOW,
    )


def outcome(
    req: VerificationRequest, current: ExecutionAttempt, *, suite_passes: bool
) -> VerificationOutcome:
    plan = plan_checks(req, PROFILE, POLICY)
    commands: list[CommandResult] = []
    reports: dict[str, tuple[ReportSummary, ...]] = {}
    for index, check in enumerate(plan.executable_checks):
        exit_code = 0
        if check.template_id == "python.pytest":
            exit_code = 0 if suite_passes else 1
            reports[check.check_id] = (
                ReportSummary(
                    kind="junit_xml",
                    path=SUITE,
                    state="present",
                    parse_status="parsed",
                    tests=3,
                    failures=0 if suite_passes else 1,
                    artifact=MEMORY.store(
                        b"<testsuite/>", media_type="application/xml", classification="report"
                    ),
                ),
            )
        commands.append(
            CommandResult(
                command_index=index,
                template_id=check.template_id,
                template_version=check.template_version,
                status="exited",
                exit_code=exit_code,
                duration_ms=5,
            )
        )
    execution = ExecutionResult(
        attempt_id=current.attempt_id,
        run_spec_digest=current.run_spec_digest,
        status="completed",
        commands=tuple(commands),
        started_at=NOW,
        finished_at=NOW + timedelta(seconds=1),
        workspace_destroyed=True,
    )
    return evaluate_attempt(
        req, PROFILE, POLICY, current, execution, reports, recorded_at=NOW, plan=plan
    )


def persist(
    store: SQLiteVerificationStore,
    req: VerificationRequest,
    number: int,
    *,
    suite_passes: bool,
    terminal: str = "completed",
) -> tuple[ExecutionAttempt, VerificationOutcome]:
    current = attempt(req, number)
    result = outcome(req, current, suite_passes=suite_passes)
    store.create_attempt(req.run_id, current, plan_digest=result.plan.digest())
    store.mark_attempt_running(current.attempt_id)
    for evidence in result.evidence:
        store.save_evidence(req.run_id, evidence)
    for assessment in result.assessments:
        store.save_assessment(req.run_id, assessment, attempt_id=current.attempt_id)
    for decision in result.decisions:
        store.save_gate_decision(req.run_id, decision, attempt_id=current.attempt_id)
    if terminal == "completed":
        store.mark_attempt_terminal(current.attempt_id, "completed")
    elif terminal == "cancelled":
        store.request_attempt_cancellation(current.attempt_id)
        store.mark_attempt_terminal(current.attempt_id, "cancelled")
    elif terminal == "infrastructure_error":
        store.mark_attempt_terminal(
            current.attempt_id, "infrastructure_error", failure_code="podman_create_failed"
        )
    return current, result


def tables(path: Path) -> set[str]:
    connection = sqlite3.connect(path)
    names = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    connection.close()
    return names


# --- store ---------------------------------------------------------------------------


def test_store_requires_migrated_tables_and_satisfies_the_port(tmp_path: Path) -> None:
    with pytest.raises(SchemaNotInitializedError, match="speccircuit-db upgrade"):
        SQLiteVerificationStore(tmp_path / "unmigrated.db")
    assert tables(tmp_path / "unmigrated.db") == set()

    path = tmp_path / "verification.db"
    store = SQLiteVerificationStore(migrated_path(path))
    assert isinstance(store, VerificationStore)
    assert {name for name in tables(path) if name.startswith("verification_")} == set(
        ALL_TABLES
    )
    assert set(ALL_TABLES) == {
        "verification_requests",
        "verification_attempts",
        "verification_evidence",
        "verification_claim_assessments",
        "verification_gate_decisions",
        "verification_gate_selection",
        "verification_change_provenance",
        "verification_policy_versions",
    }
    store.close()


def test_request_and_records_are_insert_once_and_hash_verified(tmp_path: Path) -> None:
    store = SQLiteVerificationStore(migrated_path(tmp_path / "v.db"))
    req = request()
    store.save_request(req.run_id, req)
    store.save_request(req.run_id, req)  # idempotent
    assert store.load_request(req.request_id) == req
    assert store.list_requests(req.run_id) == (req,)
    conflicting = VerificationRequest.model_validate(
        {**req.model_dump(by_alias=True), "claims": []}
    )
    with pytest.raises(ValueError, match="different content"):
        store.save_request(req.run_id, conflicting)
    with pytest.raises(ValueError, match="run_id does not match"):
        store.save_request("other-run", req)

    current, result = persist(store, req, 1, suite_passes=True)
    for evidence in result.evidence:
        store.save_evidence(req.run_id, evidence)  # idempotent
    assert store.list_evidence(req.request_id) == tuple(
        sorted(result.evidence, key=lambda e: (e.attempt_id, e.check_id, e.evidence_id))
    )
    assert store.list_assessments(req.request_id, attempt_id=current.attempt_id) == (
        result.assessments
    )
    assert set(store.list_gate_decisions(req.request_id)) == set(result.decisions)

    connection = sqlite3.connect(tmp_path / "v.db")
    connection.execute(
        "UPDATE verification_evidence"
        " SET body_json = replace(body_json, '\"passed\"', '\"failed\"')"
        " WHERE evidence_id = ?",
        (result.evidence[0].evidence_id,),
    )
    connection.execute(
        "UPDATE verification_gate_decisions SET digest = ? WHERE decision_id = ?",
        ("9" * 64, result.decisions[0].decision_id),
    )
    connection.execute(
        "UPDATE verification_requests SET body_json = replace(body_json, 'run-1', 'run-9')"
    )
    connection.commit()
    connection.close()
    with pytest.raises(ValueError, match="tampered"):
        store.list_evidence(req.request_id)
    with pytest.raises(ValueError, match="digest column"):
        store.list_gate_decisions(req.request_id)
    with pytest.raises(ValueError, match="digest column"):
        store.load_request(req.request_id)
    store.close()


def test_records_must_belong_to_a_recorded_attempt_and_request(tmp_path: Path) -> None:
    store = SQLiteVerificationStore(migrated_path(tmp_path / "v.db"))
    req = request()
    current = attempt(req, 1)
    result = outcome(req, current, suite_passes=True)
    with pytest.raises(ValueError, match="recorded request"):
        store.create_attempt(req.run_id, current, plan_digest=result.plan.digest())
    store.save_request(req.run_id, req)
    with pytest.raises(ValueError, match="recorded attempt"):
        store.save_evidence(req.run_id, result.evidence[0])
    store.create_attempt(req.run_id, current, plan_digest=result.plan.digest())
    with pytest.raises(ValueError, match="recorded attempt"):
        store.save_evidence("other-run", result.evidence[0])
    with pytest.raises(ValueError, match="different content"):
        store.create_attempt(req.run_id, current, plan_digest="1" * 64)
    store.close()


def test_attempt_lifecycle_records_cancellation_intent_before_terminal_state(
    tmp_path: Path,
) -> None:
    clock_values = iter(NOW + timedelta(seconds=n) for n in range(100))
    store = SQLiteVerificationStore(
        migrated_path(tmp_path / "v.db"), clock=lambda: next(clock_values)
    )
    req = request()
    store.save_request(req.run_id, req)
    current = attempt(req, 1)
    record = store.create_attempt(req.run_id, current, plan_digest="2" * 64)
    assert record.status == "queued" and not record.cancellation_requested
    running = store.mark_attempt_running(current.attempt_id)
    assert running.status == "running"
    with pytest.raises(ValueError, match="transition not allowed"):
        store.mark_attempt_running(current.attempt_id)
    cancelling = store.request_attempt_cancellation(current.attempt_id)
    assert cancelling.status == "running" and cancelling.cancellation_requested
    assert cancelling.updated_at > running.updated_at
    with pytest.raises(ValueError, match="failure code"):
        store.mark_attempt_terminal(current.attempt_id, "infrastructure_error")
    with pytest.raises(ValueError, match="not a terminal"):
        store.mark_attempt_terminal(current.attempt_id, "running")  # type: ignore[arg-type]
    cancelled = store.mark_attempt_terminal(current.attempt_id, "cancelled")
    assert cancelled.status == "cancelled" and cancelled.is_terminal
    assert store.request_attempt_cancellation(current.attempt_id) == cancelled
    with pytest.raises(ValueError, match="transition not allowed"):
        store.mark_attempt_terminal(current.attempt_id, "completed")
    assert [a.attempt_id for a in store.list_attempts(req.request_id)] == [current.attempt_id]
    assert store.load_attempt("missing") is None
    with pytest.raises(ValueError, match="unknown"):
        store.request_attempt_cancellation("missing")
    store.close()


def test_gate_selection_is_single_active_idempotent_and_fail_closed(tmp_path: Path) -> None:
    store = SQLiteVerificationStore(migrated_path(tmp_path / "v.db"))
    req = request()
    store.save_request(req.run_id, req)
    first, first_outcome = persist(store, req, 1, suite_passes=True)
    second, second_outcome = persist(store, req, 2, suite_passes=False)
    scope = "protected_requirement:req.python-suite"
    first_decision = first_outcome.decision_for(scope)
    second_decision = second_outcome.decision_for(scope)
    assert first_decision is not None and second_decision is not None
    assert first_decision.decision_id != second_decision.decision_id

    assert store.select_gate_decision(req.request_id, scope, first_decision.decision_id) == (
        "selected"
    )
    assert store.select_gate_decision(req.request_id, scope, first_decision.decision_id) == (
        "already_selected"
    )
    with pytest.raises(GateSelectionConflict):
        store.select_gate_decision(req.request_id, scope, second_decision.decision_id)
    assert store.selected_gate_decisions(req.request_id) == (first_decision,)
    selections = store.list_gate_selections(req.request_id)
    assert [(s.scope_key, s.decision_id) for s in selections] == [
        (scope, first_decision.decision_id)
    ]
    with pytest.raises(GateSelectionRejected, match="unknown"):
        store.select_gate_decision(req.request_id, "publication", "gate_missing")
    with pytest.raises(GateSelectionRejected, match="does not belong"):
        store.select_gate_decision(req.request_id, "publication", first_decision.decision_id)
    publication = second_outcome.decision_for("publication")
    assert publication is not None
    assert store.select_gate_decision(req.request_id, "publication", publication.decision_id) == (
        "selected"
    )
    assert len(store.selected_gate_decisions(req.request_id)) == 2
    connection = sqlite3.connect(tmp_path / "v.db")
    assert (
        connection.execute(
            "SELECT COUNT(*) FROM verification_gate_selection"
            " WHERE request_id = ? AND scope_key = ?",
            (req.request_id, scope),
        ).fetchone()[0]
        == 1
    )
    connection.close()
    store.close()


def test_interrupted_cancelled_and_failed_attempts_cannot_select(tmp_path: Path) -> None:
    store = SQLiteVerificationStore(migrated_path(tmp_path / "v.db"))
    req = request()
    store.save_request(req.run_id, req)
    scope = "publication"
    cancelled, cancelled_outcome = persist(store, req, 1, suite_passes=True, terminal="cancelled")
    with pytest.raises(GateSelectionRejected, match="cancelled attempt"):
        store.select_gate_decision(
            req.request_id, scope, cancelled_outcome.decision_for(scope).decision_id
        )
    failed, failed_outcome = persist(
        store, req, 2, suite_passes=True, terminal="infrastructure_error"
    )
    with pytest.raises(GateSelectionRejected, match="infrastructure_error attempt"):
        store.select_gate_decision(
            req.request_id, scope, failed_outcome.decision_for(scope).decision_id
        )
    running, running_outcome = persist(store, req, 3, suite_passes=True, terminal="none")
    with pytest.raises(GateSelectionRejected, match="running attempt"):
        store.select_gate_decision(
            req.request_id, scope, running_outcome.decision_for(scope).decision_id
        )

    # Process restart: queued/running attempts become interrupted and stay unselectable.
    assert store.reconcile_interrupted_attempts() == (running.attempt_id,)
    assert store.reconcile_interrupted_attempts() == ()
    assert store.load_attempt(running.attempt_id).status == "interrupted"
    with pytest.raises(GateSelectionRejected, match="interrupted attempt"):
        store.select_gate_decision(
            req.request_id, scope, running_outcome.decision_for(scope).decision_id
        )
    assert store.selected_gate_decisions(req.request_id) == ()

    completed, completed_outcome = persist(store, req, 4, suite_passes=True)
    assert (
        store.select_gate_decision(
            req.request_id, scope, completed_outcome.decision_for(scope).decision_id
        )
        == "selected"
    )
    store.close()


def test_change_provenance_and_policy_audit(tmp_path: Path) -> None:
    store = SQLiteVerificationStore(migrated_path(tmp_path / "v.db"))
    body = {"comparisonId": "cmp-1", "commandIds": ["cmd-1"], "replacementUsed": True}
    record = ChangeProvenanceRecord(
        provenance_id="prov-1",
        run_id="run-1",
        comparison_id="cmp-1",
        digest=compute_digest(body),
        body_json=json.dumps(body),
    )
    store.save_change_provenance(record)
    store.save_change_provenance(record)
    (loaded,) = store.list_change_provenance("run-1")
    assert json.loads(loaded.body_json) == body and loaded.digest == record.digest
    with pytest.raises(ValueError, match="digest does not match"):
        store.save_change_provenance(record.model_copy(update={"digest": "1" * 64}))
    with pytest.raises(ValueError, match="different content"):
        store.save_change_provenance(
            ChangeProvenanceRecord(
                provenance_id="prov-1",
                run_id="run-1",
                comparison_id="cmp-1",
                digest=compute_digest({"other": 1}),
                body_json='{"other": 1}',
            )
        )

    activation = PolicyActivationRecord(
        kind="policy",
        resource_id=POLICY.policy_id,
        version=POLICY.version,
        digest=POLICY.digest(),
        actor="operator",
        activated_at=NOW,
    )
    store.record_policy_activation(activation)
    store.record_policy_activation(activation.model_copy(update={"kind": "profile"}))
    assert [a.kind for a in store.list_policy_activations()] == ["policy", "profile"]
    with pytest.raises(ValidationError):
        PolicyActivationRecord(**{**activation.model_dump(), "activated_at": datetime(2026, 1, 1)})
    store.close()


# --- artifact root ---------------------------------------------------------------------


def test_artifact_root_is_content_addressed_atomic_and_permission_restricted(
    tmp_path: Path,
) -> None:
    root = tmp_path / "artifacts"
    store = LocalArtifactRoot(root, run_id="run-1")
    assert isinstance(store, ArtifactStore)
    assert isinstance(store, VerificationArtifactRoot)
    ref = store.store(b"stdout bytes", media_type="text/plain", classification="command_stdout")
    assert "/" not in ref.storage_id and "\\" not in ref.storage_id
    assert ref.storage_id == LocalArtifactRoot.storage_id_for("run-1", ref.digest)
    assert store.read(ref) == b"stdout bytes"
    assert store.exists(ref)
    assert (
        store.store(b"stdout bytes", media_type="text/plain", classification="command_stdout")
        == ref
    )
    path = root / "run-1" / ref.digest
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE((root / "run-1").stat().st_mode) == 0o700
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert [p.name for p in (root / "run-1").iterdir()] == [ref.digest]  # no temp residue

    other = LocalArtifactRoot.for_run(root, "run-2")
    with pytest.raises(ArtifactIntegrityError, match="belong"):
        other.read(ref)
    assert not other.exists(ref)
    path.write_bytes(b"stdout bytez")
    with pytest.raises(ArtifactIntegrityError, match="mismatch"):
        store.read(ref)
    path.unlink()
    with pytest.raises(ArtifactIntegrityError, match="missing"):
        store.read(ref)
    with pytest.raises(ArtifactRootError, match="absolute"):
        LocalArtifactRoot("relative/root", run_id="run-1")
    with pytest.raises(ArtifactRootError, match="safe"):
        LocalArtifactRoot(root, run_id="../escape")


def test_artifact_root_refuses_symlinks_and_enforces_bounds(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    outside = tmp_path / "outside"
    outside.write_bytes(b"secret")
    store = LocalArtifactRoot(
        root, run_id="run-1", max_artifact_bytes=16, max_run_artifacts=2, max_run_bytes=24
    )
    ref = store.store(b"0123456789", media_type="text/plain", classification="command_stdout")
    linked = root / "run-1" / ("f" * 64)
    linked.symlink_to(outside)
    fake = ArtifactRef(
        digest="f" * 64,
        size_bytes=6,
        media_type="text/plain",
        classification="command_stdout",
        storage_id=LocalArtifactRoot.storage_id_for("run-1", "f" * 64),
    )
    with pytest.raises(ArtifactRootError, match="symlink"):
        store.read(fake)
    assert not store.exists(fake)
    with pytest.raises(ArtifactRootError, match="symlink"):
        store.delete_run("run-1")
    linked.unlink()

    with pytest.raises(ArtifactBoundError, match="per-artifact"):
        store.store(b"x" * 17, media_type="text/plain", classification="command_stdout")
    store.store(b"0123456789abc", media_type="text/plain", classification="command_stdout")
    with pytest.raises(ArtifactBoundError, match="count"):
        store.store(b"z", media_type="text/plain", classification="command_stdout")
    roomy = LocalArtifactRoot(root, run_id="run-1", max_run_bytes=24)
    with pytest.raises(ArtifactBoundError, match="byte"):
        roomy.store(b"yy", media_type="text/plain", classification="command_stdout")
    assert store.read(ref) == b"0123456789"

    (root / "run-2").symlink_to(outside.parent)
    with pytest.raises(ArtifactRootError, match="symlink"):
        LocalArtifactRoot(root, run_id="run-2").store(
            b"x", media_type="text/plain", classification="command_stdout"
        )
    assert store.delete_run("run-1") == 2
    assert not (root / "run-1").exists()
    assert store.delete_run("run-1") == 0
    assert outside.read_bytes() == b"secret"


# --- events -------------------------------------------------------------------------------


def test_event_types_are_stable_and_payloads_use_only_safe_keys(tmp_path: Path) -> None:
    expected = {
        "VERIFICATION_REQUESTED": "verification_requested",
        "VERIFICATION_ATTEMPT_STARTED": "verification_attempt_started",
        "VERIFICATION_EVIDENCE_RECORDED": "verification_evidence_recorded",
        "VERIFICATION_CLAIM_ASSESSED": "verification_claim_assessed",
        "VERIFICATION_GATE_DECIDED": "verification_gate_decided",
        "VERIFICATION_GATE_SELECTED": "verification_gate_selected",
        "VERIFICATION_CANCELLATION_REQUESTED": "verification_cancellation_requested",
        "VERIFICATION_CANCELLATION_COMPLETED": "verification_cancellation_completed",
        "VERIFICATION_WORKSPACE_DESTROYED": "verification_workspace_destroyed",
        "VERIFICATION_POLICY_ACTIVATED": "verification_policy_activated",
    }
    assert {name: EventType[name].value for name in expected} == expected

    req = request()
    current = attempt(req, 1)
    result = outcome(req, current, suite_passes=False)
    execution = ExecutionResult(
        attempt_id=current.attempt_id,
        run_spec_digest=current.run_spec_digest,
        status="cancelled",
        started_at=NOW,
        finished_at=NOW,
        cancellation_requested=True,
        workspace_destroyed=True,
    )
    payloads = [
        verification_requested_payload(req, result.plan),
        attempt_started_payload(current, plan_digest=result.plan.digest()),
        *(evidence_recorded_payload(e) for e in result.evidence),
        *(claim_assessed_payload(a, attempt_id=current.attempt_id) for a in result.assessments),
        *(gate_decided_payload(d, attempt_id=current.attempt_id) for d in result.decisions),
        gate_selected_payload(result.decisions[0], selection="selected"),
        cancellation_requested_payload(req.request_id, current.attempt_id),
        cancellation_completed_payload(req.request_id, current.attempt_id, status="cancelled"),
        workspace_destroyed_payload(req.request_id, execution),
        policy_activated_payload(
            PolicyActivationRecord(
                kind="profile",
                resource_id=PROFILE.profile_id,
                version=PROFILE.version,
                digest=PROFILE.digest(),
                actor="operator",
                activated_at=NOW,
            )
        ),
    ]
    forbidden_fragments = (
        "stdout for",
        "<testsuite",
        str(tmp_path),
        "/",
        "archive bytes",
        "the suite passes",
        "python3",
    )
    for payload in payloads:
        assert set(payload) <= SAFE_PAYLOAD_KEYS, payload
        serialized = json.dumps(payload, sort_keys=True)
        for fragment in forbidden_fragments:
            assert fragment not in serialized, (fragment, payload)
        NewEvent(
            run_id=req.run_id, type=EventType.VERIFICATION_REQUESTED, actor="t", payload=payload
        )
    requested = payloads[0]
    assert requested["executable_check_count"] == 2 and requested["claim_count"] == 1
    assert requested["revision_artifact_digest"] == ARCHIVE.digest
    assert os.sep not in json.dumps(payloads)
