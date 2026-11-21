"""Verification API, cancellation, rollout configuration, and headless parity (VK9)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from speccircuit_adapters import SQLiteVerificationStore
from speccircuit_api.bootstrap import build_container
from speccircuit_api.config import Settings
from speccircuit_api.demo import DEMO_PR_URL
from speccircuit_api.main import create_app
from speccircuit_api.verification_binding import (
    VerificationStartupError,
    build_verification_binding,
)
from speccircuit_api.verification_view import decision_digest
from speccircuit_core.events import EventType
from speccircuit_core.execution import (
    ApprovedCommand,
    CommandResult,
    ExecutionAttempt,
    ResourceLimits,
    RunSpec,
    WorkspaceHandle,
)
from speccircuit_program.publication_render import NO_REQUIREMENTS_IN_SCOPE, protected_conclusion
from speccircuit_verification import (
    ProtectedRegistry,
    VerificationProfile,
    build_verification_overlay,
    render_verification_text,
)
from support.db import migrated_path, migrated_url
from support.execution_fakes import FakeExecutionEnvironment

NOW = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)
HOSTILE = "<script>alert('x')</script>" + "A" * 5_000


def _settings(tmp_path: Path, **overrides) -> Settings:
    values = {
        "database_url": migrated_url(tmp_path / 'api.sqlite'),
        "knowledge_vault_path": tmp_path / "knowledge",
        "demo_mode": True,
        "allowed_pr_hosts": ("demo.local",),
        "max_blast_radius": 1_000,
        "max_source_files": 10,
        "max_turns": 4,
        "tool_call_budget": 4,
        "verification_artifact_root": tmp_path / "artifacts",
        "verification_workspace_root": tmp_path / "workspaces",
        "verification_evidence_view_max_bytes": 1_024,
    }
    values.update(overrides)
    return Settings(**values)


def _protected_root(tmp_path: Path, repository: str = "DEMO/sample") -> Path:
    """Operator-approved root whose profile approves the demo repository."""

    installed = ProtectedRegistry.installed()
    profile = installed.profile("pilot.python", 1)
    approved = VerificationProfile.model_validate(
        {**profile.model_dump(by_alias=True), "approvedRepositories": [repository]}
    )
    root = tmp_path / "protected"
    root.mkdir(mode=0o700, exist_ok=True)
    (root / "pilot.profile.json").write_text(
        json.dumps(approved.model_dump(mode="json", by_alias=True)), encoding="utf-8"
    )
    (root / "default.policy.json").write_text(
        json.dumps(installed.policy("pilot.python", 1).model_dump(mode="json", by_alias=True)),
        encoding="utf-8",
    )
    return root


class RecordingEnvironment(FakeExecutionEnvironment):
    """Fake sandbox that stores hostile stdout so the stream endpoint has bytes to bound."""

    def run(self, workspace: WorkspaceHandle, command, *, command_index, limits, artifacts):
        stdout = artifacts.store(
            HOSTILE.encode(), media_type="text/plain", classification="command_stdout"
        )
        self.calls.append(("run", f"{workspace.workspace_id}:{command_index}"))
        return CommandResult(
            command_index=command_index,
            template_id=command.template_id,
            template_version=command.template_version,
            status="exited",
            exit_code=0,
            duration_ms=3,
            stdout=stdout,
        )


def _container(tmp_path: Path, *, environment=None, **overrides):
    settings = _settings(tmp_path, **overrides)
    binding = build_verification_binding(
        settings,
        environment_factory=(None if environment is None else (lambda _s, _d: environment)),
    )
    return build_container(settings, verification=binding)


def _submit(client: TestClient) -> str:
    response = client.post("/api/runs", json={"pr_url": DEMO_PR_URL})
    assert response.status_code == 202
    return response.json()["id"]


def test_demo_run_exposes_explicit_non_pass_verification_records(tmp_path: Path) -> None:
    container = _container(tmp_path)
    with TestClient(create_app(container)) as client:
        health = client.get("/api/health").json()["verification"]
        assert health["mode"] == "shadow" and health["sandbox_ready"] is False
        assert health["unavailability_reason"].startswith("Verification sandbox unavailable")
        assert health["profile"]["id"] == "pilot.python" and len(health["profile"]["digest"]) == 64
        assert health["authority"] == "evidence_only"

        run_id = _submit(client)
        assert client.get(f"/api/runs/{run_id}").json()["status"] == "completed"
        view = client.get(f"/api/runs/{run_id}/verification").json()

    assert view["state"] == "available" and view["mode"] == "shadow"
    assert view["gateEffect"] == "shadow" and view["authority"] == "evidence_only"
    assert view["stepStatus"] == "completed"
    assert view["sandboxReady"] is False
    request = view["requests"][0]
    # DEMO/sample is not on any approved profile: every check is visibly policy-denied,
    # no command executed, and the gates are policy_denied rather than pass.
    assert {item["status"] for item in request["evidence"]} == {"policy_denied"}
    assert all(item["process"] is None for item in request["evidence"])
    assert request["selectedDecisions"].keys() == {
        "protected_requirement:req.python-suite",
        "publication",
    }
    assert {d["status"] for d in request["decisions"]} == {"policy_denied"}
    assert request["attempts"][0]["status"] == "completed"
    assert request["source"]["revisionArtifact"]["classification"] == "revision_archive"
    assert request["claims"][0]["citation"]["origin"] == "review_finding"
    assert view["decisionDigest"] and len(view["decisionDigest"]) == 64
    assert view["overlays"][0]["format"] == "verification_overlay_v1"
    assert view["textProjections"][0]["format"] == "drakon_verification_text_v1"
    assert "DRAKON" in view["textProjections"][0]["content"]
    serialized = json.dumps(view)
    assert str(tmp_path) not in serialized
    assert "storageId" not in serialized and "storage_id" not in serialized
    assert "requirements_satisfied" not in {d["status"] for d in request["decisions"]}


def test_injected_sandbox_runs_checks_and_streams_bounded_escaped_evidence(
    tmp_path: Path,
) -> None:
    environment = RecordingEnvironment()
    container = _container(
        tmp_path,
        environment=environment,
        verification_protected_root=_protected_root(tmp_path),
    )
    with TestClient(create_app(container)) as client:
        assert client.get("/api/health").json()["verification"]["sandbox_ready"] is True
        run_id = _submit(client)
        view = client.get(f"/api/runs/{run_id}/verification").json()
        request = view["requests"][0]
        statuses = {item["templateId"]: item["status"] for item in request["evidence"]}
        # compileall is exit-code evidence and passed; pytest needs a JUnit report that the
        # fake never wrote, so it is incomplete, never passed.
        assert statuses["python.compileall"] == "passed"
        assert statuses["python.pytest"] == "incomplete"
        assert request["selectedDecisions"]
        assert {d["status"] for d in request["decisions"]} == {"inconclusive"}
        assert environment.destroyed_workspaces and not environment.live_workspaces

        compileall = next(
            item for item in request["evidence"] if item["templateId"] == "python.compileall"
        )
        stream = client.get(
            f"/api/runs/{run_id}/verification/evidence/{compileall['evidenceId']}/stdout"
        ).json()
        assert stream["state"] == "available" and stream["truncated"] is True
        assert stream["viewBytes"] == 1_024
        assert stream["content"].startswith("<script>")
        assert len(stream["content"]) == 1_024
        assert stream["artifact"]["digest"] == compileall["stdout"]["digest"]
        assert "path" not in stream and str(tmp_path) not in json.dumps(stream)
        missing = client.get(
            f"/api/runs/{run_id}/verification/evidence/{compileall['evidenceId']}/report"
        ).json()
        assert missing["state"] == "missing" and missing["content"] == ""

        assert (
            client.get(
                f"/api/runs/{run_id}/verification/evidence/unknown-evidence/stdout"
            ).status_code
            == 404
        )
        assert (
            client.get(
                f"/api/runs/{run_id}/verification/evidence/{compileall['evidenceId']}/cwd"
            ).status_code
            == 422
        )
        assert client.get(
            f"/api/runs/{run_id}/verification/evidence/..%2F..%2Fetc/stdout"
        ).status_code in {404, 422}
        assert client.get("/api/runs/missing/verification").status_code == 404


def test_cancellation_is_idempotent_and_persists_intent_before_signalling(
    tmp_path: Path,
) -> None:
    environment = RecordingEnvironment()
    container = _container(
        tmp_path,
        environment=environment,
        verification_protected_root=_protected_root(tmp_path),
    )
    with TestClient(create_app(container)) as client:
        run_id = _submit(client)
        completed = client.post(f"/api/runs/{run_id}/verification/cancel")
        assert completed.status_code == 202
        assert completed.json() == {"runId": run_id, "cancelled": [], "already_requested": []}

        # Seed a live attempt as if a second request were mid-flight.
        store = SQLiteVerificationStore(container.database_path)
        request = store.list_requests(run_id)[0]
        spec = RunSpec(
            request_id=request.request_id,
            profile_id=request.profile_id,
            profile_version=request.profile_version,
            policy_digest=request.policy_digest,
            source=request.source,
            environment=request.environment,
            limits=ResourceLimits(**request.limits.model_dump()),
            deadline=request.deadline,
            commands=(
                ApprovedCommand(
                    template_id="python.compileall", template_version=1, argv=("python3",)
                ),
            ),
        )
        attempt = ExecutionAttempt(
            attempt_id="att-live",
            request_id=request.request_id,
            run_spec_digest=spec.digest(),
            attempt_number=9,
            environment=request.environment.identity(),
            created_at=NOW,
        )
        store.create_attempt(run_id, attempt, plan_digest="1" * 64)
        store.mark_attempt_running("att-live")
        store.close()

        first = client.post(f"/api/runs/{run_id}/verification/cancel").json()
        assert first["cancelled"] == ["att-live"] and first["already_requested"] == []
        second = client.post(f"/api/runs/{run_id}/verification/cancel").json()
        assert second["cancelled"] == [] and second["already_requested"] == ["att-live"]
        assert client.post("/api/runs/missing/verification/cancel").status_code == 404

        store = SQLiteVerificationStore(container.database_path)
        record = store.load_attempt("att-live")
        assert record is not None and record.cancellation_requested is True
        store.close()
        types = [str(e.type) for e in container.event_store.read(run_id)]
        assert types.count(EventType.VERIFICATION_CANCELLATION_REQUESTED) == 1
        assert types.count(EventType.VERIFICATION_CANCELLATION_COMPLETED) == 1
        view = client.get(f"/api/runs/{run_id}/verification").json()
        live = next(a for a in view["requests"][0]["attempts"] if a["attemptId"] == "att-live")
        assert live["cancellationRequested"] is True and live["status"] == "running"

    # Restart reconciliation flips the interrupted attempt so it can never select.
    restarted = build_container(_settings(tmp_path), verification=container.verification)
    with TestClient(create_app(restarted)) as client:
        store = SQLiteVerificationStore(migrated_path(restarted.database_path))
        assert store.load_attempt("att-live").status == "interrupted"
        store.close()
        client.get("/api/health")


def test_headless_text_and_digest_do_not_depend_on_graphical_drakon(tmp_path: Path) -> None:
    container = _container(tmp_path, graphical_drakon_enabled=False)
    with TestClient(create_app(container)) as client:
        run_id = _submit(client)
        headless = client.get(f"/api/runs/{run_id}/verification/text").json()
        view = client.get(f"/api/runs/{run_id}/verification").json()
        assert view["graphicalDrakonEnabled"] is False
    assert headless["state"] == "available" and headless["authority"] == "evidence_only"
    assert headless["decisionDigest"] == view["decisionDigest"]

    # The same stored records viewed with graphics enabled produce identical identities.
    graphical = build_container(
        _settings(tmp_path, graphical_drakon_enabled=True), verification=container.verification
    )
    with TestClient(create_app(graphical)) as client:
        again = client.get(f"/api/runs/{run_id}/verification").json()
        assert again["graphicalDrakonEnabled"] is True
    assert again["decisionDigest"] == view["decisionDigest"]
    assert again["textProjections"] == view["textProjections"]

    # And the text is exactly what the kernel renders from the store, renderer-free.
    store = SQLiteVerificationStore(container.database_path)
    request = store.list_requests(run_id)[0]
    assert decision_digest((request,), store) == view["decisionDigest"]
    from speccircuit_pr_review import PrReviewArtifactStore

    with PrReviewArtifactStore(container.database_path) as artifacts:
        comparison = artifacts.load_behavior_comparison(run_id)
    model = comparison.behaviors[0].after
    overlay = build_verification_overlay(
        model,
        evidence=store.list_evidence(request.request_id),
        assessments=store.list_assessments(request.request_id),
        decisions=store.selected_gate_decisions(request.request_id),
        request_id=request.request_id,
    )
    assert render_verification_text(model, overlay) == headless["textProjections"][0]["content"]
    store.close()


@pytest.mark.parametrize(
    ("policy", "status", "conclusion"),
    [
        # The pytest suite is required and the demo repository is unapproved: not satisfied.
        ({}, "policy_denied", "failure"),
        # The TypeScript pilot policy requires nothing, so the real gate is inconclusive
        # for that reason and the published status neither passes nor fails.
        (
            {
                "verification_profile_id": "pilot.typescript",
                "verification_policy_id": "pilot.typescript",
            },
            "inconclusive",
            "neutral",
        ),
    ],
)
def test_gate_summary_carries_the_selected_publication_decision_rationale(
    tmp_path: Path, policy: dict[str, str], status: str, conclusion: str
) -> None:
    container = _container(tmp_path, **policy)
    with TestClient(create_app(container)) as client:
        run_id = _submit(client)
    store = SQLiteVerificationStore(container.database_path)
    try:
        request = store.list_requests(run_id)[0]
        decision = next(
            d
            for d in store.selected_gate_decisions(request.request_id)
            if d.scope.kind == "publication"
        )
    finally:
        store.close()
    summary = container.program.verification.summary(run_id)
    assert summary is not None and summary.gate_status == decision.status == status
    assert summary.decision_id == decision.decision_id
    assert summary.rationale_codes == tuple(decision.rationale_codes) != ()
    assert (NO_REQUIREMENTS_IN_SCOPE in summary.rationale_codes) is (conclusion == "neutral")
    assert protected_conclusion(summary) == conclusion


_TYPESCRIPT = {
    "verification_profile_id": "pilot.typescript",
    "verification_policy_id": "pilot.typescript",
}


def test_typescript_profile_and_policy_are_selected_by_setting_and_reported_by_health(
    tmp_path: Path,
) -> None:
    installed = ProtectedRegistry.installed()
    profile = installed.profile("pilot.typescript", 1)
    policy = installed.policy("pilot.typescript", 1)
    container = _container(tmp_path, **_TYPESCRIPT)
    with TestClient(create_app(container)) as client:
        health = client.get("/api/health").json()["verification"]
    assert health["mode"] == "shadow" and health["authority"] == "evidence_only"
    assert health["profile"] == {"id": "pilot.typescript", "version": 1, "digest": profile.digest()}
    assert health["policy"] == {"id": "pilot.typescript", "version": 1, "digest": policy.digest()}
    # Every installed version is selectable and reports its own digest.
    digests = {profile.digest()}
    for version in (2, 3):
        selected = _container(
            tmp_path / f"v{version}", verification_profile_version=version, **_TYPESCRIPT
        )
        with TestClient(create_app(selected)) as client:
            reported = client.get("/api/health").json()["verification"]["profile"]
        assert reported["version"] == version
        assert reported["digest"] == installed.profile("pilot.typescript", version).digest()
        digests.add(reported["digest"])
    assert len(digests) == 3


def _typescript_root(tmp_path: Path, *, approve: str, version: int) -> Path:
    """Operator root: the installed profile unchanged, plus a new version approving a repository."""

    installed = ProtectedRegistry.installed()
    shipped = installed.profile("pilot.typescript", 1)
    document = shipped.model_dump(mode="json", by_alias=True)
    approval = {
        **document,
        "version": version,
        "approvedRepositories": [*document["approvedRepositories"], approve],
    }
    root = tmp_path / "protected"
    root.mkdir(mode=0o700)
    (root / "pilot-typescript.v1.profile.json").write_text(json.dumps(document), encoding="utf-8")
    (root / f"pilot-typescript.v{version}.profile.json").write_text(
        json.dumps(approval), encoding="utf-8"
    )
    (root / "pilot-typescript.policy.json").write_text(
        json.dumps(installed.policy("pilot.typescript", 1).model_dump(mode="json", by_alias=True)),
        encoding="utf-8",
    )
    return root


def test_pilot_repository_is_approved_by_a_new_protected_profile_version_not_a_setting(
    tmp_path: Path,
) -> None:
    repository = "PILOT/storefront"
    shipped = ProtectedRegistry.installed().profile("pilot.typescript", 1)
    assert repository not in shipped.approved_repositories
    root = _typescript_root(tmp_path, approve=repository, version=4)

    def binding(**overrides):
        return build_verification_binding(
            _settings(tmp_path, verification_protected_root=root, **_TYPESCRIPT, **overrides)
        )

    # No setting approves a repository. The blocking allowlist is the only repository
    # list among the settings, and naming the repository there changes nothing about
    # the profile: same document, same digest, still unapproved.
    unapproved = binding(
        verification_mode="blocking", verification_blocking_repositories=(repository,)
    )
    assert unapproved.profile.digest() == shipped.digest()
    assert repository not in unapproved.profile.approved_repositories

    # Selecting the new version is what approves it, and health reports that version's
    # digest, so the approval in force is identifiable from outside.
    approved = binding(verification_profile_version=4)
    assert repository in approved.profile.approved_repositories
    assert approved.profile.digest() != shipped.digest()
    container = build_container(
        _settings(
            tmp_path,
            verification_protected_root=root,
            verification_profile_version=4,
            **_TYPESCRIPT,
        ),
        verification=approved,
    )
    with TestClient(create_app(container)) as client:
        health = client.get("/api/health").json()["verification"]
    assert health["profile"] == {
        "id": "pilot.typescript",
        "version": 4,
        "digest": approved.profile.digest(),
    }
    assert health["policy"]["digest"] == approved.policy.digest()

    # A version the operator root does not hold is refused at startup; the installed
    # resources are not a fallback once a protected root is configured.
    with pytest.raises(VerificationStartupError, match="protected_resource_unknown_profile"):
        binding(verification_profile_version=3)


def test_disabled_mode_records_nothing_and_refusal_applies_to_production_only(
    tmp_path: Path,
) -> None:
    container = _container(tmp_path, verification_mode="disabled")
    with TestClient(create_app(container)) as client:
        run_id = _submit(client)
        view = client.get(f"/api/runs/{run_id}/verification").json()
        assert view["state"] == "disabled" and view["requests"] == []
        assert client.get("/api/health").json()["verification"]["sandbox_ready"] is True

    with pytest.raises(VerificationStartupError, match="image_unpinned"):
        build_container(
            _settings(tmp_path / "prod", demo_mode=False, verification_require_sandbox=True)
        )
    build_container(
        _settings(
            tmp_path / "prod-disabled",
            demo_mode=False,
            verification_require_sandbox=True,
            verification_mode="disabled",
        )
    ).close()


def test_rollback_to_disabled_keeps_earlier_records_inspectable(tmp_path: Path) -> None:
    container = _container(tmp_path)
    with TestClient(create_app(container)) as client:
        run_id = _submit(client)
        before = client.get(f"/api/runs/{run_id}/verification").json()
    assert before["state"] == "available" and before["requests"]

    rolled_back = _container(tmp_path, verification_mode="disabled")
    with TestClient(create_app(rolled_back)) as client:
        after = client.get(f"/api/runs/{run_id}/verification").json()

    # The run keeps its own state, records, and gate effect; only "mode" is current.
    # A fresh run under disabled mode is covered by the disabled-mode test above.
    assert after["state"] == "available" and after["mode"] == "disabled"
    assert after["requests"] == before["requests"]
    assert after["decisionDigest"] == before["decisionDigest"]
    assert after["gateEffect"] == before["gateEffect"]


def test_rollout_settings_are_strict() -> None:
    with pytest.raises(ValueError, match="allowlist"):
        Settings(verification_mode="blocking")
    blocking = Settings(
        verification_mode="blocking",
        verification_blocking_repositories=("acme/widget", " acme/widget ", ""),
    )
    assert blocking.verification_blocking_repositories == ("acme/widget",)
    with pytest.raises(ValueError):
        Settings(verification_mode="advisory")
    with pytest.raises(ValueError, match="absolute"):
        Settings(verification_artifact_root=Path("relative/artifacts"))
    with pytest.raises(ValueError, match="absolute"):
        Settings(verification_protected_root=Path("relative/protected"))
    with pytest.raises(ValueError, match="unknown verification limit"):
        Settings(verification_limit_overrides='{"shell": 1}')
    with pytest.raises(ValueError, match="positive integer"):
        Settings(verification_limit_overrides='{"wall_time_seconds": 0}')
    with pytest.raises(ValueError, match="not valid JSON"):
        Settings(verification_limit_overrides="{")
    tightened = Settings(verification_limit_overrides='{"wall_time_seconds": 60}')
    assert tightened.verification_limit_override_values() == {"wall_time_seconds": 60}
    with pytest.raises(VerificationStartupError, match="limit_override_exceeds"):
        build_verification_binding(
            Settings(demo_mode=True, verification_limit_overrides='{"wall_time_seconds": 3600}')
        )
    assert Settings().graphical_drakon_enabled is True
    assert Settings().verification_mode == "shadow"
