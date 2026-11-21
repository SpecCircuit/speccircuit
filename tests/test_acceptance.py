from __future__ import annotations

import hashlib
import json

import httpx
import pytest

from speccircuit_api.acceptance import (
    AcceptanceFailure,
    _expected_failure_summary,
    main,
    run_provider_acceptance,
    verify_acceptance,
)
from speccircuit_api.bootstrap import build_container
from speccircuit_api.config import Settings
from speccircuit_core.behavior import (
    ActionStep,
    BehaviorComparison,
    BehaviorComparisonSummary,
    BehaviorModel,
    create_behavior_comparison_item,
)
from speccircuit_core.events import EventType, Recorder
from speccircuit_pr_review import PrReviewArtifactStore
from support.db import migrated_url
from support.provider_fakes import (
    BODY_CANARY,
    TOKEN_CANARY,
    BitbucketFake,
    GitHubFake,
    authorized_client,
)


def _container(tmp_path):
    return build_container(
        Settings(
            database_url=migrated_url(tmp_path / 'acceptance.db'),
            knowledge_vault_path=tmp_path / "knowledge",
            demo_mode=True,
            allowed_pr_hosts=("example.test",),
            llm_model='{"strong":"default","medium":"review"}',
        )
    )


def _record_complete_evidence(
    container,
    tmp_path,
    *,
    include_get_file: bool = True,
    include_comparison: bool = True,
) -> str:
    run_id = "acceptance-run"
    recorder = Recorder(container.event_store, run_id, "acceptance-test")
    recorder.record(
        EventType.RUN_STARTED,
        {
            "flow_name": "pr-review-speccircuit-v2",
            "inputs": {"pr_url": "https://example.test/pr/1"},
            "step_names": ["one"],
        },
    )
    operations = ["get_pull_request", "get_diff", "list_repository_files"]
    if include_get_file:
        operations.append("get_file")
    for operation in operations:
        payload = {"adapter": "bitbucket", "operation": operation}
        recorder.record(EventType.DATA_EGRESS, payload)
        recorder.record(EventType.ADAPTER_CALL_COMPLETED, payload)
    recorder.record(EventType.DATA_EGRESS, {"adapter": "foundry", "operation": "complete"})
    recorder.record(
        EventType.ADAPTER_CALL_COMPLETED,
        {"adapter": "foundry", "operation": "complete"},
    )
    recorder.record(EventType.GRAPH_BUILT, {"node_count": 1})
    recorder.record(EventType.REVIEW_RESULT, {"findings": []})
    recorder.record(
        EventType.TOKENS_USED,
        {"model": "review", "cost_source": "provider", "step": 5, "skill": "correctness"},
        tokens_in=10,
        tokens_out=5,
        cost=0.25,
    )
    vault = tmp_path / "knowledge"
    vault.mkdir(parents=True, exist_ok=True)
    note = vault / "note.md"
    data = b"safe acceptance note"
    note.write_bytes(data)
    recorder.record(
        EventType.KNOWLEDGE_WRITTEN,
        {
            "path": "note.md",
            "byte_count": len(data),
            "content_hash": hashlib.sha256(data).hexdigest(),
        },
    )
    if include_comparison:
        before = BehaviorModel(
            id="behavior_acceptance",
            title="Accept payment",
            body=(ActionStep(id="step_accept", title="Accept payment"),),
        )
        after = BehaviorModel(
            id="behavior_acceptance",
            title="Accept payment",
            body=(ActionStep(id="step_accept", title="Accept payment with retry"),),
        )
        item = create_behavior_comparison_item(
            id="impact_acceptance",
            title="Accept payment",
            classification="behavior_modified",
            confidence="high",
            before=before,
            after=after,
            summary="Payment acceptance now retries transient failures.",
        )
        comparison = BehaviorComparison(
            id="comparison_acceptance",
            repository="acceptance/repository",
            base_sha="a" * 40,
            head_sha="b" * 40,
            status="complete",
            summary=BehaviorComparisonSummary(
                modified_behaviors=1,
                added_behaviors=0,
                removed_behaviors=0,
                uncertain_behaviors=0,
            ),
            behaviors=(item,),
        )
        with PrReviewArtifactStore(container.database_path) as artifacts:
            artifacts.save_behavior_comparison(run_id, comparison)
    recorder.record(EventType.RUN_COMPLETED)
    return run_id


def test_acceptance_verifies_provider_knowledge_terminal_and_cost_evidence(tmp_path) -> None:
    container = _container(tmp_path)
    try:
        run_id = _record_complete_evidence(container, tmp_path)
        summary = verify_acceptance(
            container,
            run_id,
            tmp_path / "knowledge",
            require_priced_cost=True,
        )
        assert summary["status"] == "passed"
        assert summary["tokens_in"] == 10
        assert summary["tokens_out"] == 5
        assert summary["cost"] == pytest.approx(0.25)
        assert summary["cost_source"] == "provider"
        assert summary["comparison_status"] == "complete"
        assert summary["comparison_item_count"] == 1
        assert all(summary["checks"].values())
    finally:
        container.close()


def test_acceptance_rejects_legacy_findings_without_a_useful_comparison(tmp_path) -> None:
    container = _container(tmp_path)
    try:
        run_id = _record_complete_evidence(
            container, tmp_path, include_comparison=False
        )
        with pytest.raises(AcceptanceFailure, match="acceptance_checks_failed") as caught:
            verify_acceptance(container, run_id, tmp_path / "knowledge")
        assert caught.value.summary is not None
        assert caught.value.summary["checks"]["review_events"] is True
        assert caught.value.summary["checks"]["useful_behavior_comparison"] is False
    finally:
        container.close()


def test_acceptance_rejects_missing_required_provider_operation(tmp_path) -> None:
    container = _container(tmp_path)
    try:
        run_id = _record_complete_evidence(container, tmp_path, include_get_file=False)
        with pytest.raises(AcceptanceFailure, match="acceptance_checks_failed") as caught:
            verify_acceptance(container, run_id, tmp_path / "knowledge")
        assert caught.value.summary is not None
        assert caught.value.summary["checks"]["vcs_reads"] is False
    finally:
        container.close()


def test_acceptance_cli_refuses_unsafe_execution_before_runner(capsys) -> None:
    calls = 0

    def runner(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return {"status": "passed"}

    assert main(["--pr-url", "https://example.test/pr/1"], runner=runner) == 2
    assert json.loads(capsys.readouterr().out)["category"] == "confirmation_required"

    assert main(
        ["--pr-url", "https://example.test/pr/1", "--confirm-live-providers"],
        environ={"CI": "true"},
        runner=runner,
    ) == 2
    assert json.loads(capsys.readouterr().out)["category"] == "ci_execution_refused"

    assert main(
        [
            "--pr-url",
            "https://user:secret@example.test/pr/1",
            "--confirm-live-providers",
        ],
        environ={},
        runner=runner,
    ) == 1
    output = capsys.readouterr().out
    assert json.loads(output)["category"] == "pr_url_not_allowed"
    assert "secret" not in output
    assert calls == 0


def test_acceptance_cli_enforces_host_allowlist_for_both_providers(capsys) -> None:
    calls: list[str] = []

    def runner(settings, pr_url, **_kwargs):
        calls.append(f"{settings.vcs_provider}:{pr_url}")
        return {"status": "passed"}

    for provider in ("bitbucket", "github"):

        def settings_factory(provider=provider):
            return Settings(
                demo_mode=False,
                vcs_provider=provider,
                allowed_pr_hosts=("approved.example.test",),
            )

        denied = main(
            [
                "--pr-url",
                "https://denied.example.test/pull/1",
                "--confirm-live-providers",
            ],
            environ={},
            settings_factory=settings_factory,
            runner=runner,
        )
        assert denied == 1
        assert json.loads(capsys.readouterr().out)["category"] == "pr_url_not_allowed"

        allowed = main(
            [
                "--pr-url",
                "https://approved.example.test/pull/1",
                "--confirm-live-providers",
            ],
            environ={},
            settings_factory=settings_factory,
            runner=runner,
        )
        assert allowed == 0
        assert json.loads(capsys.readouterr().out)["status"] == "passed"

    assert calls == [
        "bitbucket:https://approved.example.test/pull/1",
        "github:https://approved.example.test/pull/1",
    ]


@pytest.mark.parametrize(
    ("exception_type", "expected", "category"),
    [
        (
            "BitbucketAuthenticationError",
            "authentication",
            "provider_authentication_failed",
        ),
        ("ProviderRateLimitError", "provider-rate", "provider_rate_limited"),
    ],
)
def test_expected_failure_modes_use_distinct_sanitized_categories(
    tmp_path, exception_type, expected, category
) -> None:
    container = _container(tmp_path)
    try:
        recorder = Recorder(container.event_store, "failure-run", "acceptance-test")
        recorder.record(
            EventType.ADAPTER_CALL_FAILED,
            {
                "adapter": "bitbucket",
                "operation": "get_pull_request",
                "exception_type": exception_type,
            },
        )
        summary = _expected_failure_summary(
            container.event_store.read("failure-run"), expected, "bitbucket"
        )
        assert summary == {
            "status": "passed",
            "mode": f"expected_{expected.replace('-', '_')}_failure",
            "observed_category": category,
            "vcs_provider": "bitbucket",
        }
        assert "response" not in json.dumps(summary)
    finally:
        container.close()


def test_expected_failure_mode_rejects_a_different_failure_class(tmp_path) -> None:
    container = _container(tmp_path)
    try:
        recorder = Recorder(container.event_store, "failure-run", "acceptance-test")
        recorder.record(
            EventType.ADAPTER_CALL_FAILED,
            {
                "adapter": "foundry",
                "operation": "complete",
                "exception_type": "ProviderRateLimitError",
            },
        )
        with pytest.raises(AcceptanceFailure, match="expected_failure_not_observed"):
            _expected_failure_summary(
                container.event_store.read("failure-run"),
                "authentication",
                "bitbucket",
            )
    finally:
        container.close()


def test_acceptance_cli_passes_the_selected_expected_failure_mode(capsys) -> None:
    received = None

    def runner(*_args, **kwargs):
        nonlocal received
        received = kwargs["expected_failure"]
        return {"status": "passed", "mode": "expected_provider_rate_failure"}

    result = main(
        [
            "--pr-url",
            "https://example.test/pr/1",
            "--confirm-live-providers",
            "--expect-failure",
            "provider-rate",
        ],
        environ={},
        settings_factory=lambda: Settings(
            demo_mode=False,
            allowed_pr_hosts=("example.test",),
        ),
        runner=runner,
    )
    assert result == 0
    assert received == "provider-rate"
    assert json.loads(capsys.readouterr().out)["status"] == "passed"


def test_acceptance_cli_sanitizes_runner_failure(capsys) -> None:
    marker = "credential-source-must-not-print"

    def fail(*_args, **_kwargs):
        raise RuntimeError(marker)

    result = main(
        ["--pr-url", "https://example.test/pr/1", "--confirm-live-providers"],
        environ={},
        settings_factory=lambda: Settings(
            demo_mode=False, allowed_pr_hosts=("example.test",)
        ),
        runner=fail,
    )
    output = capsys.readouterr().out
    assert result == 1
    assert json.loads(output)["category"] == "acceptance_execution_failed"
    assert marker not in output


def _provider_settings(kind: str) -> Settings:
    if kind == "github":
        return Settings(
            demo_mode=False,
            vcs_provider="github",
            github_base_url="https://github.com",
            github_token=TOKEN_CANARY,
        )
    return Settings(
        demo_mode=False,
        vcs_provider="bitbucket",
        bitbucket_base_url="https://stash.example.test/bitbucket",
        bitbucket_token=TOKEN_CANARY,
    )


_PROVIDER_PR_URLS = {
    "github": "https://github.com/acme/widgets/pull/7",
    "bitbucket": "https://stash.example.test/bitbucket/projects/ACME/repos/widgets/pull-requests/7",
}


@pytest.mark.parametrize(
    ("kind", "fake", "deployment"),
    [("github", GitHubFake, "github.com"), ("bitbucket", BitbucketFake, "bitbucket_dc")],
)
def test_provider_reads_mode_exercises_pinned_reads_for_both_providers(
    kind, fake, deployment
) -> None:
    server = fake()
    summary = run_provider_acceptance(
        _provider_settings(kind),
        _PROVIDER_PR_URLS[kind],
        client_factory=lambda token: authorized_client(server.transport()),
    )
    assert summary["status"] == "passed"
    assert summary["mode"] == "provider_reads"
    assert summary["deployment"] == deployment
    assert all(summary["checks"].values())
    assert summary["changed_file_count"] == 7
    serialized = json.dumps(summary)
    assert TOKEN_CANARY not in serialized and "widgets" not in serialized


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (httpx.Response(401), "authentication"),
        (httpx.Response(429, headers={"retry-after": "1"}), "provider-rate"),
        (httpx.Response(503), "provider-unavailable"),
    ],
)
def test_provider_reads_mode_observes_expected_sanitized_failures(
    monkeypatch, reply, expected
) -> None:
    monkeypatch.setattr("speccircuit_adapters.vcs._http.time.sleep", lambda seconds: None)
    server = GitHubFake()
    for _ in range(5):
        server.inject("/pulls/7", reply)
    summary = run_provider_acceptance(
        _provider_settings("github"),
        _PROVIDER_PR_URLS["github"],
        expected_failure=expected,
        client_factory=lambda token: authorized_client(server.transport()),
    )
    assert summary["status"] == "passed"
    assert summary["deployment"] == "github.com"

    unexpected = GitHubFake()
    unexpected.inject("/pulls/7", httpx.Response(401, json={"message": BODY_CANARY}))
    with pytest.raises(AcceptanceFailure) as failed:
        run_provider_acceptance(
            _provider_settings("github"),
            _PROVIDER_PR_URLS["github"],
            client_factory=lambda token: authorized_client(unexpected.transport()),
        )
    assert failed.value.category == "provider_authentication_failed"
    assert BODY_CANARY not in str(failed.value)


def test_acceptance_cli_dispatches_provider_reads_only(capsys) -> None:
    calls: list[str] = []

    def provider_runner(settings, pr_url, **kwargs):
        calls.append(pr_url)
        return {"status": "passed", "mode": "provider_reads"}

    def full_runner(*_args, **_kwargs):
        raise AssertionError("the full LLM run must not start in provider-reads mode")

    result = main(
        [
            "--pr-url",
            "https://github.com/acme/widgets/pull/7",
            "--confirm-live-providers",
            "--provider-reads-only",
        ],
        environ={},
        settings_factory=lambda: _provider_settings("github"),
        runner=full_runner,
        provider_runner=provider_runner,
    )
    assert result == 0
    assert calls == ["https://github.com/acme/widgets/pull/7"]
    assert json.loads(capsys.readouterr().out)["mode"] == "provider_reads"
