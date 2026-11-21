"""Contract tests for the shared execution value types and ports (VK1)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from speccircuit_core.execution import (
    ApprovedCommand,
    ArtifactIntegrityError,
    ArtifactRef,
    ArtifactStore,
    CommandResult,
    EnvironmentIdentity,
    EnvironmentSpec,
    ExecutionAttempt,
    ExecutionEnvironment,
    ExecutionResult,
    ExpectedReport,
    ReportArtifact,
    ResourceLimits,
    RevisionArtifactProvider,
    RunExecutor,
    RunSpec,
    SourceRevision,
    canonical_json,
    compute_digest,
    content_digest,
)
from support.execution_fakes import (
    FakeExecutionEnvironment,
    FakeRunExecutor,
    InMemoryArtifactStore,
)

BASE = "a" * 40
HEAD = "b" * 40
IMAGE = "sha256:" + "c" * 64
NOW = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)


def archive_ref(store: InMemoryArtifactStore | None = None) -> ArtifactRef:
    store = store or InMemoryArtifactStore()
    return store.store(
        b"PK\x03\x04archive",
        media_type="application/x-tar",
        classification="revision_archive",
    )


def limits(**overrides: int) -> ResourceLimits:
    values = {
        "wall_time_seconds": 600,
        "cpu_seconds": 900,
        "memory_bytes": 2 * 1024**3,
        "max_pids": 256,
        "writable_bytes": 1024**3,
        "output_bytes": 4 * 1024 * 1024,
        "max_artifact_count": 32,
        "max_artifact_bytes": 64 * 1024 * 1024,
    }
    values.update(overrides)
    return ResourceLimits(**values)


def environment() -> EnvironmentSpec:
    return EnvironmentSpec(
        adapter="podman-rootless",
        platform="linux-amd64",
        image_digest=IMAGE,
        toolchain_version="verification-image 2026.09",
    )


def command(**overrides) -> ApprovedCommand:
    values = {
        "template_id": "python.pytest",
        "template_version": 1,
        "argv": ("python3", "-m", "pytest", "-q", "--junitxml=reports/junit.xml"),
        "expected_reports": (ExpectedReport(kind="junit_xml", path="reports/junit.xml"),),
    }
    values.update(overrides)
    return ApprovedCommand(**values)


def run_spec(**overrides) -> RunSpec:
    values = {
        "request_id": "req-1",
        "profile_id": "pilot.python",
        "profile_version": 1,
        "policy_digest": "d" * 64,
        "source": SourceRevision(
            repository="team/repo",
            base_sha=BASE,
            head_sha=HEAD,
            revision_artifact=archive_ref(),
        ),
        "environment": environment(),
        "limits": limits(),
        "deadline": NOW + timedelta(minutes=30),
        "commands": (command(),),
    }
    values.update(overrides)
    return RunSpec(**values)


def attempt(spec: RunSpec, number: int = 1) -> ExecutionAttempt:
    return ExecutionAttempt(
        attempt_id=f"att-{number}",
        request_id=spec.request_id,
        run_spec_digest=spec.digest(),
        attempt_number=number,
        environment=spec.environment.identity(),
        created_at=NOW,
    )


def test_models_are_frozen_strict_and_reject_unknown_fields() -> None:
    spec = run_spec()
    with pytest.raises(ValidationError):
        RunSpec(**{**spec.model_dump(by_alias=True), "extra": 1})
    with pytest.raises(ValidationError):
        spec.request_id = "other"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        ResourceLimits(**{**limits().model_dump(), "wall_time_seconds": 3_601})
    with pytest.raises(ValidationError):
        ResourceLimits(**{**limits().model_dump(), "memory_bytes": 1.5})
    with pytest.raises(ValidationError):
        RunSpec(**{**spec.model_dump(by_alias=True), "schemaVersion": "1"})


def test_run_spec_round_trips_through_camel_case_json_with_stable_digest() -> None:
    spec = run_spec()
    payload = json.loads(spec.model_dump_json(by_alias=True))
    assert "requestId" in payload and "imageDigest" in payload["environment"]
    restored = RunSpec.model_validate(payload)
    assert restored == spec
    assert restored.digest() == spec.digest()
    assert canonical_json(restored) == canonical_json(spec)
    assert compute_digest(spec) == spec.digest()
    assert spec.digest() != run_spec(request_id="req-2").digest()


def test_run_spec_requires_a_materialized_revision_artifact() -> None:
    with pytest.raises(ValidationError, match="materialized revision artifact"):
        run_spec(source=SourceRevision(repository="team/repo", base_sha=BASE, head_sha=HEAD))
    with pytest.raises(ValidationError, match="distinct"):
        SourceRevision(repository="team/repo", base_sha=BASE, head_sha=BASE)
    stdout_ref = InMemoryArtifactStore().store(
        b"x", media_type="text/plain", classification="command_stdout"
    )
    with pytest.raises(ValidationError, match="revision_archive"):
        SourceRevision(
            repository="team/repo", base_sha=BASE, head_sha=HEAD, revision_artifact=stdout_ref
        )


def test_approved_command_is_an_argument_vector_and_never_a_shell() -> None:
    with pytest.raises(ValidationError, match="shell interpreters"):
        command(argv=("/bin/sh", "-c", "pytest"))
    with pytest.raises(ValidationError, match="shell interpreters"):
        command(argv=("bash", "-lc", "make test"))
    with pytest.raises(ValidationError, match="option"):
        command(argv=("--version",))
    with pytest.raises(ValidationError, match="NUL"):
        command(argv=("python3", "a\x00b"))
    with pytest.raises(ValidationError):
        command(argv=())
    with pytest.raises(ValidationError):
        command(argv="python3 -m pytest")
    with pytest.raises(ValidationError):
        command(environment={"PATH": "/tmp"})
    for bad in ("/abs/path", "../up", "a/../b", "a//b", "C:\\x", "./here", "a\\b"):
        with pytest.raises(ValidationError):
            command(working_directory=bad)
        with pytest.raises(ValidationError):
            ExpectedReport(kind="json", path=bad)
    with pytest.raises(ValidationError, match="unique"):
        command(
            expected_reports=(
                ExpectedReport(kind="json", path="r.json"),
                ExpectedReport(kind="junit_xml", path="r.json"),
            )
        )


def test_environment_spec_pins_image_digest_and_denies_network() -> None:
    with pytest.raises(ValidationError):
        EnvironmentSpec(**{**environment().model_dump(), "image_digest": "python:3.12"})
    with pytest.raises(ValidationError):
        EnvironmentSpec(**{**environment().model_dump(), "image_digest": "sha256:abc"})
    with pytest.raises(ValidationError):
        EnvironmentSpec(**{**environment().model_dump(), "network_mode": "bridge"})
    identity = environment().identity()
    assert identity.digest == compute_digest(environment())
    assert identity.spec() == environment()
    with pytest.raises(ValidationError, match="digest does not match"):
        EnvironmentIdentity(**{**identity.model_dump(), "digest": "0" * 64})


def test_run_spec_bounds_commands_and_timestamps() -> None:
    with pytest.raises(ValidationError, match="wall-time"):
        run_spec(commands=(command(timeout_seconds=601),))
    with pytest.raises(ValidationError, match="timezone"):
        run_spec(deadline=datetime(2026, 9, 8, 12, 0))
    with pytest.raises(ValidationError):
        run_spec(commands=())
    with pytest.raises(ValidationError):
        run_spec(commands=tuple(command() for _ in range(65)))


def test_command_and_execution_results_keep_status_fields_consistent() -> None:
    store = InMemoryArtifactStore()
    stdout = store.store(b"ok", media_type="text/plain", classification="command_stdout")
    report = store.store(b"<testsuite/>", media_type="application/xml", classification="report")
    base = {
        "command_index": 0,
        "template_id": "python.pytest",
        "template_version": 1,
        "duration_ms": 10,
    }
    CommandResult(**base, status="exited", exit_code=1, stdout=stdout)
    with pytest.raises(ValidationError, match="exit code"):
        CommandResult(**base, status="exited")
    with pytest.raises(ValidationError, match="signal"):
        CommandResult(**base, status="signaled")
    with pytest.raises(ValidationError, match="name the limit"):
        CommandResult(**base, status="limit_exceeded")
    with pytest.raises(ValidationError, match="wall-time"):
        CommandResult(**base, status="timed_out", limit_exceeded="memory")
    with pytest.raises(ValidationError, match="cannot carry results"):
        CommandResult(**base, status="not_started", exit_code=0)
    with pytest.raises(ValidationError, match="command_stdout"):
        CommandResult(**base, status="exited", exit_code=0, stdout=report)
    ReportArtifact(kind="junit_xml", path="reports/junit.xml", state="present", artifact=report)
    with pytest.raises(ValidationError, match="requires an artifact"):
        ReportArtifact(kind="junit_xml", path="reports/junit.xml", state="present")
    with pytest.raises(ValidationError, match="cannot carry"):
        ReportArtifact(kind="json", path="r.json", state="missing", artifact=report)
    with pytest.raises(ValidationError, match="classified as report"):
        ReportArtifact(kind="json", path="r.json", state="present", artifact=stdout)

    spec = run_spec()
    result = {
        "attempt_id": "att-1",
        "run_spec_digest": spec.digest(),
        "started_at": NOW,
        "finished_at": NOW,
        "workspace_destroyed": True,
    }
    ExecutionResult(**result, status="completed")
    with pytest.raises(ValidationError, match="failure code"):
        ExecutionResult(**result, status="infrastructure_error")
    with pytest.raises(ValidationError, match="cancellation request"):
        ExecutionResult(**result, status="cancelled")
    with pytest.raises(ValidationError, match="precede"):
        ExecutionResult(**{**result, "finished_at": NOW - timedelta(seconds=1)}, status="completed")
    first = CommandResult(**base, status="exited", exit_code=0)
    second = CommandResult(**{**base, "command_index": 1}, status="exited", exit_code=0)
    with pytest.raises(ValidationError, match="ordered and unique"):
        ExecutionResult(**result, status="completed", commands=(second, first))


def test_artifact_refs_are_content_addressed_and_never_paths() -> None:
    store = InMemoryArtifactStore()
    ref = store.store(b"hello", media_type="text/plain", classification="command_stdout")
    assert ref.digest == content_digest(b"hello") and ref.size_bytes == 5
    assert "/" not in ref.storage_id
    assert store.read(ref) == b"hello"
    store.tamper(ref, b"hacked")
    with pytest.raises(ArtifactIntegrityError):
        store.read(ref)
    with pytest.raises(ValidationError):
        ArtifactRef(
            digest=ref.digest,
            size_bytes=5,
            media_type="text/plain",
            classification="command_stdout",
            storage_id="/var/lib/speccircuit/blob",
        )
    with pytest.raises(ValidationError):
        ArtifactRef(
            digest=ref.digest,
            size_bytes=5,
            media_type="Text/Plain; charset=utf-8",
            classification="command_stdout",
            storage_id="blob",
        )


def test_fakes_satisfy_the_runtime_checkable_ports() -> None:
    store = InMemoryArtifactStore()
    fake_environment = FakeExecutionEnvironment()
    fake_executor = FakeRunExecutor()
    assert isinstance(store, ArtifactStore)
    assert isinstance(fake_environment, ExecutionEnvironment)
    assert isinstance(fake_executor, RunExecutor)
    assert not isinstance(fake_executor, RevisionArtifactProvider)

    spec = run_spec(
        source=SourceRevision(
            repository="team/repo",
            base_sha=BASE,
            head_sha=HEAD,
            revision_artifact=archive_ref(store),
        )
    )
    handle = fake_environment.create(attempt(spec), spec)
    fake_environment.materialize(handle, spec.source, store)
    result = fake_environment.run(
        handle, spec.commands[0], command_index=0, limits=spec.limits, artifacts=store
    )
    assert result.status == "exited" and result.exit_code == 0
    assert fake_environment.destroy(handle)
    assert not fake_environment.live_workspaces
    outcome = fake_executor.execute(spec, attempt(spec), store)
    assert outcome.status == "completed" and outcome.run_spec_digest == spec.digest()


def test_attempt_binds_request_spec_digest_and_environment_identity() -> None:
    spec = run_spec()
    first = attempt(spec, 1)
    second = attempt(spec, 2)
    assert first.attempt_id != second.attempt_id
    assert first.run_spec_digest == second.run_spec_digest == spec.digest()
    with pytest.raises(ValidationError):
        ExecutionAttempt(**{**first.model_dump(), "attempt_number": 0})
    with pytest.raises(ValidationError, match="timezone"):
        ExecutionAttempt(**{**first.model_dump(), "created_at": datetime(2026, 1, 1)})
