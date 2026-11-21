"""Provider-neutral contract suite.

Every scenario runs unchanged against GitHub.com, GitHub Enterprise Server, and
Bitbucket Data Center through recorded-style fakes. A capability a provider does not
have is declared in the harness with a reason and asserted, never skipped.
"""

from __future__ import annotations

from email.utils import formatdate

import httpx
import pytest
from contract_harness import NOW, Harness

from speccircuit_core.ports import (
    BinaryContentError,
    HeadMovedError,
    ProviderAccessError,
    ProviderAuthenticationError,
    ProviderNotFoundError,
    ProviderPermissionError,
    ProviderRateLimitError,
    ProviderRetryExhaustedError,
    PullRequestHeadSource,
    RepositoryListingTruncatedError,
    VcsProvider,
    ensure_head_unchanged,
)
from support.provider_fakes import (
    BASE_SHA,
    BODY_CANARY,
    CANONICAL_CHANGES,
    COMMENTS,
    DIFF_TEXT,
    HEAD_FILES,
    HEAD_SHA,
    LARGE_TEXT,
    MERGE_BASE_SHA,
    MOVED_HEAD_SHA,
    TOKEN_CANARY,
)


def _normalized_changes(harness: Harness) -> set[tuple[str, str, str | None]]:
    diff = harness.provider.get_diff(harness.metadata(), harness.context)
    return {(item.status, item.path, item.old_path) for item in diff.diff.files}


# ------------------------------------------------------------ identity and URLs


def test_adapters_implement_the_ports(harness: Harness) -> None:
    assert isinstance(harness.provider, VcsProvider)
    assert isinstance(harness.provider, PullRequestHeadSource)


def test_equivalent_urls_normalize_to_one_repository_identity(harness: Harness) -> None:
    canonical = harness.provider.repository_identity(harness.pr_url)
    assert canonical.provider == ("github" if harness.kind == "github" else "bitbucket_dc")
    for url in harness.equivalent_urls:
        assert harness.provider.repository_identity(url) == canonical
    assert canonical.key == f"{canonical.provider}:{canonical.host}/{canonical.repository}"
    # Host and port spellings resolve to the same pull request, not just the same label.
    for url in harness.equivalent_urls[:3]:
        assert harness.provider.get_pull_request(url, harness.context).pull_request_id == "7"


def test_hostile_urls_are_rejected_before_any_request(harness: Harness) -> None:
    for url in harness.hostile_urls:
        with pytest.raises(ValueError):
            harness.provider.get_pull_request(url, harness.context)
    assert harness.fake.requests == []


def test_a_redirect_is_refused_not_followed(harness: Harness) -> None:
    harness.fake.inject(
        "/7", httpx.Response(302, headers={"location": "https://evil.example.test/x"})
    )
    with pytest.raises(RuntimeError, match="redirect"):
        harness.metadata()
    assert all("evil" not in str(request.url) for request in harness.fake.requests)


# ------------------------------------------------------------ metadata and diffs


def test_metadata_and_revisions_are_normalized(harness: Harness) -> None:
    metadata = harness.metadata()
    assert metadata.pull_request_id == "7"
    assert metadata.title == "Add widgets"
    assert metadata.source_branch == "feature/widgets"
    assert metadata.target_branch == "main"
    assert metadata.source_revision == HEAD_SHA
    assert metadata.target_revision == BASE_SHA
    assert metadata.repository.casefold() == "acme/widgets"


def test_diff_uses_the_merge_base_and_normalizes_every_change_kind(harness: Harness) -> None:
    diff = harness.provider.get_diff(harness.metadata(), harness.context)
    assert diff.base_revision == MERGE_BASE_SHA
    assert diff.head_revision == HEAD_SHA
    assert diff.diff.text == DIFF_TEXT
    assert {(f.status, f.path, f.old_path) for f in diff.diff.files} == set(CANONICAL_CHANGES)
    assert len(diff.diff.files) == len(CANONICAL_CHANGES)


def test_changes_pagination_is_complete(harness: Harness) -> None:
    # GitHub lists compare files only on the first response, capped; past the cap the
    # adapter pages the PR files endpoint pinned to the same live revisions.
    harness.fake.compare_file_cap = 3
    harness.fake.page_size = 2
    assert _normalized_changes(harness) == set(CANONICAL_CHANGES)
    paged = "/pulls/7/files" if harness.kind == "github" else "/changes"
    pages = [request for request in harness.fake.requests if request.url.path.endswith(paged)]
    assert len(pages) == 4  # seven changes, two per page


def test_head_moved_during_review_is_detected_and_reads_stay_pinned(harness: Harness) -> None:
    metadata = harness.metadata()
    harness.fake.move_head_after_reads = 1
    assert harness.provider.current_head_revision(metadata, harness.context) == MOVED_HEAD_SHA
    with pytest.raises(HeadMovedError) as moved:
        ensure_head_unchanged(harness.provider, metadata, harness.context)
    assert (moved.value.expected, moved.value.observed) == (HEAD_SHA, MOVED_HEAD_SHA)
    source = harness.provider.get_file(metadata, "src/app.py", harness.context)
    assert source.revision == HEAD_SHA
    assert MOVED_HEAD_SHA not in str(harness.fake.requests[-1].url)


def test_head_move_during_changed_file_paging_fails_closed(harness: Harness) -> None:
    metadata = harness.metadata()
    harness.fake.compare_file_cap = 3
    harness.fake.move_head_after_reads = 2
    if harness.kind == "github":
        with pytest.raises(HeadMovedError):
            harness.provider.get_diff(metadata, harness.context)
    else:
        # Bitbucket pages the immutable since/until changes endpoint, which a moved
        # PR head cannot change; the result stays the pinned comparison.
        assert _normalized_changes(harness) == set(CANONICAL_CHANGES)


# ------------------------------------------------------------ trees and files


def test_repository_listing_is_complete(harness: Harness) -> None:
    harness.fake.page_size = 3
    files = harness.provider.list_repository_files(harness.metadata(), harness.context)
    assert files == tuple(sorted(HEAD_FILES))


def test_truncated_tree_falls_back_or_fails_closed_with_omitted_paths(harness: Harness) -> None:
    harness.fake.truncate_recursive_tree = True
    reason = harness.unsupported.get("tree_truncation")
    if reason is not None:
        assert "paginated" in reason
        harness.fake.page_size = 1
        files = harness.provider.list_repository_files(harness.metadata(), harness.context)
        assert files == tuple(sorted(HEAD_FILES))
        return
    files = harness.provider.list_repository_files(harness.metadata(), harness.context)
    assert files == tuple(sorted(HEAD_FILES))
    harness.fake.truncated_directories = frozenset({"pkg/a"})
    with pytest.raises(RepositoryListingTruncatedError) as truncated:
        harness.provider.list_repository_files(harness.metadata(), harness.context)
    assert truncated.value.omitted_prefixes == ("pkg/a/",)


def test_paged_listing_capability_is_declared_when_absent(harness: Harness) -> None:
    reason = harness.unsupported.get("paged_file_listing")
    if reason is None:
        harness.fake.page_size = 1
        files = harness.provider.list_repository_files(harness.metadata(), harness.context)
        assert files == tuple(sorted(HEAD_FILES))
    else:
        assert "non-recursive" in reason


def test_text_files_decode_and_large_files_are_complete(harness: Harness) -> None:
    metadata = harness.metadata()
    small = harness.provider.get_file(metadata, "src/app.py", harness.context)
    assert small.content == "print('app')\n"
    large = harness.provider.get_file(metadata, "data/big.txt", harness.context)
    assert large.content.encode() == LARGE_TEXT


@pytest.mark.parametrize(
    ("path", "reason"), [("assets/logo.png", "nul_byte"), ("data/latin1.txt", "invalid_utf8")]
)
def test_binary_content_is_never_decoded_as_text(
    harness: Harness, path: str, reason: str
) -> None:
    with pytest.raises(BinaryContentError) as binary:
        harness.provider.get_file(harness.metadata(), path, harness.context)
    assert binary.value.reason == reason
    assert "�" not in str(binary.value)


def test_comment_pagination_is_complete_and_bodies_stay_untrusted_text(
    harness: Harness,
) -> None:
    harness.fake.page_size = 2
    comments = harness.provider.list_comments(harness.metadata(), harness.context)
    assert [(c.id, c.author, c.body) for c in comments] == [
        (str(i), author, body) for i, author, body in COMMENTS
    ]
    if harness.kind == "bitbucket_dc":
        assert all(comment.version == 0 for comment in comments)


# ------------------------------------------------------------ errors and retries


@pytest.mark.parametrize(
    ("status", "error", "category"),
    [
        (401, ProviderAuthenticationError, "unauthenticated"),
        (403, ProviderPermissionError, "forbidden"),
        (404, ProviderNotFoundError, "not_found"),
    ],
)
def test_access_failures_map_to_distinct_sanitized_categories(
    harness: Harness, status: int, error: type[Exception], category: str
) -> None:
    harness.fake.inject("/7", httpx.Response(status, json={"message": BODY_CANARY}))
    with pytest.raises(error) as raised:
        harness.metadata()
    assert isinstance(raised.value, ProviderAccessError)
    assert raised.value.category == category
    if status != 403:
        assert not isinstance(raised.value, ProviderPermissionError)
    text = str(raised.value)
    assert BODY_CANARY not in text and TOKEN_CANARY not in text
    assert harness.sleeps == []  # access failures are final, never retried
    assert BODY_CANARY not in harness.event_payloads()
    assert TOKEN_CANARY not in harness.event_payloads()


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_transient_server_errors_retry_with_bounded_backoff(harness: Harness, status: int) -> None:
    harness.fake.inject("/7", httpx.Response(status), httpx.Response(status))
    assert harness.metadata().source_revision == HEAD_SHA
    assert harness.sleeps == [0.25, 0.5]  # 0.5 * 2**n, scaled by the minimum jitter


def test_rate_limit_honours_retry_after_seconds_and_dates(harness: Harness) -> None:
    harness.fake.inject(
        "/7",
        httpx.Response(429, headers={"retry-after": "7"}),
        httpx.Response(429, headers={"retry-after": formatdate(NOW + 3, usegmt=True)}),
    )
    assert harness.metadata().pull_request_id == "7"
    assert harness.sleeps == [7.0, 3.0]


def test_secondary_rate_limit_and_reset_header_are_honoured(harness: Harness) -> None:
    harness.fake.inject(
        "/7",
        httpx.Response(403, headers={"retry-after": "2", "content-type": "application/json"}),
        httpx.Response(
            403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(NOW) + 5)}
        ),
    )
    assert harness.metadata().pull_request_id == "7"
    assert harness.sleeps == [2.0, 5.0]


def test_retry_exhaustion_yields_typed_errors(harness: Harness) -> None:
    harness.fake.inject("/7", *[httpx.Response(503) for _ in range(4)])
    with pytest.raises(ProviderRetryExhaustedError):
        harness.metadata()
    assert len(harness.sleeps) == 3

    harness.sleeps.clear()
    harness.fake.inject("/7", *[httpx.Response(429) for _ in range(4)])
    with pytest.raises(ProviderRateLimitError):
        harness.metadata()


def test_a_wait_past_the_bound_fails_immediately(harness: Harness) -> None:
    harness.fake.inject("/7", httpx.Response(429, headers={"retry-after": "3600"}))
    with pytest.raises(ProviderRateLimitError):
        harness.metadata()
    assert harness.sleeps == []


def test_transport_failures_retry_then_succeed(harness: Harness) -> None:
    harness.fake.inject("/7", httpx.ConnectError("refused"), httpx.ReadTimeout("slow"))
    assert harness.metadata().pull_request_id == "7"
    assert len(harness.sleeps) == 2


def test_every_read_is_an_idempotent_get(harness: Harness) -> None:
    harness.fake.compare_file_cap = 3
    metadata = harness.metadata()
    harness.provider.get_diff(metadata, harness.context)
    harness.provider.list_repository_files(metadata, harness.context)
    harness.provider.get_file(metadata, "src/app.py", harness.context)
    harness.provider.list_comments(metadata, harness.context)
    assert {request.method for request in harness.fake.requests} == {"GET"}
    for request in harness.fake.requests:
        assert request.headers["authorization"] == f"Bearer {TOKEN_CANARY}"
