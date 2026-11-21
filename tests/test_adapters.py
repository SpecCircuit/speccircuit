from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from anthropic._base_client import FinalRequestOptions

from speccircuit_adapters import (
    BitbucketError,
    BitbucketProvider,
    DocsProvider,
    FoundryProvider,
    GitHubError,
    GitHubProvider,
    IssueTracker,
    LocalGitError,
    LocalGitRepository,
    MarkdownKnowledgeStore,
    N8nOrchestrator,
    NotificationSink,
    azure_cli_token_provider,
)
from speccircuit_core.events import Recorder, SQLiteEventStore
from speccircuit_core.models import (
    KnowledgeNote,
    LLMContent,
    LLMMessage,
    LLMRequest,
    Notification,
    OperationContext,
    PRMetadata,
    ToolDefinition,
)
from speccircuit_core.ports import (
    KnowledgeStore,
    LlmProvider,
    RepositoryComparison,
    VcsProvider,
)
from support.db import migrated_url

_SECRET = "credential-do-not-event"
_PROMPT = "private prompt do-not-event"
_SOURCE = "source secret do-not-event"
_BITBUCKET_HEAD_SHA = "a" * 40
_BITBUCKET_BASE_SHA = "b" * 40
_BITBUCKET_MERGE_BASE_SHA = "c" * 40


@pytest.fixture
def recorded(tmp_path: Path):
    store = SQLiteEventStore(migrated_url(tmp_path / 'events.db'))
    recorder = Recorder(store, "run-adapter", "test-adapter")
    try:
        yield store, recorder
    finally:
        store.close()


def _serialized_events(store: SQLiteEventStore) -> str:
    return json.dumps([event.model_dump(mode="json") for event in store.read("run-adapter")])


def _event_types(store: SQLiteEventStore) -> list[str]:
    return [event.type for event in store.read("run-adapter")]


def test_bitbucket_contract_validation_pagination_and_events(recorded) -> None:
    store, recorder = recorded
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert store.read("run-adapter")[-1].type == "data_egress"
        requests.append(request)
        path = request.url.path
        if path.endswith("/pull-requests/7"):
            return httpx.Response(
                200,
                json={
                    "id": 7,
                    "title": "Review me",
                    "description": "PR description",
                    "author": {"user": {"displayName": "Ada"}},
                    "fromRef": {
                        "displayId": "feature",
                        "latestCommit": _BITBUCKET_HEAD_SHA,
                    },
                    "toRef": {
                        "id": "refs/heads/main",
                        "latestCommit": _BITBUCKET_BASE_SHA,
                    },
                },
            )
        if path.endswith(
            f"/repos/repo/commits/{_BITBUCKET_BASE_SHA}/merge-base"
        ):
            assert dict(request.url.params) == {
                "otherCommitId": _BITBUCKET_HEAD_SHA
            }
            return httpx.Response(200, json={"id": _BITBUCKET_MERGE_BASE_SHA})
        if path.endswith("/pull-requests/7/diff"):
            assert dict(request.url.params) == {
                "sinceId": _BITBUCKET_MERGE_BASE_SHA,
                "untilId": _BITBUCKET_HEAD_SHA,
            }
            return httpx.Response(200, text="diff --git a/a.py b/a.py\n")
        if path.endswith("/repos/repo/changes"):
            expected_params = {
                "since": _BITBUCKET_MERGE_BASE_SHA,
                "until": _BITBUCKET_HEAD_SHA,
            }
            if request.url.params.get("start") == "2":
                expected_params["start"] = "2"
            assert dict(request.url.params) == expected_params
            if request.url.params.get("start") == "2":
                return httpx.Response(
                    200,
                    json={
                        "values": [{"type": "MOVE", "path": "new.py", "srcPath": "old.py"}],
                        "isLastPage": True,
                    },
                )
            return httpx.Response(
                200,
                json={
                    "values": [{"type": "MODIFY", "path": {"toString": "a.py"}}],
                    "isLastPage": False,
                    "nextPageStart": 2,
                },
            )
        if path.endswith("/files"):
            assert request.url.params["at"] == _BITBUCKET_HEAD_SHA
            if request.url.params.get("start") == "3":
                return httpx.Response(
                    200,
                    json={
                        "values": [{"components": ["nested", "b.py"]}, "a.py"],
                        "isLastPage": True,
                    },
                )
            return httpx.Response(
                200,
                json={
                    "values": ["z.py", {"toString": "a.py"}, {"path": "nested/b.py"}],
                    "isLastPage": False,
                    "nextPageStart": 3,
                },
            )
        if path.endswith("/raw/a.py"):
            assert request.url.params["at"] == _BITBUCKET_HEAD_SHA
            return httpx.Response(200, text=_SOURCE)
        return httpx.Response(404)

    client = httpx.Client(
        transport=httpx.MockTransport(handler),
        headers={"Authorization": f"Bearer {_SECRET}"},
    )
    provider = BitbucketProvider(
        base_url="https://stash.example.test/bitbucket",
        token=_SECRET,
        recorder=recorder,
        client=client,
    )
    assert isinstance(provider, VcsProvider)
    context = OperationContext(run_id="run-adapter", actor="test")
    url = "https://stash.example.test/bitbucket/projects/PROJ/repos/repo/pull-requests/7"

    metadata = provider.get_pull_request(url, context)
    diff = provider.get_diff(
        metadata,
        context,
        base_revision=metadata.target_revision,
        head_revision=metadata.source_revision,
    )
    repository_files = provider.list_repository_files(metadata, context)
    source = provider.get_file(metadata, "a.py", context)

    assert metadata.repository == "PROJ/repo"
    assert metadata.author == "Ada"
    assert metadata.source_branch == "feature"
    assert metadata.target_branch == "main"
    assert metadata.source_revision == _BITBUCKET_HEAD_SHA
    assert metadata.target_revision == _BITBUCKET_BASE_SHA
    assert diff.base_revision == _BITBUCKET_MERGE_BASE_SHA
    assert diff.head_revision == _BITBUCKET_HEAD_SHA
    assert [file.path for file in diff.diff.files] == ["a.py", "new.py"]
    assert diff.diff.files[1].old_path == "old.py"
    assert repository_files == ("a.py", "nested/b.py", "z.py")
    assert source.content == _SOURCE
    assert [request.url.path for request in requests] == [
        "/bitbucket/rest/api/1.0/projects/PROJ/repos/repo/pull-requests/7",
        (
            "/bitbucket/rest/api/1.0/projects/PROJ/repos/repo/commits/"
            f"{_BITBUCKET_BASE_SHA}/merge-base"
        ),
        "/bitbucket/rest/api/1.0/projects/PROJ/repos/repo/pull-requests/7/diff",
        "/bitbucket/rest/api/1.0/projects/PROJ/repos/repo/changes",
        "/bitbucket/rest/api/1.0/projects/PROJ/repos/repo/changes",
        "/bitbucket/rest/api/1.0/projects/PROJ/repos/repo/files",
        "/bitbucket/rest/api/1.0/projects/PROJ/repos/repo/files",
        "/bitbucket/rest/api/1.0/projects/PROJ/repos/repo/raw/a.py",
    ]
    types = _event_types(store)
    assert types.count("adapter_call_started") == 4
    assert types.count("adapter_call_completed") == 4
    assert types.count("data_egress") == len(requests)
    list_events = [
        event.type
        for event in store.read("run-adapter")
        if event.payload.get("operation") == "list_repository_files"
    ]
    assert list_events == [
        "adapter_call_started",
        "data_egress",
        "data_egress",
        "adapter_call_completed",
    ]
    first_egress = types.index("data_egress")
    assert first_egress < types.index("adapter_call_completed")
    events = store.read("run-adapter")
    assert all(
        event.payload.get("destination_host") == "stash.example.test"
        for event in events
        if "destination_host" in event.payload
    )
    serialized = _serialized_events(store)
    assert _SECRET not in serialized
    assert _SOURCE not in serialized
    client.close()


def test_bitbucket_explicit_revision_controls_every_repository_read(recorded) -> None:
    _, recorder = recorded
    requests: list[httpx.Request] = []
    explicit_revision = "c" * 64

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/files"):
            return httpx.Response(
                200, json={"values": ["a.py"], "isLastPage": True}
            )
        return httpx.Response(200, text="explicit source")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = BitbucketProvider(
        base_url="https://stash.example.test/bitbucket",
        recorder=recorder,
        client=client,
    )
    metadata = PRMetadata(
        url="https://stash.example.test/bitbucket/projects/PROJ/repos/repo/pull-requests/7",
        repository="PROJ/repo",
        pull_request_id="7",
        title="Explicit revision",
        author="tester",
        source_branch="feature",
        target_branch="main",
        source_revision=_BITBUCKET_HEAD_SHA,
    )
    context = OperationContext(run_id="run-adapter", actor="test")

    assert provider.list_repository_files(
        metadata, context, revision=explicit_revision
    ) == ("a.py",)
    source = provider.get_file(
        metadata, "a.py", context, revision=explicit_revision
    )

    assert source.content == "explicit source"
    assert source.revision == explicit_revision
    assert [request.url.params["at"] for request in requests] == [
        explicit_revision,
        explicit_revision,
    ]
    client.close()


def test_bitbucket_rejects_invalid_explicit_revisions_before_request(recorded) -> None:
    store, recorder = recorded
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(500)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = BitbucketProvider(
        base_url="https://stash.example.test/bitbucket",
        recorder=recorder,
        client=client,
    )
    metadata = PRMetadata(
        url="https://stash.example.test/bitbucket/projects/PROJ/repos/repo/pull-requests/7",
        repository="PROJ/repo",
        pull_request_id="7",
        title="Invalid revision",
        author="tester",
        source_branch="feature",
        target_branch="main",
        source_revision=_BITBUCKET_HEAD_SHA,
    )
    context = OperationContext(run_id="run-adapter", actor="test")

    for revision in ("main", "A" * 40, "a" * 39, "a" * 41, "g" * 40, ""):
        with pytest.raises(BitbucketError, match="lowercase full"):
            provider.list_repository_files(metadata, context, revision=revision)
        with pytest.raises(BitbucketError, match="lowercase full"):
            provider.get_file(metadata, "a.py", context, revision=revision)
        with pytest.raises(BitbucketError, match="revision"):
            provider.get_diff(
                metadata,
                context,
                base_revision=revision,
                head_revision=_BITBUCKET_HEAD_SHA,
            )
        with pytest.raises(BitbucketError, match="revision"):
            provider.get_diff(
                metadata,
                context,
                base_revision=_BITBUCKET_BASE_SHA,
                head_revision=revision,
            )

    with pytest.raises(BitbucketError, match="required together"):
        provider.get_diff(
            metadata, context, base_revision=_BITBUCKET_BASE_SHA
        )
    with pytest.raises(BitbucketError, match="required"):
        provider.get_diff(metadata, context)

    assert not called
    assert "data_egress" not in _event_types(store)
    client.close()


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (httpx.Response(404), "HTTP 404"),
        (httpx.Response(200, text="not-json"), "invalid JSON"),
        (httpx.Response(200, json={}), "valid full SHA"),
        (httpx.Response(200, json={"id": "short"}), "valid full SHA"),
        (
            httpx.Response(200, json={"id": _BITBUCKET_HEAD_SHA}),
            "equals the head",
        ),
    ],
)
def test_bitbucket_merge_base_lookup_fails_before_diff_requests(
    recorded, response, message
) -> None:
    _, recorder = recorded
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return response

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = BitbucketProvider(
        base_url="https://stash.example.test/bitbucket",
        recorder=recorder,
        client=client,
    )

    with pytest.raises(BitbucketError, match=message):
        provider.get_diff(
            PRMetadata(
                url=(
                    "https://stash.example.test/bitbucket/projects/PROJ/repos/repo/"
                    "pull-requests/7"
                ),
                repository="PROJ/repo",
                pull_request_id="7",
                title="Merge base failure",
                author="tester",
                source_branch="feature",
                target_branch="main",
                source_revision=_BITBUCKET_HEAD_SHA,
                target_revision=_BITBUCKET_BASE_SHA,
            ),
            OperationContext(run_id="run-adapter", actor="test"),
        )

    assert len(requests) == 1
    assert requests[0].url.path.endswith(
        f"/repos/repo/commits/{_BITBUCKET_BASE_SHA}/merge-base"
    )
    assert dict(requests[0].url.params) == {"otherCommitId": _BITBUCKET_HEAD_SHA}
    client.close()


def test_bitbucket_pagination_terminates_on_null_next_page_start(recorded) -> None:
    """Stash sends isLastPage:false with nextPageStart:null on a final short page."""

    store, recorder = recorded

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        second_page = request.url.params.get("start") == "1"
        if path.endswith(
            f"/repos/repo/commits/{_BITBUCKET_BASE_SHA}/merge-base"
        ):
            assert dict(request.url.params) == {
                "otherCommitId": _BITBUCKET_HEAD_SHA
            }
            return httpx.Response(200, json={"id": _BITBUCKET_BASE_SHA})
        if path.endswith("/pull-requests/7/diff"):
            assert request.url.params["sinceId"] == _BITBUCKET_BASE_SHA
            assert request.url.params["untilId"] == _BITBUCKET_HEAD_SHA
            return httpx.Response(200, text="diff --git a/a.py b/a.py\n")
        if path.endswith("/repos/repo/changes"):
            assert request.url.params["since"] == _BITBUCKET_BASE_SHA
            assert request.url.params["until"] == _BITBUCKET_HEAD_SHA
            value = "chg-last.py" if second_page else "chg-first.py"
            return httpx.Response(
                200,
                json={
                    "values": [{"type": "MODIFY", "path": value}],
                    "isLastPage": False,
                    "nextPageStart": None if second_page else 1,
                },
            )
        if path.endswith("/files"):
            value = "last.py" if second_page else "first.py"
            return httpx.Response(
                200,
                json={
                    "values": [value],
                    "isLastPage": False,
                    "nextPageStart": None if second_page else 1,
                },
            )
        if path.endswith("/raw/a.py"):
            text = "line2" if second_page else "line1"
            return httpx.Response(
                200,
                json={
                    "lines": [{"text": text}],
                    "isLastPage": False,
                    "nextPageStart": None if second_page else 1,
                },
            )
        return httpx.Response(404)

    client = httpx.Client(
        transport=httpx.MockTransport(handler),
        headers={"Authorization": f"Bearer {_SECRET}"},
    )
    provider = BitbucketProvider(
        base_url="https://stash.example.test/bitbucket",
        token=_SECRET,
        recorder=recorder,
        client=client,
    )
    context = OperationContext(run_id="run-adapter", actor="test")
    metadata = PRMetadata(
        url="https://stash.example.test/bitbucket/projects/PROJ/repos/repo/pull-requests/7",
        repository="PROJ/repo",
        pull_request_id="7",
        title="Large PR",
        author="tester",
        source_branch="feature",
        target_branch="main",
        source_revision=_BITBUCKET_HEAD_SHA,
        target_revision=_BITBUCKET_BASE_SHA,
    )

    diff = provider.get_diff(metadata, context)
    repository_files = provider.list_repository_files(metadata, context)
    source = provider.get_file(metadata, "a.py", context)

    assert [file.path for file in diff.diff.files] == ["chg-first.py", "chg-last.py"]
    assert repository_files == ("first.py", "last.py")
    assert source.content == "line1\nline2\n"
    assert "adapter_call_failed" not in _event_types(store)
    client.close()


def test_bitbucket_changed_files_fail_closed_on_invalid_entries(recorded) -> None:
    _, recorder = recorded

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/merge-base"):
            return httpx.Response(200, json={"id": _BITBUCKET_BASE_SHA})
        if request.url.path.endswith("/diff"):
            return httpx.Response(200, text="diff --git a/a.py b/a.py\n")
        return httpx.Response(
            200,
            json={"values": [{"type": "MODIFY", "path": "a.py"}, "bad"]},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = BitbucketProvider(
        base_url="https://stash.example.test/bitbucket",
        recorder=recorder,
        client=client,
    )
    metadata = PRMetadata(
        url="https://stash.example.test/bitbucket/projects/PROJ/repos/repo/pull-requests/7",
        repository="PROJ/repo",
        pull_request_id="7",
        title="Invalid changes",
        author="tester",
        source_branch="feature",
        target_branch="main",
        source_revision=_BITBUCKET_HEAD_SHA,
        target_revision=_BITBUCKET_BASE_SHA,
    )

    with pytest.raises(BitbucketError, match="valid values list"):
        provider.get_diff(
            metadata, OperationContext(run_id="run-adapter", actor="test")
        )
    client.close()


def test_bitbucket_rejects_unsafe_repository_file_response_path(recorded) -> None:
    store, recorder = recorded

    def handler(request: httpx.Request) -> httpx.Response:
        assert store.read("run-adapter")[-1].type == "data_egress"
        assert request.url.params["at"] == _BITBUCKET_HEAD_SHA
        return httpx.Response(
            200,
            json={"values": ["safe.py", "../private"], "isLastPage": True},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = BitbucketProvider(
        base_url="https://stash.example.test/bitbucket",
        recorder=recorder,
        client=client,
    )
    metadata = PRMetadata(
        url="https://stash.example.test/bitbucket/projects/PROJ/repos/repo/pull-requests/7",
        repository="PROJ/repo",
        pull_request_id="7",
        title="Unsafe response",
        author="tester",
        source_branch="feature",
        target_branch="main",
        source_revision=_BITBUCKET_HEAD_SHA,
    )

    with pytest.raises(BitbucketError, match="unsafe path"):
        provider.list_repository_files(
            metadata, OperationContext(run_id="run-adapter", actor="test")
        )

    assert _event_types(store) == [
        "adapter_call_started",
        "data_egress",
        "adapter_call_failed",
    ]
    serialized = _serialized_events(store)
    assert _SECRET not in serialized
    assert "../private" not in serialized
    client.close()


def test_bitbucket_rejects_malformed_metadata_revisions(recorded) -> None:
    _, recorder = recorded

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": 7,
                "fromRef": {"displayId": "feature", "latestCommit": "abc123"},
                "toRef": {
                    "displayId": "main",
                    "latestCommit": _BITBUCKET_BASE_SHA,
                },
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = BitbucketProvider(
        base_url="https://stash.example.test/bitbucket",
        recorder=recorder,
        client=client,
    )

    with pytest.raises(BitbucketError, match="source revision"):
        provider.get_pull_request(
            "https://stash.example.test/bitbucket/projects/PROJ/repos/repo/pull-requests/7",
            OperationContext(run_id="run-adapter", actor="test"),
        )
    client.close()


def test_bitbucket_rejects_other_hosts_and_unsafe_paths_without_egress(recorded) -> None:
    store, recorder = recorded
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(500)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = BitbucketProvider(
        base_url="https://stash.example.test/bitbucket",
        recorder=recorder,
        client=client,
    )
    context = OperationContext(run_id="run-adapter", actor="test")

    for url in (
        "https://evil.test/bitbucket/projects/P/repos/R/pull-requests/1",
        "https://stash.example.test/bitbucket/projects/P/repos/R/pull-requests/../1",
        "https://stash.example.test/projects/P/repos/R/pull-requests/1",
    ):
        with pytest.raises(ValueError):
            provider.get_pull_request(url, context)

    assert not called
    assert "data_egress" not in _event_types(store)
    failed = [event for event in store.read("run-adapter") if event.type == "adapter_call_failed"]
    assert len(failed) == 3
    assert all(event.payload["exception_type"] == "ValueError" for event in failed)
    client.close()


_GITHUB_PR_URL = "https://github.com/acme/widgets/pull/7"


def _github_metadata(
    url: str = _GITHUB_PR_URL,
    revision: str | None = "a" * 40,
    target_revision: str | None = "c" * 40,
) -> PRMetadata:
    return PRMetadata(
        url=url,
        repository="acme/widgets",
        pull_request_id="7",
        title="Review me",
        author="ada",
        source_branch="feature",
        target_branch="main",
        source_revision=revision,
        target_revision=target_revision,
    )


def _github_client(handler) -> httpx.Client:
    return httpx.Client(
        transport=httpx.MockTransport(handler),
        headers={"Authorization": f"Bearer {_SECRET}"},
    )


def test_github_contract_validation_exact_comparison_and_events(recorded) -> None:
    store, recorder = recorded
    requests: list[httpx.Request] = []
    head_sha = "a" * 40
    blob_sha = "b" * 40
    base_sha = "c" * 40
    merge_base_sha = "d" * 40

    def handler(request: httpx.Request) -> httpx.Response:
        assert store.read("run-adapter")[-1].type == "data_egress"
        assert request.headers["X-GitHub-Api-Version"] == "2022-11-28"
        requests.append(request)
        path = request.url.path
        if path == "/repos/acme/widgets/pulls/7":
            assert "diff" not in request.headers.get("Accept", "")
            return httpx.Response(
                200,
                json={
                    "number": 7,
                    "title": "Review me",
                    "body": "PR description",
                    "user": {"login": "ada"},
                    "head": {"ref": "feature", "sha": head_sha},
                    "base": {"ref": "refs/heads/main", "sha": base_sha},
                },
            )
        if path == f"/repos/acme/widgets/compare/{base_sha}...{head_sha}":
            if "diff" in request.headers.get("Accept", ""):
                return httpx.Response(
                    200,
                    text="diff --git a/a.py b/a.py\n",
                    headers={"content-type": "text/plain"},
                )
            files = [
                {"filename": f"pad{index}.py", "status": "modified"}
                for index in range(99)
            ] + [
                {"filename": "a.py", "status": "modified"},
                {
                    "filename": "new.py",
                    "status": "renamed",
                    "previous_filename": "old.py",
                },
                {"filename": "gone.py", "status": "removed"},
            ]
            return httpx.Response(
                200,
                json={
                    "base_commit": {"sha": base_sha},
                    "merge_base_commit": {"sha": merge_base_sha},
                    "status": "diverged",
                    "commits": [{"sha": head_sha}],
                    "files": files,
                },
            )
        if path == f"/repos/acme/widgets/git/trees/{head_sha}":
            assert request.url.params["recursive"] == "1"
            return httpx.Response(
                200,
                json={
                    "truncated": False,
                    "tree": [
                        {"path": "z.py", "type": "blob"},
                        {"path": "a.py", "type": "blob"},
                        {"path": "nested", "type": "tree"},
                        {"path": "nested/b.py", "type": "blob"},
                    ],
                },
            )
        if path == "/repos/acme/widgets/contents/a.py":
            assert request.url.params["ref"] == head_sha
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "encoding": "base64",
                    "sha": blob_sha,
                    "content": base64.b64encode(_SOURCE.encode()).decode(),
                },
            )
        return httpx.Response(404)

    client = _github_client(handler)
    provider = GitHubProvider(recorder=recorder, token=_SECRET, client=client)
    assert isinstance(provider, VcsProvider)
    context = OperationContext(run_id="run-adapter", actor="test")

    metadata = provider.get_pull_request(_GITHUB_PR_URL, context)
    diff = provider.get_diff(metadata, context)
    repository_files = provider.list_repository_files(metadata, context)
    source = provider.get_file(metadata, "a.py", context)

    assert metadata.repository == "acme/widgets"
    assert metadata.pull_request_id == "7"
    assert metadata.author == "ada"
    assert metadata.source_branch == "feature"
    assert metadata.target_branch == "main"
    assert metadata.description == "PR description"
    assert metadata.source_revision == head_sha
    assert diff.base_revision == merge_base_sha
    assert diff.head_revision == head_sha
    assert diff.diff.text == "diff --git a/a.py b/a.py\n"
    assert [file.path for file in diff.diff.files[-2:]] == ["new.py", "gone.py"]
    assert diff.diff.files[-2].status == "renamed"
    assert diff.diff.files[-2].old_path == "old.py"
    assert diff.diff.files[-1].status == "deleted"
    # Trees are excluded; only blobs are reviewable source.
    assert repository_files == ("a.py", "nested/b.py", "z.py")
    assert source.content == _SOURCE
    assert source.revision == head_sha

    # Every read goes to api.github.com, never to the web host.
    assert {request.url.host for request in requests} == {"api.github.com"}
    assert [request.url.path for request in requests] == [
        "/repos/acme/widgets/pulls/7",
        f"/repos/acme/widgets/compare/{base_sha}...{head_sha}",
        f"/repos/acme/widgets/compare/{base_sha}...{head_sha}",
        f"/repos/acme/widgets/git/trees/{head_sha}",
        "/repos/acme/widgets/contents/a.py",
    ]
    types = _event_types(store)
    assert types.count("adapter_call_started") == 4
    assert types.count("adapter_call_completed") == 4
    assert types.count("data_egress") == len(requests)
    assert "adapter_call_failed" not in types
    assert types.index("data_egress") < types.index("adapter_call_completed")
    assert all(
        event.payload.get("destination_host") == "api.github.com"
        for event in store.read("run-adapter")
        if "destination_host" in event.payload
    )
    serialized = _serialized_events(store)
    assert _SECRET not in serialized
    assert _SOURCE not in serialized
    client.close()


@pytest.mark.parametrize(
    ("update", "message"),
    [
        ({"base_commit": {"sha": "e" * 40}}, "base commit"),
        ({"merge_base_commit": {"sha": "short"}}, "merge base commit"),
        ({"commits": [{"sha": "e" * 40}]}, "head commit"),
        ({"total_files": 2}, "incomplete"),
        ({"files": [{"filename": "a.py"}, "bad"]}, "valid files list"),
    ],
)
def test_github_compare_validation_fails_closed(recorded, update, message) -> None:
    _, recorder = recorded
    base = "c" * 40
    head = "a" * 40
    paths: list[str] = []
    payload = {
        "base_commit": {"sha": base},
        "merge_base_commit": {"sha": "d" * 40},
        "status": "diverged",
        "commits": [{"sha": head}],
        "total_files": 1,
        "files": [{"filename": "a.py", "status": "modified"}],
    }
    payload.update(update)

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if "diff" in request.headers.get("Accept", ""):
            return httpx.Response(
                200, text="diff", headers={"content-type": "text/plain"}
            )
        return httpx.Response(200, json=payload)

    client = _github_client(handler)
    provider = GitHubProvider(recorder=recorder, client=client)
    with pytest.raises(GitHubError, match=message):
        provider.get_diff(
            _github_metadata(),
            OperationContext(run_id="run-adapter", actor="test"),
            base_revision=base,
            head_revision=head,
        )

    expected = f"/repos/acme/widgets/compare/{base}...{head}"
    if message == "incomplete":
        # An incomplete compare list may fall back to the PR files endpoint only once
        # the live PR pins the same revisions; this payload cannot, so it fails closed.
        assert paths == [expected, expected, "/repos/acme/widgets/pulls/7"]
    else:
        assert paths == [expected, expected]
    assert not any(path.endswith("/pulls/7/files") for path in paths)
    client.close()


@pytest.mark.parametrize(
    ("status", "merge_base", "message"),
    [
        ("behind", "a" * 40, "behind"),
        ("identical", "c" * 40, "identical"),
        ("diverged", "a" * 40, "effective base equals"),
    ],
)
def test_github_rejects_comparisons_without_a_distinct_effective_base(
    recorded, status, merge_base, message
) -> None:
    _, recorder = recorded
    base = "c" * 40
    head = "a" * 40

    def handler(request: httpx.Request) -> httpx.Response:
        if "diff" in request.headers.get("Accept", ""):
            return httpx.Response(
                200, text="diff", headers={"content-type": "text/plain"}
            )
        return httpx.Response(
            200,
            json={
                "base_commit": {"sha": base},
                "merge_base_commit": {"sha": merge_base},
                "status": status,
                "commits": [{"sha": head}],
                "files": [{"filename": "a.py", "status": "modified"}],
            },
        )

    client = _github_client(handler)
    provider = GitHubProvider(recorder=recorder, client=client)
    with pytest.raises(GitHubError, match=message):
        provider.get_diff(
            _github_metadata(),
            OperationContext(run_id="run-adapter", actor="test"),
            base_revision=base,
            head_revision=head,
        )
    client.close()


def test_github_refuses_a_potentially_capped_compare_file_list(recorded) -> None:
    _, recorder = recorded
    base = "c" * 40
    head = "a" * 40

    def handler(request: httpx.Request) -> httpx.Response:
        if "diff" in request.headers.get("Accept", ""):
            return httpx.Response(
                200, text="diff", headers={"content-type": "text/plain"}
            )
        return httpx.Response(
            200,
            json={
                "base_commit": {"sha": base},
                "merge_base_commit": {"sha": base},
                "status": "ahead",
                "commits": [{"sha": head}],
                "files": [
                    {"filename": f"file-{index}.py", "status": "modified"}
                    for index in range(300)
                ],
            },
        )

    client = _github_client(handler)
    provider = GitHubProvider(recorder=recorder, client=client)
    with pytest.raises(GitHubError, match="incomplete"):
        provider.get_diff(
            _github_metadata(),
            OperationContext(run_id="run-adapter", actor="test"),
            base_revision=base,
            head_revision=head,
        )
    client.close()


def test_github_explicit_revision_controls_tree_contents_and_source_metadata(recorded) -> None:
    _, recorder = recorded
    requests: list[httpx.Request] = []
    explicit_revision = "d" * 64

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith(f"/git/trees/{explicit_revision}"):
            return httpx.Response(
                200,
                json={
                    "truncated": False,
                    "tree": [{"path": "a.py", "type": "blob"}],
                },
            )
        return httpx.Response(
            200,
            json={
                "type": "file",
                "encoding": "base64",
                "sha": "e" * 40,
                "content": base64.b64encode(b"explicit source").decode(),
            },
        )

    client = _github_client(handler)
    provider = GitHubProvider(recorder=recorder, client=client)
    context = OperationContext(run_id="run-adapter", actor="test")

    assert provider.list_repository_files(
        _github_metadata(), context, revision=explicit_revision
    ) == ("a.py",)
    source = provider.get_file(
        _github_metadata(), "a.py", context, revision=explicit_revision
    )

    assert source.content == "explicit source"
    assert source.revision == explicit_revision
    assert requests[0].url.path.endswith(f"/git/trees/{explicit_revision}")
    assert requests[1].url.params["ref"] == explicit_revision
    client.close()


def test_github_enterprise_server_reads_through_the_api_v3_prefix(recorded) -> None:
    _, recorder = recorded
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "number": 7,
                "title": "Enterprise",
                "user": {"login": "ada"},
                "head": {"ref": "feature", "sha": "a" * 40},
                "base": {"ref": "main", "sha": "c" * 40},
            },
        )

    client = _github_client(handler)
    provider = GitHubProvider(
        base_url="https://ghe.example.test/github",
        recorder=recorder,
        token=_SECRET,
        client=client,
    )
    metadata = provider.get_pull_request(
        "https://ghe.example.test/github/acme/widgets/pull/7",
        OperationContext(run_id="run-adapter", actor="test"),
    )

    assert metadata.repository == "acme/widgets"
    assert requests[0].url.host == "ghe.example.test"
    assert requests[0].url.path == "/github/api/v3/repos/acme/widgets/pulls/7"
    client.close()


def test_github_rejects_malformed_metadata_revisions(recorded) -> None:
    _, recorder = recorded

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "number": 7,
                "head": {"ref": "feature", "sha": "abc123"},
                "base": {"ref": "main", "sha": "c" * 40},
            },
        )

    client = _github_client(handler)
    provider = GitHubProvider(recorder=recorder, client=client)

    with pytest.raises(GitHubError, match="source revision"):
        provider.get_pull_request(
            _GITHUB_PR_URL,
            OperationContext(run_id="run-adapter", actor="test"),
        )
    client.close()


def test_github_rejects_other_hosts_and_unsafe_paths_without_egress(recorded) -> None:
    store, recorder = recorded
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(500)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = GitHubProvider(recorder=recorder, client=client)
    context = OperationContext(run_id="run-adapter", actor="test")

    rejected = (
        # A different host entirely.
        "https://evil.test/acme/widgets/pull/7",
        # A look-alike that only shares the suffix.
        "https://github.com.evil.test/acme/widgets/pull/7",
        # Traversal, encoded traversal, and a non-numeric id.
        "https://github.com/acme/widgets/pull/../7",
        "https://github.com/acme/%2e%2e/widgets/pull/7",
        "https://github.com/acme/widgets/pull/seven",
        # Leading zeros would address one pull request under two URLs.
        "https://github.com/acme/widgets/pull/007",
        # An Enterprise-shaped path against the .com base URL.
        "https://github.com/github/acme/widgets/pull/7",
        # The tree/blob shape, not a pull request.
        "https://github.com/acme/widgets/blob/main/a.py",
    )
    for url in rejected:
        with pytest.raises(ValueError):
            provider.get_pull_request(url, context)

    assert not called
    assert "data_egress" not in _event_types(store)
    failed = [event for event in store.read("run-adapter") if event.type == "adapter_call_failed"]
    assert len(failed) == len(rejected)
    assert all(event.payload["exception_type"] == "ValueError" for event in failed)
    client.close()


def test_github_rejects_unsafe_tree_response_path(recorded) -> None:
    store, recorder = recorded

    def handler(request: httpx.Request) -> httpx.Response:
        assert store.read("run-adapter")[-1].type == "data_egress"
        return httpx.Response(
            200,
            json={
                "truncated": False,
                "tree": [
                    {"path": "safe.py", "type": "blob"},
                    {"path": "../private", "type": "blob"},
                ],
            },
        )

    client = _github_client(handler)
    provider = GitHubProvider(recorder=recorder, client=client)

    with pytest.raises(GitHubError, match="unsafe path"):
        provider.list_repository_files(
            _github_metadata(), OperationContext(run_id="run-adapter", actor="test")
        )

    assert _event_types(store) == ["adapter_call_started", "data_egress", "adapter_call_failed"]
    serialized = _serialized_events(store)
    assert _SECRET not in serialized
    assert "../private" not in serialized
    client.close()


def test_github_refuses_to_report_a_truncated_tree_as_the_repository(recorded) -> None:
    """A partial tree would silently understate the review's blast radius."""

    _, recorder = recorded

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"truncated": True, "tree": [{"path": "a.py", "type": "blob"}]},
        )

    client = _github_client(handler)
    provider = GitHubProvider(recorder=recorder, client=client)

    with pytest.raises(GitHubError, match="incomplete"):
        provider.list_repository_files(
            _github_metadata(), OperationContext(run_id="run-adapter", actor="test")
        )
    client.close()


def test_github_reads_an_oversized_file_through_the_blob_endpoint(recorded) -> None:
    """Past the contents endpoint's inline limit GitHub returns empty content."""

    store, recorder = recorded
    blob_sha = "d" * 40
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("/contents/big.py"):
            return httpx.Response(
                200,
                json={"type": "file", "encoding": "none", "content": "", "sha": blob_sha},
            )
        assert "raw" in request.headers["Accept"]
        return httpx.Response(200, text=_SOURCE, headers={"content-type": "text/plain"})

    client = _github_client(handler)
    provider = GitHubProvider(recorder=recorder, client=client)

    source = provider.get_file(
        _github_metadata(), "big.py", OperationContext(run_id="run-adapter", actor="test")
    )

    assert source.content == _SOURCE
    assert paths == [
        "/repos/acme/widgets/contents/big.py",
        f"/repos/acme/widgets/git/blobs/{blob_sha}",
    ]
    # Both requests are one logical port action, and neither leaks the source.
    assert _event_types(store) == [
        "adapter_call_started",
        "data_egress",
        "data_egress",
        "adapter_call_completed",
    ]
    assert _SOURCE not in _serialized_events(store)
    client.close()


def test_github_refuses_invalid_revisions_before_request(recorded) -> None:
    store, recorder = recorded
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={})

    client = _github_client(handler)
    provider = GitHubProvider(recorder=recorder, client=client)
    context = OperationContext(run_id="run-adapter", actor="test")

    for revision in ("..", "main", "A" * 40, "a" * 39, "a" * 41, "g" * 40, ""):
        with pytest.raises(GitHubError, match="lowercase full"):
            provider.list_repository_files(
                _github_metadata(), context, revision=revision
            )
        with pytest.raises(GitHubError, match="lowercase full"):
            provider.get_file(
                _github_metadata(), "a.py", context, revision=revision
            )
        with pytest.raises(GitHubError, match="revision"):
            provider.get_diff(
                _github_metadata(),
                context,
                base_revision=revision,
                head_revision="a" * 40,
            )
        with pytest.raises(GitHubError, match="revision"):
            provider.get_diff(
                _github_metadata(),
                context,
                base_revision="c" * 40,
                head_revision=revision,
            )

    for revision in ("main", None):
        with pytest.raises(GitHubError, match="source revision"):
            provider.list_repository_files(_github_metadata(revision=revision), context)

    with pytest.raises(GitHubError, match="required together"):
        provider.get_diff(_github_metadata(), context, base_revision="c" * 40)
    with pytest.raises(GitHubError, match="required"):
        provider.get_diff(
            _github_metadata(revision=None, target_revision=None), context
        )

    assert not called
    assert "data_egress" not in _event_types(store)
    client.close()


def test_github_sanitizes_failures_and_refuses_redirects(recorded) -> None:
    store, recorder = recorded

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/pulls/7"):
            return httpx.Response(
                302, headers={"location": "https://evil.test/leak"}, text=_SECRET
            )
        return httpx.Response(404, text=_SECRET)

    client = _github_client(handler)
    provider = GitHubProvider(recorder=recorder, client=client)
    context = OperationContext(run_id="run-adapter", actor="test")

    with pytest.raises(GitHubError, match="redirect") as redirected:
        provider.get_pull_request(_GITHUB_PR_URL, context)
    assert _SECRET not in str(redirected.value)

    with pytest.raises(GitHubError, match="HTTP 404") as failed:
        provider.get_file(_github_metadata(), "a.py", context)
    assert _SECRET not in str(failed.value)
    assert _SECRET not in _serialized_events(store)
    client.close()


def test_github_rejects_a_response_for_a_different_pull_request(recorded) -> None:
    _, recorder = recorded

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "number": 9,
                "title": "Someone else's",
                "user": {"login": "ada"},
                "head": {"ref": "feature", "sha": "a" * 40},
                "base": {"ref": "main", "sha": "c" * 40},
            },
        )

    client = _github_client(handler)
    provider = GitHubProvider(recorder=recorder, client=client)

    with pytest.raises(GitHubError, match="does not match the URL"):
        provider.get_pull_request(
            _GITHUB_PR_URL, OperationContext(run_id="run-adapter", actor="test")
        )
    client.close()


def test_github_requires_a_token_or_a_client(recorded) -> None:
    _, recorder = recorded

    with pytest.raises(ValueError, match="token is required"):
        GitHubProvider(recorder=recorder)
    with pytest.raises(ValueError, match="absolute HTTP"):
        GitHubProvider(base_url="github.com", recorder=recorder, token=_SECRET)
    with pytest.raises(ValueError, match="credentials"):
        GitHubProvider(
            base_url="https://user:pw@ghe.example.test", recorder=recorder, token=_SECRET
        )

class FakeMessages:
    def __init__(self) -> None:
        self.arguments: dict[str, object] | None = None

    def create(self, **kwargs: object) -> object:
        self.arguments = kwargs
        return SimpleNamespace(
            content=[
                SimpleNamespace(type="thinking", thinking="considering"),
                {"type": "text", "text": "answer"},
                {
                    "type": "tool_use",
                    "id": "tool-1",
                    "name": "read_file",
                    "input": {"path": "a.py"},
                },
            ],
            stop_reason="tool_use",
            usage=SimpleNamespace(
                input_tokens=17,
                output_tokens=9,
                cache_read_input_tokens=3,
                cache_creation_input_tokens=2,
            ),
        )


def test_foundry_rejects_blank_model_during_construction(recorded) -> None:
    _store, recorder = recorded
    with pytest.raises(ValueError, match="model must be a non-empty string"):
        FoundryProvider(
            base_url="https://foundry.example.test/anthropic/",
            model="   ",
            recorder=recorder,
            client=SimpleNamespace(messages=FakeMessages()),
        )


def test_foundry_maps_messages_tools_response_usage_and_safe_events(recorded) -> None:
    store, recorder = recorded
    messages = FakeMessages()
    provider = FoundryProvider(
        base_url="https://foundry.example.test/anthropic/",
        model="claude-test",
        api_key=_SECRET,
        recorder=recorder,
        client=SimpleNamespace(messages=messages),
    )
    assert isinstance(provider, LlmProvider)
    request = LLMRequest(
        system=_PROMPT,
        messages=(
            LLMMessage(role="user", content=(LLMContent(type="text", text="private body"),)),
            LLMMessage(
                role="assistant",
                content=(
                    LLMContent(
                        type="tool_result",
                        tool_use_id="prior-tool",
                        content="private result",
                    ),
                ),
            ),
        ),
        tools=(
            ToolDefinition(
                name="read_file",
                description="Read source",
                input_schema={"type": "object"},
            ),
        ),
    )
    turn = provider.complete(request, OperationContext(run_id="run-adapter", actor="test"))

    assert messages.arguments is not None
    assert messages.arguments["system"] == _PROMPT
    assert messages.arguments["model"] == "claude-test"
    assert messages.arguments["cache_control"] == {"type": "ephemeral", "ttl": "5m"}
    assert messages.arguments["tools"] == [
        {
            "name": "read_file",
            "description": "Read source",
            "input_schema": {"type": "object"},
        }
    ]
    assert [block.type for block in turn.content] == ["thinking", "text", "tool_use"]
    assert turn.content[2].tool_use is not None
    assert turn.content[2].tool_use.input == {"path": "a.py"}
    assert turn.usage.tokens_in == 17
    assert turn.usage.tokens_out == 9
    assert turn.usage.cache_read_tokens == 3
    assert turn.usage.cache_write_tokens == 2
    assert _event_types(store) == [
        "adapter_call_started",
        "data_egress",
        "adapter_call_completed",
    ]
    egress = store.read("run-adapter")[1]
    assert egress.payload["data_categories"] == [
        "conversation_messages",
        "llm_instructions",
        "tool_definitions",
    ]
    assert egress.payload["byte_count"] > 0
    assert len(egress.payload["content_hash"]) == 64
    serialized = _serialized_events(store)
    assert _SECRET not in serialized
    assert _PROMPT not in serialized
    assert "private body" not in serialized
    assert "private result" not in serialized


def test_foundry_sends_the_requested_temperature(recorded) -> None:
    _store, recorder = recorded
    messages = FakeMessages()
    provider = FoundryProvider(
        base_url="https://foundry.example.test/anthropic/",
        model="claude-test",
        api_key=_SECRET,
        recorder=recorder,
        client=SimpleNamespace(messages=messages),
    )
    request = LLMRequest(
        system=_PROMPT,
        messages=(
            LLMMessage(role="user", content=(LLMContent(type="text", text="body"),)),
        ),
        temperature=0.7,
    )

    provider.complete(request, OperationContext(run_id="run-adapter", actor="test"))

    assert messages.arguments is not None
    assert messages.arguments["temperature"] == 0.7


def test_foundry_round_trips_thinking_signature_and_drops_unsigned(recorded) -> None:
    store, recorder = recorded

    class SignedThinkingMessages:
        def __init__(self) -> None:
            self.arguments: dict[str, object] | None = None

        def create(self, **kwargs: object) -> object:
            self.arguments = kwargs
            return SimpleNamespace(
                content=[
                    SimpleNamespace(type="thinking", thinking="deliberating", signature="sig-abc"),
                    {"type": "text", "text": "done"},
                ],
                stop_reason="end_turn",
                usage=SimpleNamespace(input_tokens=5, output_tokens=2),
            )

    messages = SignedThinkingMessages()
    provider = FoundryProvider(
        base_url="https://foundry.example.test/anthropic/",
        model="claude-test",
        api_key=_SECRET,
        recorder=recorder,
        client=SimpleNamespace(messages=messages),
    )
    context = OperationContext(run_id="run-adapter", actor="test")

    # The provider's signed thinking block must parse its signature through.
    turn = provider.complete(
        LLMRequest(system="safe", messages=()), context
    )
    thinking = next(block for block in turn.content if block.type == "thinking")
    assert thinking.signature == "sig-abc"

    # Replaying that signed block must send the signature back verbatim; an unsigned
    # thinking block in the same history must be dropped rather than 400 the request.
    provider.complete(
        LLMRequest(
            system="safe",
            messages=(
                LLMMessage(
                    role="assistant",
                    content=(
                        LLMContent(type="thinking", text="kept", signature="sig-abc"),
                        LLMContent(type="thinking", text="orphan"),
                        LLMContent(type="text", text="tail"),
                    ),
                ),
            ),
        ),
        context,
    )
    assert messages.arguments is not None
    sent = messages.arguments["messages"][0]["content"]
    assert sent == [
        {"type": "thinking", "thinking": "kept", "signature": "sig-abc"},
        {"type": "text", "text": "tail"},
    ]


def test_foundry_prompt_cache_can_be_disabled_and_unsupported_cache_retries(recorded) -> None:
    store, recorder = recorded

    class CacheError(RuntimeError):
        status_code = 422

    class FallbackMessages:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def create(self, **kwargs: object) -> object:
            self.calls.append(kwargs)
            if len(self.calls) == 1:
                raise CacheError("cache_control is unsupported")
            return SimpleNamespace(content=[], usage={}, stop_reason="end_turn")

    fallback = FallbackMessages()
    provider = FoundryProvider(
        base_url="https://foundry.example.test/anthropic/",
        model="claude-test",
        recorder=recorder,
        client=SimpleNamespace(messages=fallback),
    )
    context = OperationContext(run_id="run-adapter", actor="test")
    provider.complete(
        LLMRequest(system="safe", messages=(), prompt_cache_ttl="1h"), context
    )
    assert fallback.calls[0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert "cache_control" not in fallback.calls[1]
    assert _event_types(store) == [
        "adapter_call_started",
        "data_egress",
        "data_egress",
        "adapter_call_completed",
    ]

    disabled = FakeMessages()
    FoundryProvider(
        base_url="https://foundry.example.test/anthropic/",
        model="claude-test",
        recorder=recorder,
        client=SimpleNamespace(messages=disabled),
    ).complete(LLMRequest(system="safe", messages=(), prompt_cache=False), context)
    assert disabled.arguments is not None
    assert "cache_control" not in disabled.arguments


def test_foundry_retries_without_temperature_when_the_model_rejects_it(recorded) -> None:
    store, recorder = recorded

    class TemperatureError(RuntimeError):
        status_code = 400

    class FallbackMessages:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def create(self, **kwargs: object) -> object:
            self.calls.append(kwargs)
            if len(self.calls) == 1:
                raise TemperatureError("`temperature` is deprecated for this model.")
            return SimpleNamespace(content=[], usage={}, stop_reason="end_turn")

    fallback = FallbackMessages()
    provider = FoundryProvider(
        base_url="https://foundry.example.test/anthropic/",
        model="claude-test",
        recorder=recorder,
        client=SimpleNamespace(messages=fallback),
    )
    context = OperationContext(run_id="run-adapter", actor="test")
    provider.complete(
        LLMRequest(system="safe", messages=(), temperature=0.0, prompt_cache=False),
        context,
    )
    assert fallback.calls[0]["temperature"] == 0.0
    assert "temperature" not in fallback.calls[1]
    assert _event_types(store) == [
        "adapter_call_started",
        "data_egress",
        "data_egress",
        "adapter_call_completed",
    ]

    # A deployment that rejects the field rejects it every time, so the second
    # call must not repeat the doomed request.
    provider.complete(
        LLMRequest(system="safe", messages=(), temperature=0.0, prompt_cache=False),
        context,
    )
    assert len(fallback.calls) == 3
    assert "temperature" not in fallback.calls[2]
    assert _event_types(store)[4:] == [
        "adapter_call_started",
        "data_egress",
        "adapter_call_completed",
    ]


def test_foundry_sends_the_requested_thinking_mode_and_omits_it_when_unset(recorded) -> None:
    """The mode is stated per request: a model default here is not portable."""

    _store, recorder = recorded
    messages = FakeMessages()
    provider = FoundryProvider(
        base_url="https://foundry.example.test/anthropic/",
        model="claude-test",
        recorder=recorder,
        client=SimpleNamespace(messages=messages),
    )
    context = OperationContext(run_id="run-adapter", actor="test")

    provider.complete(LLMRequest(system="safe", messages=(), thinking="adaptive"), context)
    assert messages.arguments["thinking"] == {"type": "adaptive"}

    provider.complete(LLMRequest(system="safe", messages=(), thinking="disabled"), context)
    assert messages.arguments["thinking"] == {"type": "disabled"}

    # Unset means send nothing and inherit whatever the model does.
    provider.complete(LLMRequest(system="safe", messages=()), context)
    assert "thinking" not in messages.arguments


def test_foundry_retries_without_thinking_when_the_model_rejects_it(recorded) -> None:
    """A model predating adaptive thinking must not break the whole review."""

    store, recorder = recorded

    class ThinkingError(RuntimeError):
        status_code = 400

    class FallbackMessages:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def create(self, **kwargs: object) -> object:
            self.calls.append(kwargs)
            if len(self.calls) == 1:
                raise ThinkingError("`thinking` is not supported by this model.")
            return SimpleNamespace(content=[], usage={}, stop_reason="end_turn")

    fallback = FallbackMessages()
    provider = FoundryProvider(
        base_url="https://foundry.example.test/anthropic/",
        model="claude-test",
        recorder=recorder,
        client=SimpleNamespace(messages=fallback),
    )
    context = OperationContext(run_id="run-adapter", actor="test")
    request = LLMRequest(system="safe", messages=(), thinking="adaptive", prompt_cache=False)

    provider.complete(request, context)
    assert fallback.calls[0]["thinking"] == {"type": "adaptive"}
    assert "thinking" not in fallback.calls[1]

    # The rejection is remembered, so the next call skips the doomed request.
    provider.complete(request, context)
    assert len(fallback.calls) == 3
    assert "thinking" not in fallback.calls[2]
    assert "adapter_call_failed" not in _event_types(store)

def test_foundry_failure_is_sanitized(recorded) -> None:
    store, recorder = recorded

    class FailingMessages:
        def create(self, **kwargs: object) -> object:
            del kwargs
            raise RuntimeError(f"provider leaked {_SECRET} {_PROMPT}")

    provider = FoundryProvider(
        base_url="https://foundry.example.test/anthropic/",
        model="claude-test",
        recorder=recorder,
        client=SimpleNamespace(messages=FailingMessages()),
    )
    with pytest.raises(RuntimeError):
        provider.complete(
            LLMRequest(system=_PROMPT, messages=()),
            OperationContext(run_id="run-adapter", actor="test"),
        )

    failed = store.read("run-adapter")[-1]
    assert failed.type == "adapter_call_failed"
    assert failed.payload["exception_type"] == "RuntimeError"
    serialized = _serialized_events(store)
    assert _SECRET not in serialized
    assert _PROMPT not in serialized
    assert _event_types(store).count("data_egress") == 1


def test_foundry_requires_exactly_one_credential(recorded) -> None:
    _store, recorder = recorded
    with pytest.raises(ValueError, match="api_key or azure_ad_token_provider is required"):
        FoundryProvider(
            base_url="https://foundry.example.test/anthropic/",
            model="claude-test",
            recorder=recorder,
        )
    with pytest.raises(ValueError, match="not both"):
        FoundryProvider(
            base_url="https://foundry.example.test/anthropic/",
            model="claude-test",
            recorder=recorder,
            api_key=_SECRET,
            azure_ad_token_provider=lambda: "token",
        )


def test_foundry_azure_ad_token_provider_sends_bearer_authorization(recorded) -> None:
    _store, recorder = recorded
    provider = FoundryProvider(
        base_url="https://foundry.example.test/anthropic/",
        model="claude-test",
        recorder=recorder,
        azure_ad_token_provider=lambda: "ad-token-do-not-event",
    )
    prepared = provider._client._prepare_options(
        FinalRequestOptions.construct(
            method="post",
            url="/v1/messages",
            json_data={"model": "claude-test", "messages": [], "max_tokens": 1},
        )
    )
    assert prepared.headers["Authorization"] == "Bearer ad-token-do-not-event"
    assert prepared.headers.get("x-api-key") is None


def test_azure_cli_token_provider_caches_within_ttl_and_refreshes(recorded) -> None:
    calls: list[int] = []

    def runner() -> str:
        calls.append(1)
        return f"  token-{len(calls)}  \n"

    provider = azure_cli_token_provider(
        resource="https://cognitiveservices.azure.com",
        ttl_seconds=300,
        runner=runner,
    )
    assert provider() == "token-1"
    assert provider() == "token-1"
    assert len(calls) == 1

    zero_ttl = azure_cli_token_provider(
        resource="https://cognitiveservices.azure.com",
        ttl_seconds=1,
        runner=lambda: "",
    )
    with pytest.raises(RuntimeError, match="empty access token"):
        zero_ttl()


def test_markdown_roundtrip_search_and_knowledge_event(tmp_path: Path, recorded) -> None:
    store, recorder = recorded
    vault = tmp_path / "vault"
    knowledge = MarkdownKnowledgeStore(root=vault, recorder=recorder)
    assert isinstance(knowledge, KnowledgeStore)
    context = OperationContext(run_id="run-adapter", actor="test")
    note = KnowledgeNote(
        key="reviews/repo-7",
        title="Repository review",
        body="Deterministic warm context.",
        tags=("review", "python"),
        metadata={"pr": 7},
    )

    reference = knowledge.write(note, context)
    assert reference.path == "reviews/repo-7.md"
    assert knowledge.get("reviews/repo-7", context) == note
    assert knowledge.search("WARM", context) == (reference,)
    assert knowledge.search("warm", context, limit=0) == ()
    content = (vault / reference.path).read_text(encoding="utf-8")
    assert content.startswith("<!-- speccircuit-knowledge: ")
    event = next(event for event in store.read("run-adapter") if event.type == "knowledge_written")
    assert event.payload["path"] == "reviews/repo-7.md"
    assert event.payload["kind"] == "markdown"
    assert event.payload["title"] == note.title
    assert event.payload["byte_count"] == len(content.encode())
    assert len(event.payload["content_hash"]) == 64
    assert _event_types(store).count("adapter_call_completed") == 4


def test_markdown_rejects_absolute_traversal_and_symlink_escape(tmp_path: Path, recorded) -> None:
    store, recorder = recorded
    vault = tmp_path / "vault"
    outside = tmp_path / "outside"
    outside.mkdir()
    knowledge = MarkdownKnowledgeStore(root=vault, recorder=recorder)
    context = OperationContext(run_id="run-adapter", actor="test")

    for key in ("/absolute", "../escape", "safe/../../escape", "safe\\escape", ".hidden"):
        with pytest.raises(ValueError):
            knowledge.write(KnowledgeNote(key=key, title="No", body="No"), context)

    (vault / "linked").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        knowledge.write(KnowledgeNote(key="linked/escape", title="No", body="No"), context)
    assert list(outside.iterdir()) == []
    assert "knowledge_written" not in _event_types(store)
    failed = [event for event in store.read("run-adapter") if event.type == "adapter_call_failed"]
    assert all(set(event.payload) <= {"adapter", "operation", "exception_type"} for event in failed)


def test_deferred_stubs_are_mirrored_without_egress(recorded) -> None:
    store, recorder = recorded
    context = OperationContext(run_id="run-adapter", actor="test")

    assert DocsProvider(recorder=recorder).search(_PROMPT, context) == ()
    assert IssueTracker(recorder=recorder).get_issue("SECRET-1", context) is None
    assert (
        NotificationSink(recorder=recorder).notify(
            Notification(subject="private", body="private notification"),
            context,
        )
        is None
    )
    orchestrator = N8nOrchestrator(recorder=recorder)
    with pytest.raises(NotImplementedError, match="deferred"):
        orchestrator.start("private-flow", {"private": _SECRET}, context)
    with pytest.raises(NotImplementedError, match="deferred"):
        orchestrator.resume("private-run", "private-decision", context)

    types = _event_types(store)
    assert types.count("adapter_call_started") == 5
    assert types.count("adapter_call_completed") == 3
    assert types.count("adapter_call_failed") == 2
    assert "data_egress" not in types
    serialized = _serialized_events(store)
    assert _SECRET not in serialized
    assert _PROMPT not in serialized
    assert "private notification" not in serialized


def _git(repository: Path, *arguments: str) -> str:
    result = subprocess.run(
        ("git", "-C", str(repository), *arguments),
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _local_git_fixture(tmp_path: Path) -> tuple[Path, Path, str, str]:
    approved = tmp_path / "approved"
    repository = approved / "repository"
    repository.mkdir(parents=True)
    _git(repository, "init")
    _git(repository, "config", "user.email", "fixture@example.test")
    _git(repository, "config", "user.name", "Fixture")

    (repository / "config").mkdir()
    (repository / "nested").mkdir()
    (repository / "app.js").write_text(
        "export const value = 'base';\n", encoding="utf-8"
    )
    (repository / "legacy.js").write_text(
        "export const legacy = true;\n", encoding="utf-8"
    )
    (repository / ".env").write_text("BASE_SECRET=one\n", encoding="utf-8")
    (repository / "config" / "credentials.json").write_text(
        '{"secret":"base"}\n', encoding="utf-8"
    )
    _git(repository, "add", ".")
    _git(repository, "commit", "-m", "base")
    base = _git(repository, "rev-parse", "HEAD")

    (repository / "app.js").write_text(
        "export const value = 'head';\n", encoding="utf-8"
    )
    _git(repository, "mv", "legacy.js", "renamed.js")
    (repository / ".env").write_text("HEAD_SECRET=two\n", encoding="utf-8")
    (repository / "config" / "credentials.json").write_text(
        '{"secret":"head"}\n', encoding="utf-8"
    )
    (repository / "nested" / "private.generated.js").write_text(
        "export const hidden = true;\n", encoding="utf-8"
    )
    _git(repository, "add", ".")
    _git(repository, "commit", "-m", "head")
    head = _git(repository, "rev-parse", "HEAD")
    return approved, repository, base, head


def test_local_git_reads_immutable_revisions_and_preserves_dirty_worktree(
    tmp_path: Path,
) -> None:
    approved, repository, base, head = _local_git_fixture(tmp_path)
    dirty = "export const value = 'dirty';\n"
    (repository / "app.js").write_text(dirty, encoding="utf-8")
    (repository / "untracked.txt").write_text("leave me alone\n", encoding="utf-8")
    before_status = _git(repository, "status", "--porcelain=v1", "--untracked-files=all")
    before_branch = _git(repository, "symbolic-ref", "--short", "HEAD")

    local = LocalGitRepository(
        repository,
        approved_roots=(approved,),
        denied_path_patterns=("**/*.generated.js",),
    )
    assert isinstance(local, RepositoryComparison)
    assert local.resolve_ref("HEAD~1") == base
    assert local.resolve_ref("HEAD") == head
    assert local.merge_base(base, head) == base
    assert local.read_file(base, "app.js").content == "export const value = 'base';\n"
    assert local.read_file(head, "app.js").content == "export const value = 'head';\n"
    assert local.read_file(head, "renamed.js").language == "javascript"

    files = local.list_files(head)
    assert "app.js" in files
    assert "renamed.js" in files
    assert ".env" not in files
    assert "config/credentials.json" not in files
    assert "nested/private.generated.js" not in files

    comparison = local.diff(base, head)
    assert comparison.base_revision == base
    assert comparison.head_revision == head
    assert {(item.path, item.status, item.old_path) for item in comparison.diff.files} == {
        ("app.js", "modified", None),
        ("renamed.js", "renamed", "legacy.js"),
    }
    assert "value = 'head'" in comparison.diff.text
    assert "HEAD_SECRET" not in comparison.diff.text
    assert ".env" not in comparison.diff.text
    assert "credentials.json" not in comparison.diff.text
    assert "private.generated.js" not in comparison.diff.text

    assert (repository / "app.js").read_text(encoding="utf-8") == dirty
    assert _git(repository, "symbolic-ref", "--short", "HEAD") == before_branch
    assert (
        _git(repository, "status", "--porcelain=v1", "--untracked-files=all")
        == before_status
    )


def test_local_git_defaults_to_denied_and_confines_the_selected_root(
    tmp_path: Path,
) -> None:
    approved, repository, _base, _head = _local_git_fixture(tmp_path)
    with pytest.raises(LocalGitError, match="until a root is approved"):
        LocalGitRepository(repository)

    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(LocalGitError, match="not approved"):
        LocalGitRepository(repository, approved_roots=(other,))

    subdirectory = repository / "nested"
    with pytest.raises(LocalGitError, match="repository root"):
        LocalGitRepository(subdirectory, approved_roots=(approved,))


def test_local_git_rejects_mutable_invalid_and_secret_object_reads(
    tmp_path: Path,
) -> None:
    approved, repository, base, head = _local_git_fixture(tmp_path)
    local = LocalGitRepository(
        repository,
        approved_roots=(approved,),
        denied_path_patterns=("**/*.generated.js",),
    )

    with pytest.raises(LocalGitError, match="ref resolution"):
        local.resolve_ref("missing-ref")
    for revision in ("HEAD", "main", "A" * 40, "a" * 39, "g" * 40, "../HEAD"):
        with pytest.raises(LocalGitError, match="immutable SHA"):
            local.read_file(revision, "app.js")
        with pytest.raises(LocalGitError, match="immutable SHA"):
            local.diff(base, revision)
    with pytest.raises(LocalGitError, match="blob read failed"):
        local.read_file("f" * 40, "app.js")
    with pytest.raises(LocalGitError, match="merge-base failed"):
        local.merge_base(base, "f" * 40)
    for path in ("../app.js", "/app.js", ".env", "config/credentials.json"):
        with pytest.raises((LocalGitError, ValueError)):
            local.read_file(head, path)
    with pytest.raises(LocalGitError, match="secret-prone"):
        local.read_file(head, "nested/private.generated.js")


def test_github_compare_pages_past_the_first_page_commit_cap(recorded) -> None:
    _, recorder = recorded
    base, head, merge_base = "c" * 40, "a" * 40, "d" * 40
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if "diff" in request.headers.get("Accept", ""):
            return httpx.Response(200, text="diff", headers={"content-type": "text/plain"})
        if request.url.params.get("page") == "3":
            assert request.url.params["per_page"] == "100"
            tail = [{"sha": f"{index:040x}"} for index in range(59)] + [{"sha": head}]
            return httpx.Response(200, json={"commits": tail})
        return httpx.Response(
            200,
            json={
                "base_commit": {"sha": base},
                "merge_base_commit": {"sha": merge_base},
                "status": "diverged",
                "total_commits": 260,
                "commits": [{"sha": f"{index:040x}"} for index in range(250)],
                "total_files": 1,
                "files": [{"filename": "a.py", "status": "modified"}],
            },
        )

    client = _github_client(handler)
    provider = GitHubProvider(recorder=recorder, client=client)
    diff = provider.get_diff(
        _github_metadata(),
        OperationContext(run_id="run-adapter", actor="test"),
        base_revision=base,
        head_revision=head,
    )
    assert diff.base_revision == merge_base and diff.head_revision == head
    assert [request.url.params.get("page") for request in seen] == [None, None, "3"]
    client.close()
