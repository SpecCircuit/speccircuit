from __future__ import annotations

import json
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from speccircuit_api.bootstrap import build_container
from speccircuit_api.config import Settings
from speccircuit_api.local_review_cli import main as local_cli_main
from speccircuit_api.main import create_app
from speccircuit_pr_review import PrReviewArtifactStore
from support.db import migrated_path, migrated_url


def _git(repository: Path, *arguments: str) -> str:
    result = subprocess.run(
        ("git", "-C", str(repository), *arguments),
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _repository_fixture(tmp_path: Path) -> tuple[Path, Path, str, str, str]:
    approved = tmp_path / "approved"
    repository = approved / "retry-service"
    repository.mkdir(parents=True)
    _git(repository, "init", "-b", "main")
    _git(repository, "config", "user.email", "fixture@example.test")
    _git(repository, "config", "user.name", "Fixture")
    (repository / "src").mkdir()
    (repository / "src" / "helper.js").write_text(
        "export const request = (value) => value;\n"
        "export const retry = (operation) => operation();\n",
        encoding="utf-8",
    )
    (repository / "src" / "service.ts").write_text(
        "import { request, retry } from './helper.js';\n\n"
        "export function total(value: number): number {\n"
        "  return request(value);\n"
        "}\n",
        encoding="utf-8",
    )
    (repository / ".env").write_text("PRIVATE_VALUE=base\n", encoding="utf-8")
    _git(repository, "add", ".")
    _git(repository, "commit", "-m", "base")
    base_sha = _git(repository, "rev-parse", "HEAD")

    _git(repository, "checkout", "-b", "feature/retry")
    (repository / "src" / "service.ts").write_text(
        "import { request, retry } from './helper.js';\n\n"
        "export function total(value: number): number {\n"
        "  return retry(() => request(value));\n"
        "}\n",
        encoding="utf-8",
    )
    (repository / ".env").write_text("PRIVATE_VALUE=head\n", encoding="utf-8")
    _git(repository, "add", ".")
    _git(repository, "commit", "-m", "retry request")
    head_sha = _git(repository, "rev-parse", "HEAD")

    _git(repository, "checkout", "-b", "docs-only")
    (repository / "README.md").write_text("Documentation only.\n", encoding="utf-8")
    (repository / ".env").write_text("PRIVATE_VALUE=docs\n", encoding="utf-8")
    _git(repository, "add", "README.md", ".env")
    _git(repository, "commit", "-m", "docs and excluded secret")
    docs_sha = _git(repository, "rev-parse", "HEAD")

    (repository / "src" / "service.ts").write_text(
        "export const dirty = 'working tree must survive';\n", encoding="utf-8"
    )
    (repository / "untracked.ts").write_text("export const untracked = true;\n")
    return approved, repository, base_sha, head_sha, docs_sha


def _settings(tmp_path: Path, approved: Path) -> Settings:
    return Settings(
        database_url=migrated_url(tmp_path / 'local-review.sqlite'),
        knowledge_vault_path=tmp_path / "knowledge",
        demo_mode=True,
        allowed_local_repository_roots=(approved,),
        max_source_files=20,
    )


def _submit(
    client: TestClient,
    repository: Path,
    base_ref: str,
    head_ref: str,
    *,
    use_merge_base: bool = True,
) -> dict[str, object]:
    response = client.post(
        "/api/local-reviews",
        json={
            "repositoryPath": str(repository),
            "baseRef": base_ref,
            "headRef": head_ref,
            "useMergeBase": use_merge_base,
        },
    )
    assert response.status_code == 202
    run_id = response.json()["runId"]
    detail = client.get(f"/api/local-reviews/{run_id}")
    assert detail.status_code == 200
    return detail.json()


def test_local_review_reads_immutable_base_head_persists_and_preserves_dirty_tree(
    tmp_path: Path,
) -> None:
    approved, repository, base_sha, head_sha, _docs_sha = _repository_fixture(tmp_path)
    before_status = _git(repository, "status", "--porcelain=v1", "--untracked-files=all")
    before_branch = _git(repository, "symbolic-ref", "--short", "HEAD")
    container = build_container(_settings(tmp_path, approved))

    with TestClient(create_app(container)) as client:
        detail = _submit(client, repository, "main", "feature/retry")
        run_id = detail["runId"]
        assert detail["status"] == "completed"
        assert detail["requestedBaseSha"] == base_sha
        assert detail["baseSha"] == base_sha
        assert detail["headSha"] == head_sha
        assert [stage["status"] for stage in detail["stages"]] == [
            "completed",
            "completed",
            "completed",
            "completed",  # Verification: headless; local repo is not on an approved profile
            "skipped",  # Reconciliation: no persistent program bound
            "skipped",  # Publication: a local review has no pull request
            "completed",
        ]
        assert detail["behaviorComparison"]["item_count"] == 1

        artifact = client.get(detail["comparisonUrl"])
        assert artifact.status_code == 200
        comparison = artifact.json()["comparison"]
        assert comparison["baseSha"] == base_sha
        assert comparison["headSha"] == head_sha
        assert comparison["behaviors"][0]["classification"] == "behavior_modified"

        with PrReviewArtifactStore(container.database_path) as artifacts:
            base = artifacts.load_revision_sources(run_id, "base")
            head = artifacts.load_revision_sources(run_id, "head")
            diff = artifacts.load_diff(run_id)
            stored = artifacts.load_behavior_comparison(run_id)
        assert base is not None and head is not None and diff is not None and stored is not None
        assert "return request(value);" in base.sources["src/service.ts"]
        assert "return retry(() => request(value));" in head.sources["src/service.ts"]
        assert "src/helper.js" in base.sources and "src/helper.js" in head.sources
        assert ".env" not in base.sources and ".env" not in head.sources
        assert [changed.path for changed in diff.files] == ["src/service.ts"]
        assert "retry(() => request(value))" in diff.text
        assert "PRIVATE_VALUE" not in diff.text

        first_content_sha = detail["behaviorComparison"]["content_sha"]
        rerun = client.post(
            f"/api/runs/{run_id}/steps/Behavior%20comparison/rerun", json={}
        )
        assert rerun.status_code == 202
        assert rerun.json()["runId"] == run_id
        assert rerun.json()["baseSha"] == base_sha
        assert rerun.json()["headSha"] == head_sha
        assert "stages" in rerun.json()
        after_rerun = client.get(f"/api/local-reviews/{run_id}").json()
        assert after_rerun["status"] == "completed"
        assert after_rerun["behaviorComparison"]["content_sha"] == first_content_sha

        events = client.get(f"/api/runs/{run_id}/events").json()
        serialized = json.dumps(events)
        assert "PRIVATE_VALUE" not in serialized
        assert "working tree must survive" not in serialized

    assert _git(repository, "status", "--porcelain=v1", "--untracked-files=all") == before_status
    assert _git(repository, "symbolic-ref", "--short", "HEAD") == before_branch


def test_local_review_returns_complete_no_change_for_non_source_and_secret_commit(
    tmp_path: Path,
) -> None:
    approved, repository, _base_sha, head_sha, docs_sha = _repository_fixture(tmp_path)
    container = build_container(_settings(tmp_path, approved))
    with TestClient(create_app(container)) as client:
        detail = _submit(client, repository, "feature/retry", "docs-only")
        assert detail["baseSha"] == head_sha
        assert detail["headSha"] == docs_sha
        assert detail["behaviorComparison"]["status"] == "complete"
        assert detail["behaviorComparison"]["item_count"] == 0
        comparison = client.get(detail["comparisonUrl"]).json()["comparison"]
        assert comparison["behaviors"] == []
        assert comparison["nonBehavioralSummary"]
        with PrReviewArtifactStore(container.database_path) as artifacts:
            base = artifacts.load_revision_sources(detail["runId"], "base")
            head = artifacts.load_revision_sources(detail["runId"], "head")
            diff = artifacts.load_diff(detail["runId"])
        assert base is not None and head is not None and diff is not None
        assert dict(base.sources) == {}
        assert dict(head.sources) == {}
        assert diff.files == () and diff.text == ""


def test_local_review_rejects_root_traversal_and_reports_ref_failures_safely(
    tmp_path: Path,
) -> None:
    approved, repository, _base_sha, _head_sha, _docs_sha = _repository_fixture(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    _git(outside, "init", "-b", "main")
    container = build_container(_settings(tmp_path, approved))
    with TestClient(create_app(container)) as client:
        for denied in (outside, repository / "src", repository / ".."):
            response = client.post(
                "/api/local-reviews",
                json={
                    "repositoryPath": str(denied),
                    "baseRef": "main",
                    "headRef": "feature/retry",
                },
            )
            assert response.status_code == 422
            assert response.json() == {"detail": "Local repository path is not allowed."}

        for bad_ref in ("missing-ref", "--help"):
            response = client.post(
                "/api/local-reviews",
                json={
                    "repositoryPath": str(repository),
                    "baseRef": "docs-only",
                    "headRef": bad_ref,
                },
            )
            assert response.status_code == 422
            assert response.json() == {
                "detail": "Local review refs could not be resolved."
            }

        detail = _submit(client, repository, "docs-only", "docs-only")
        assert detail["status"] == "failed"
        assert detail["baseSha"] is None
        events = client.get(f"/api/runs/{detail['runId']}/events").json()
        assert events[-1]["payload"] == {"error": "step_failed", "failed_step": 1}
        assert "PRIVATE_VALUE" not in json.dumps(events)

    denied_settings = _settings(tmp_path / "denied", approved).model_copy(
        update={"allowed_local_repository_roots": ()}
    )
    denied = build_container(denied_settings)
    with TestClient(create_app(denied)) as client:
        response = client.post(
            "/api/local-reviews",
            json={
                "repositoryPath": str(repository),
                "baseRef": "main",
                "headRef": "feature/retry",
            },
        )
        assert response.status_code == 422
        assert denied.event_store.read_all() == []


def test_local_review_deduplicates_resolved_commits_not_movable_ref_names(
    tmp_path: Path,
) -> None:
    approved, repository, _base_sha, head_sha, docs_sha = _repository_fixture(tmp_path)
    container = build_container(_settings(tmp_path, approved))
    with TestClient(create_app(container)) as client:
        first = _submit(client, repository, "main", "feature/retry")
        assert first["headSha"] == head_sha

        _git(repository, "branch", "-f", "feature/retry", "docs-only")
        second = _submit(client, repository, "main", "feature/retry")
        assert second["runId"] != first["runId"]
        assert second["headSha"] == docs_sha


def test_local_review_cli_initiates_and_persists_exact_run(tmp_path: Path, capsys) -> None:
    approved, repository, base_sha, head_sha, _docs_sha = _repository_fixture(tmp_path)
    settings = _settings(tmp_path, approved)
    exit_code = local_cli_main(
        [
            "--repository-path",
            str(repository),
            "--base-ref",
            "main",
            "--head-ref",
            "feature/retry",
        ],
        settings_factory=lambda: settings,
    )
    output = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert output["status"] == "completed"
    assert output["base_sha"] == base_sha
    assert output["head_sha"] == head_sha
    assert output["behavior_count"] == 1
    # Headless verification summary: the local repository is not on an approved profile,
    # so every check is policy-denied and no gate reads as satisfied.
    verification = output["verification"]
    assert verification["state"] == "available" and verification["mode"] == "shadow"
    assert verification["authority"] == "evidence_only"
    assert set(verification["check_status_counts"]) == {"policy_denied"}
    assert set(verification["selected_gate_decisions"].values()) == {"policy_denied"}
    assert len(verification["decision_digest"]) == 64
    assert "verification_text" not in output
    with PrReviewArtifactStore(migrated_path(tmp_path / "local-review.sqlite")) as artifacts:
        assert artifacts.load_behavior_comparison(output["run_id"]) is not None


def test_local_review_cli_prints_deterministic_verification_text_without_a_renderer(
    tmp_path: Path, capsys
) -> None:
    approved, repository, _base_sha, _head_sha, _docs_sha = _repository_fixture(tmp_path)
    settings = _settings(tmp_path, approved).model_copy(
        update={"graphical_drakon_enabled": False}
    )
    exit_code = local_cli_main(
        [
            "--repository-path",
            str(repository),
            "--base-ref",
            "main",
            "--head-ref",
            "feature/retry",
            "--verification-text",
        ],
        settings_factory=lambda: settings,
    )
    captured = capsys.readouterr().out
    first_line, _, text = captured.partition("\n")
    summary = json.loads(first_line)
    assert exit_code == 0 and summary["status"] == "completed"
    assert text.startswith("[ ] DRAKON behavior ") or "DRAKON" in text
    assert "format=drakon_verification_text_v1" in text
    assert "policy_denied" in text
    assert str(tmp_path) not in text
    # The API serves byte-identical text for the same run, graphics enabled or not.
    container = build_container(settings.model_copy(update={"graphical_drakon_enabled": True}))
    with TestClient(create_app(container)) as client:
        served = client.get(f"/api/runs/{summary['run_id']}/verification/text").json()
    assert "".join(p["content"] for p in served["textProjections"]) == text
    assert served["decisionDigest"] == summary["verification"]["decision_digest"]
