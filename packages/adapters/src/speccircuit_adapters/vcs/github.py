"""Synchronous GitHub.com and GitHub Enterprise Server VCS adapter."""

from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import SplitResult, parse_qsl, quote, urlencode, urlsplit

import httpx

from speccircuit_adapters.observability import AdapterObserver, content_fingerprint
from speccircuit_core.events import Recorder
from speccircuit_core.execution import ArtifactSink, SourceRevision
from speccircuit_core.models import (
    ChangedFile,
    OperationContext,
    PRDiff,
    PRMetadata,
    PullRequestComment,
    PullRequestCommit,
    PullRequestDiscussion,
    RevisionDiff,
    SourceFile,
)
from speccircuit_core.ports import (
    HeadMovedError,
    ProviderAuthenticationError,
    ProviderNotFoundError,
    ProviderPermissionError,
    ProviderRateLimitError,
    ProviderRetryExhaustedError,
    RepositoryListingTruncatedError,
)

from ._content import decode_text_content
from ._http import RetryExhausted, RetryingSender, next_link
from ._urls import authority, effective_port, encoded_repository_path, safe_url_segments
from .archive_policy import PREFIXED_ARCHIVE_MEDIA_TYPE, ArchiveBounds
from .identity import ProviderComment, RepositoryIdentity
from .revision_artifact import RevisionArtifactError

_API_VERSION = "2022-11-28"
_JSON_MEDIA_TYPE = "application/vnd.github+json"
_DIFF_MEDIA_TYPE = "application/vnd.github.v3.diff"
_RAW_MEDIA_TYPE = "application/vnd.github.v3.raw"
_DOT_COM_HOSTS = {"github.com", "www.github.com"}
_DOT_COM_API_ORIGIN = "https://api.github.com"
# GitHub Enterprise Server serves the same REST API under this prefix.
_ENTERPRISE_API_PREFIX = "/api/v3"
# The compare endpoint returns changed files only in its first JSON response.
_COMPARE_FILE_LIMIT = 300
# The first compare page carries at most this many commits; later ones are paginated.
_COMPARE_COMMIT_PAGE = 250
_PAGE_SIZE = 100
# Discussion is context, not the change: a few pages are enough.
_DISCUSSION_PAGES = 3
# The pull request files endpoint stops listing at this many files.
_PULL_FILES_LIMIT = 3_000
# Non-recursive tree walks after a truncated recursive listing are bounded.
_MAX_TREE_REQUESTS = 5_000
_MAX_OMITTED_PREFIXES = 1_000
_MAX_PAGES = 1_000
_ARCHIVE_CONTENT_TYPES = (
    "application/x-gzip",
    "application/gzip",
    "application/x-tar",
    "application/octet-stream",
)
_ARCHIVE_CHUNK_BYTES = 1024 * 1024
# GitHub.com hands tarballs out from this host; Enterprise Server from its own host.
_DOT_COM_CODELOAD_HOST = "codeload.github.com"
_SHA = re.compile(r"[0-9a-fA-F]{7,64}")
_IMMUTABLE_REVISION = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
# GitHub's file statuses, mapped onto the provider-neutral ChangedFile ones.
# "changed" is a permissions/mode-only edit and "unchanged" appears for a file
# listed in a rename pair; both are ordinary modifications to a reviewer.
_STATUSES = {
    "added": "added",
    "removed": "deleted",
    "modified": "modified",
    "renamed": "renamed",
    "copied": "copied",
    "changed": "modified",
    "unchanged": "modified",
}


class GitHubError(RuntimeError):
    """A sanitized GitHub request or response error."""


class GitHubAuthenticationError(GitHubError, ProviderAuthenticationError):
    """GitHub rejected the configured credential (HTTP 401)."""


class GitHubPermissionError(GitHubAuthenticationError, ProviderPermissionError):
    """GitHub refused the resource to a valid credential (HTTP 403)."""


class GitHubNotFoundError(GitHubError, ProviderNotFoundError):
    """GitHub reported the resource missing or invisible (HTTP 404)."""


class GitHubRateLimitError(GitHubError, ProviderRateLimitError):
    """GitHub kept rejecting a request at its primary or secondary rate limit."""


class GitHubRetryExhaustedError(GitHubError, ProviderRetryExhaustedError):
    """Bounded retries of a GitHub read ran out on transient failures."""


class GitHubHeadMovedError(HeadMovedError, GitHubError):
    """The pull request head moved away from the pinned review revision."""


class GitHubListingTruncatedError(RepositoryListingTruncatedError, GitHubError):
    """GitHub could not list a revision completely; the listing failed closed."""


def _status_error(operation: str, status: int) -> GitHubError:
    prefix = f"GitHub {operation}"
    if status == 401:
        return GitHubAuthenticationError(f"{prefix} rejected authentication (HTTP 401)")
    if status == 403:
        return GitHubPermissionError(f"{prefix} rejected authentication: forbidden (HTTP 403)")
    if status == 404:
        return GitHubNotFoundError(f"{prefix} found no such resource (HTTP 404)")
    if status == 429:
        return GitHubRateLimitError(f"GitHub {operation} reached its rate limit")
    return GitHubError(f"GitHub {operation} failed with HTTP {status}")


def _exhausted_error(operation: str, exhausted: RetryExhausted) -> GitHubError:
    if exhausted.reason == "rate_limited" or exhausted.status in {403, 429}:
        return GitHubRateLimitError(f"GitHub {operation} reached its rate limit")
    return GitHubRetryExhaustedError(
        f"GitHub {operation} kept failing transiently ({exhausted.reason})"
    )


class GitHubProvider:
    """Implement the synchronous VCS port for GitHub.com and Enterprise Server.

    ``base_url`` is the web origin pull request URLs are pasted from, not the API
    root: ``https://github.com`` or an Enterprise Server host. The REST base is
    derived from it, because the two differ (``api.github.com`` for GitHub.com,
    an ``/api/v3`` prefix on the same host for Enterprise Server), and pinning
    both to one configured value is what keeps a pasted URL from redirecting
    reads to an attacker's host.
    """

    def __init__(
        self,
        *,
        base_url: str = "https://github.com",
        recorder: Recorder,
        token: str | None = None,
        client: httpx.Client | None = None,
        retry: RetryingSender | None = None,
    ) -> None:
        parsed = urlsplit(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("GitHub base_url must be an absolute HTTP(S) URL")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("GitHub base_url must not contain credentials, query, or fragment")
        self._base_segments = safe_url_segments(parsed.path)
        self._scheme = parsed.scheme.lower()
        self._hostname = parsed.hostname.casefold()
        self._port = effective_port(self._scheme, parsed.port)
        self._api_origin, self._api_base_path, api_host = self._api_location(parsed)
        self._observer = AdapterObserver(recorder, "github", api_host)
        if client is None:
            if not token:
                raise ValueError("token is required when constructing the GitHub HTTP client")
            client = httpx.Client(headers={"Authorization": f"Bearer {token}"})
        self._client = client
        self._retry = retry or RetryingSender()

    def repository_identity(self, url: str) -> RepositoryIdentity:
        """Return the one normalized identity every spelling of this PR URL maps to."""

        owner, repository, _ = self._parse_pull_request_url(url)
        host = "github.com" if self._hostname in _DOT_COM_HOSTS else authority(
            self._scheme, self._hostname, self._port
        )
        base_path = "/".join(self._base_segments)
        if base_path:
            host = f"{host}/{base_path}"
        return RepositoryIdentity(
            provider="github",
            host=host,
            repository=f"{owner.casefold()}/{repository.casefold()}",
        )

    def get_pull_request(self, url: str, context: OperationContext) -> PRMetadata:
        del context
        operation = "get_pull_request"
        with self._observer.action(operation):
            owner, repository, pull_request_id = self._parse_pull_request_url(url)
            endpoint = self._pull_request_endpoint(owner, repository, pull_request_id)
            payload = self._request_json(endpoint, operation, ("repository_identifiers",))
            return self._metadata(payload, url, owner, repository, pull_request_id)

    def current_head_revision(
        self, pull_request: PRMetadata, context: OperationContext
    ) -> str:
        """Re-read the live PR head; pinned reads never follow it."""

        del context
        operation = "current_head_revision"
        with self._observer.action(operation):
            owner, repository, pull_request_id = self._coordinates(pull_request)
            endpoint = self._pull_request_endpoint(owner, repository, pull_request_id)
            payload = self._request_json(endpoint, operation, ("repository_identifiers",))
            head = self._metadata_revision(self._mapping(payload.get("head")).get("sha"), "head")
            if head is None:
                raise GitHubError("GitHub pull request response has no head revision")
            return head

    def list_comments(
        self, pull_request: PRMetadata, context: OperationContext
    ) -> tuple[ProviderComment, ...]:
        """Return every conversation comment on the PR, following ``Link`` pagination."""

        del context
        operation = "list_comments"
        with self._observer.action(operation):
            owner, repository, pull_request_id = self._coordinates(pull_request)
            endpoint = (
                f"{self._repository_endpoint(owner, repository)}"
                f"/issues/{pull_request_id}/comments"
            )
            comments: list[ProviderComment] = []
            for page in self._paginated(
                endpoint, operation, ("repository_identifiers", "comment_list_request")
            ):
                for value in page:
                    comments.append(self._comment(value))
            return tuple(comments)

    def get_discussion(
        self,
        pull_request: PRMetadata,
        context: OperationContext,
        *,
        max_comments: int,
        max_commits: int,
    ) -> PullRequestDiscussion:
        """Conversation and inline review comments plus commits, newest kept, bounded.

        GitHub lists all three oldest first, so a few pages are read and the newest
        kept; ``truncated`` says a page bound or a cap cut something off.
        """

        del context
        operation = "get_discussion"
        with self._observer.action(operation):
            owner, repository, pull_request_id = self._coordinates(pull_request)
            base = self._repository_endpoint(owner, repository)
            categories = ("repository_identifiers", "comment_list_request")
            conversation, cut_conversation = self._bounded_pages(
                f"{base}/issues/{pull_request_id}/comments", operation, categories
            )
            inline, cut_inline = self._bounded_pages(
                f"{base}/pulls/{pull_request_id}/comments", operation, categories
            )
            commit_values, cut_commits = self._bounded_pages(
                f"{base}/pulls/{pull_request_id}/commits",
                operation,
                ("repository_identifiers", "commit_list_request"),
            )
            comments = [
                *(self._discussion_comment(value) for value in conversation),
                *(self._discussion_comment(value) for value in inline),
            ]
            commits = [
                commit
                for value in commit_values
                if (commit := self._discussion_commit(value)) is not None
            ]
            return PullRequestDiscussion(
                comments=tuple(comments[-max_comments:]) if max_comments else (),
                commits=tuple(commits[-max_commits:]) if max_commits else (),
                truncated=(
                    cut_conversation
                    or cut_inline
                    or cut_commits
                    or len(comments) > max_comments
                    or len(commits) > max_commits
                ),
            )

    def _bounded_pages(
        self, endpoint: str, operation: str, categories: tuple[str, ...]
    ) -> tuple[list[Mapping[str, Any]], bool]:
        values: list[Mapping[str, Any]] = []
        for number, page in enumerate(self._paginated(endpoint, operation, categories), 1):
            values.extend(page)
            if number >= _DISCUSSION_PAGES:
                return values, len(page) == _PAGE_SIZE
        return values, False

    @classmethod
    def _discussion_comment(cls, value: Mapping[str, Any]) -> PullRequestComment:
        user = cls._mapping(value.get("user"))
        body = value.get("body")
        line = value.get("line", value.get("original_line"))
        path = value.get("path")
        return PullRequestComment(
            author=cls._first_string(user.get("login")),
            body=body if isinstance(body, str) else "",
            path=path if isinstance(path, str) and path else None,
            line=line if isinstance(line, int) and not isinstance(line, bool) else None,
        )

    @classmethod
    def _discussion_commit(cls, value: Mapping[str, Any]) -> PullRequestCommit | None:
        revision = value.get("sha")
        commit = cls._mapping(value.get("commit"))
        message = commit.get("message")
        if not isinstance(revision, str) or not isinstance(message, str):
            return None
        author = cls._mapping(commit.get("author"))
        return PullRequestCommit(
            revision=revision, message=message, author=cls._first_string(author.get("name"))
        )

    def get_diff(
        self,
        pull_request: PRMetadata,
        context: OperationContext,
        *,
        base_revision: str | None = None,
        head_revision: str | None = None,
    ) -> RevisionDiff:
        """Return GitHub's pinned merge-base-to-head PR comparison.

        Both the text and file list come from the same immutable compare
        endpoint, so the two views cannot drift.
        """

        del context
        operation = "get_diff"
        with self._observer.action(operation):
            owner, repository, _ = self._coordinates(pull_request)
            requested_target, requested_head = self._diff_revisions(
                pull_request, base_revision, head_revision
            )
            endpoint = (
                f"{self._repository_endpoint(owner, repository)}"
                f"/compare/{requested_target}...{requested_head}"
            )
            response = self._request(
                endpoint,
                operation,
                ("repository_identifiers", "diff_request"),
                accept=_DIFF_MEDIA_TYPE,
            )
            text = self._diff_text(response)
            payload = self._request_json(
                endpoint,
                operation,
                ("repository_identifiers", "changed_file_list_request"),
            )
            last_commit = self._last_compare_commit(payload, endpoint, operation)
            effective_base = self._validate_comparison_revisions(
                payload, requested_target, requested_head, last_commit
            )
            values, complete = self._comparison_file_values(payload)
            if complete:
                files = tuple(self._changed_file(value) for value in values)
            else:
                files = self._pull_request_files(
                    pull_request, requested_target, requested_head, operation
                )
            return RevisionDiff(
                base_revision=effective_base,
                head_revision=requested_head,
                diff=PRDiff(text=text, files=files),
            )

    def list_repository_files(
        self,
        pull_request: PRMetadata,
        context: OperationContext,
        *,
        revision: str | None = None,
    ) -> tuple[str, ...]:
        del context
        operation = "list_repository_files"
        with self._observer.action(operation):
            owner, repository, _ = self._coordinates(pull_request)
            requested_revision = self._revision(
                pull_request, revision, "list repository files"
            )
            endpoint = (
                f"{self._repository_endpoint(owner, repository)}"
                f"/git/trees/{requested_revision}"
            )
            payload = self._request_json(
                endpoint,
                operation,
                ("repository_identifiers", "repository_file_list_request"),
                params={"recursive": "1"},
            )
            # The tree endpoint is not paginated; past its size limit GitHub
            # returns a partial tree and flags it. Reporting a partial listing as
            # the repository would silently understate the blast radius, so a
            # truncated recursive tree falls back to a bounded non-recursive walk.
            if payload.get("truncated"):
                return self._walk_tree(owner, repository, requested_revision, operation)
            entries = payload.get("tree")
            if not isinstance(entries, list):
                raise GitHubError("GitHub tree response has no valid tree list")
            files = {
                self._repository_file_path(entry)
                for entry in entries
                if isinstance(entry, Mapping) and entry.get("type") == "blob"
            }
            return tuple(sorted(files))

    def get_file(
        self,
        pull_request: PRMetadata,
        path: str,
        context: OperationContext,
        *,
        revision: str | None = None,
    ) -> SourceFile:
        del context
        operation = "get_file"
        with self._observer.action(operation):
            owner, repository, _ = self._coordinates(pull_request)
            requested_revision = self._revision(
                pull_request, revision, "fetch a source file"
            )
            repository_endpoint = self._repository_endpoint(owner, repository)
            endpoint = f"{repository_endpoint}/contents/{encoded_repository_path(path)}"
            payload = self._request_json(
                endpoint,
                operation,
                ("repository_identifiers", "source_file_request"),
                params={"ref": requested_revision},
            )
            content = self._source_content(payload, repository_endpoint, operation)
            return SourceFile(path=path, content=content, revision=requested_revision)

    def _request(
        self,
        endpoint: str,
        operation: str,
        categories: tuple[str, ...],
        *,
        params: Mapping[str, str | int] | None = None,
        accept: str = _JSON_MEDIA_TYPE,
    ) -> httpx.Response:
        url = f"{self._api_origin}{self._api_base_path}{endpoint}"
        fingerprint_input = url
        if params:
            fingerprint_input += "?" + urlencode(sorted(params.items()))
        byte_count, digest = content_fingerprint(fingerprint_input)
        self._observer.data_egress(
            operation,
            data_categories=categories,
            byte_count=byte_count,
            content_hash=digest,
        )
        try:
            response = self._retry.send(
                "GET",
                lambda: self._client.get(
                    url,
                    params=params,
                    headers={"Accept": accept, "X-GitHub-Api-Version": _API_VERSION},
                    follow_redirects=False,
                ),
            )
        except RetryExhausted as exc:
            raise _exhausted_error(operation, exc) from None
        except httpx.HTTPError as exc:
            raise GitHubError(f"GitHub {operation} failed ({type(exc).__name__})") from None
        # A redirect can point anywhere; following one would leave the host
        # this adapter is pinned to.
        if response.is_redirect:
            raise GitHubError(f"GitHub {operation} rejected an HTTP redirect")
        if response.is_error:
            raise _status_error(operation, response.status_code)
        return response

    def _payload(
        self,
        endpoint: str,
        operation: str,
        categories: tuple[str, ...],
        *,
        params: Mapping[str, str | int] | None = None,
    ) -> Any:
        response = self._request(endpoint, operation, categories, params=params)
        try:
            return response.json()
        except ValueError:
            raise GitHubError(f"GitHub {operation} returned invalid JSON") from None

    def _request_json(
        self,
        endpoint: str,
        operation: str,
        categories: tuple[str, ...],
        *,
        params: Mapping[str, str | int] | None = None,
    ) -> Mapping[str, Any]:
        payload = self._payload(endpoint, operation, categories, params=params)
        if not isinstance(payload, Mapping):
            raise GitHubError(f"GitHub {operation} returned an unexpected response shape")
        return payload

    @staticmethod
    def _comparison_file_values(
        payload: Mapping[str, Any],
    ) -> tuple[list[Mapping[str, Any]], bool]:
        """Return the compare file entries and whether they are the complete list."""

        values = payload.get("files")
        if not isinstance(values, list) or not all(
            isinstance(value, Mapping) for value in values
        ):
            raise GitHubError("GitHub compare response has no valid files list")
        total_files = payload.get("total_files")
        if total_files is not None:
            if (
                isinstance(total_files, bool)
                or not isinstance(total_files, int)
                or total_files < 0
            ):
                raise GitHubError("GitHub compare response has an invalid total_files value")
            return values, total_files == len(values)
        return values, len(values) < _COMPARE_FILE_LIMIT

    def _last_compare_commit(
        self, payload: Mapping[str, Any], endpoint: str, operation: str
    ) -> Mapping[str, Any] | None:
        """Return the newest compared commit, paging past the first-page commit cap."""

        commits = payload.get("commits")
        if not isinstance(commits, list) or not all(
            isinstance(commit, Mapping) for commit in commits
        ):
            raise GitHubError("GitHub compare response has no valid commits list")
        total = payload.get("total_commits")
        if total is None:
            if len(commits) >= _COMPARE_COMMIT_PAGE:
                raise GitHubError("GitHub compare commit list may be truncated")
            return commits[-1] if commits else None
        if isinstance(total, bool) or not isinstance(total, int) or total < len(commits):
            raise GitHubError("GitHub compare response has an invalid total_commits value")
        if total == len(commits):
            return commits[-1] if commits else None
        last_page = -(-total // _PAGE_SIZE)
        page = self._request_json(
            endpoint,
            operation,
            ("repository_identifiers", "changed_file_list_request"),
            params={"per_page": _PAGE_SIZE, "page": last_page},
        )
        tail = page.get("commits")
        expected = total - (last_page - 1) * _PAGE_SIZE
        if (
            not isinstance(tail, list)
            or len(tail) != expected
            or not all(isinstance(commit, Mapping) for commit in tail)
        ):
            raise GitHubError("GitHub compare commit pagination is inconsistent")
        return tail[-1]

    def _pull_request_files(
        self,
        pull_request: PRMetadata,
        requested_target: str,
        requested_head: str,
        operation: str,
    ) -> tuple[ChangedFile, ...]:
        """List changed files past the compare cap, pinned by checking the live PR.

        The pull request files endpoint follows the live PR, not an exact comparison,
        so it is used only while the PR head and base still equal the requested
        revisions, re-checked after the last page. Anything else fails closed.
        """

        owner, repository, pull_request_id = self._coordinates(pull_request)
        endpoint = self._pull_request_endpoint(owner, repository, pull_request_id)
        self._require_live_revisions(endpoint, operation, requested_target, requested_head)
        files: list[ChangedFile] = []
        for page in self._paginated(
            f"{endpoint}/files",
            operation,
            ("repository_identifiers", "changed_file_list_request"),
        ):
            files.extend(self._changed_file(value) for value in page)
            if len(files) >= _PULL_FILES_LIMIT:
                raise GitHubError(
                    "GitHub changed-file list exceeds the provider listing limit"
                )
        self._require_live_revisions(endpoint, operation, requested_target, requested_head)
        return tuple(files)

    def _require_live_revisions(
        self, endpoint: str, operation: str, target: str, head: str
    ) -> None:
        payload = self._request_json(endpoint, operation, ("repository_identifiers",))
        live_head = self._metadata_revision(self._mapping(payload.get("head")).get("sha"), "head")
        live_base = self._metadata_revision(self._mapping(payload.get("base")).get("sha"), "base")
        if live_head is None or live_base is None:
            raise GitHubError(
                "GitHub compare changed-file list is incomplete and the live pull request "
                "cannot pin a complete listing"
            )
        if live_head != head:
            raise GitHubHeadMovedError(head, live_head or "")
        if live_base != target:
            raise GitHubError("GitHub pull request base moved since the review was pinned")

    def _paginated(
        self,
        endpoint: str,
        operation: str,
        categories: tuple[str, ...],
    ):
        """Yield each JSON list page, following only same-endpoint ``Link`` URLs."""

        params: dict[str, str | int] = {"per_page": _PAGE_SIZE}
        expected_path = f"{self._api_base_path}{endpoint}"
        seen_pages: set[str] = set()
        for _ in range(_MAX_PAGES):
            response = self._request(endpoint, operation, categories, params=params)
            try:
                page = response.json()
            except ValueError:
                raise GitHubError(f"GitHub {operation} returned invalid JSON") from None
            if not isinstance(page, list) or not all(isinstance(item, Mapping) for item in page):
                raise GitHubError(f"GitHub {operation} returned an unexpected response shape")
            yield page
            link = next_link(response)
            if link is None:
                return
            params = self._next_page_params(link, expected_path, operation)
            marker = str(params.get("page"))
            if marker in seen_pages:
                raise GitHubError(f"GitHub {operation} pagination repeated a page")
            seen_pages.add(marker)
        raise GitHubError(f"GitHub {operation} pagination exceeded its bound")

    def _next_page_params(
        self, link: str, expected_path: str, operation: str
    ) -> dict[str, str | int]:
        parsed = urlsplit(link)
        origin = f"{parsed.scheme.lower()}://{parsed.netloc.casefold()}"
        if (
            origin != self._api_origin.casefold()
            or parsed.path != expected_path
            or parsed.username
            or parsed.password
            or parsed.fragment
        ):
            raise GitHubError(f"GitHub {operation} pagination left the pinned endpoint")
        query = dict(parse_qsl(parsed.query, keep_blank_values=False))
        page = query.get("page", "")
        if not page.isascii() or not page.isdecimal() or set(query) - {"page", "per_page"}:
            raise GitHubError(f"GitHub {operation} pagination link is malformed")
        return {"per_page": _PAGE_SIZE, "page": int(page)}

    def _walk_tree(
        self, owner: str, repository: str, revision: str, operation: str
    ) -> tuple[str, ...]:
        """List a large tree one directory at a time, failing closed on any gap."""

        repository_endpoint = self._repository_endpoint(owner, repository)
        files: set[str] = set()
        omitted: list[str] = []
        pending: list[tuple[str, str]] = [("", revision)]
        requests = 0
        while pending:
            prefix, tree = pending.pop(0)
            if requests >= _MAX_TREE_REQUESTS:
                omitted.append(prefix or ".")
                continue
            requests += 1
            payload = self._request_json(
                f"{repository_endpoint}/git/trees/{tree}",
                operation,
                ("repository_identifiers", "repository_file_list_request"),
            )
            if payload.get("truncated"):
                omitted.append(prefix or ".")
                continue
            entries = payload.get("tree")
            if not isinstance(entries, list):
                raise GitHubError("GitHub tree response has no valid tree list")
            for entry in entries:
                if not isinstance(entry, Mapping):
                    continue
                kind = entry.get("type")
                if kind not in {"blob", "tree"}:
                    continue
                name = entry.get("path")
                if not isinstance(name, str) or not name or "/" in name:
                    raise GitHubError("GitHub tree entry has an invalid name")
                path = self._repository_file_path({"path": f"{prefix}{name}"})
                if kind == "blob":
                    files.add(path)
                    continue
                sha = entry.get("sha")
                if not isinstance(sha, str) or not _IMMUTABLE_REVISION.fullmatch(sha):
                    raise GitHubError("GitHub tree entry has no valid object id")
                pending.append((f"{path}/", sha))
        if omitted:
            raise GitHubListingTruncatedError(
                tuple(sorted(omitted))[:_MAX_OMITTED_PREFIXES]
            )
        return tuple(sorted(files))

    @classmethod
    def _validate_comparison_revisions(
        cls,
        payload: Mapping[str, Any],
        requested_target: str,
        requested_head: str,
        last_commit: Mapping[str, Any] | None,
    ) -> str:
        base_sha = cls._comparison_commit_sha(payload.get("base_commit"), "base commit")
        if base_sha != requested_target:
            raise GitHubError("GitHub comparison base commit does not match the request")
        merge_base_sha = cls._comparison_commit_sha(
            payload.get("merge_base_commit"), "merge base commit"
        )

        status = payload.get("status")
        if status not in {"ahead", "behind", "diverged", "identical"}:
            raise GitHubError("GitHub compare response has an invalid status")
        if status in {"behind", "identical"}:
            raise GitHubError(f"GitHub comparison status {status!r} has no PR diff")
        # GitHub's three-dot comparison is merge-base-to-head. For a diverged
        # PR the effective base is therefore older than the observed target tip.
        if (
            last_commit is None
            or cls._comparison_commit_sha(last_commit, "commit") != requested_head
        ):
            raise GitHubError("GitHub comparison head commit does not match the request")
        if status == "ahead" and merge_base_sha != requested_target:
            raise GitHubError("GitHub comparison merge base is inconsistent")
        if merge_base_sha == requested_head:
            raise GitHubError("GitHub comparison effective base equals the head")
        return merge_base_sha

    @staticmethod
    def _comparison_commit_sha(value: object, label: str) -> str:
        if not isinstance(value, Mapping):
            raise GitHubError(f"GitHub compare response has no valid {label}")
        sha = value.get("sha")
        if not isinstance(sha, str) or not _IMMUTABLE_REVISION.fullmatch(sha):
            raise GitHubError(f"GitHub compare response has no valid {label} SHA")
        return sha

    def _source_content(
        self,
        payload: Mapping[str, Any],
        repository_endpoint: str,
        operation: str,
    ) -> str:
        if payload.get("type") != "file":
            raise GitHubError("GitHub contents response is not a file")
        content = payload.get("content")
        if str(payload.get("encoding") or "") == "base64" and isinstance(content, str):
            return self._decode_base64(content)
        # Above the contents endpoint's inline limit GitHub returns the metadata
        # with an empty body; the blob endpoint still serves those by object id.
        sha = payload.get("sha")
        if not isinstance(sha, str) or not _SHA.fullmatch(sha):
            raise GitHubError("GitHub contents response has no file content")
        response = self._request(
            f"{repository_endpoint}/git/blobs/{sha}",
            operation,
            ("repository_identifiers", "source_file_request"),
            accept=_RAW_MEDIA_TYPE,
        )
        if "json" not in response.headers.get("content-type", "").casefold():
            return decode_text_content(response.content)
        try:
            blob = response.json()
        except ValueError:
            raise GitHubError("GitHub source response is invalid") from None
        if isinstance(blob, Mapping):
            body = blob.get("content")
            if str(blob.get("encoding") or "") == "base64" and isinstance(body, str):
                return self._decode_base64(body)
        raise GitHubError("GitHub source response has no file content")

    def _metadata(
        self,
        payload: Mapping[str, Any],
        url: str,
        owner: str,
        repository: str,
        pull_request_id: str,
    ) -> PRMetadata:
        response_id = str(payload.get("number", pull_request_id))
        if response_id != pull_request_id:
            raise GitHubError("GitHub response pull request number does not match the URL")
        head = self._mapping(payload.get("head"))
        base = self._mapping(payload.get("base"))
        user = self._mapping(payload.get("user"))
        return PRMetadata(
            url=url,
            repository=f"{owner}/{repository}",
            pull_request_id=response_id,
            title=str(payload.get("title") or ""),
            author=self._first_string(user.get("name"), user.get("login")),
            source_branch=self._branch(head),
            target_branch=self._branch(base),
            description=str(payload.get("body") or ""),
            source_revision=self._metadata_revision(head.get("sha"), "source"),
            target_revision=self._metadata_revision(base.get("sha"), "target"),
        )

    def _coordinates(self, pull_request: PRMetadata) -> tuple[str, str, str]:
        owner, repository, pull_request_id = self._parse_pull_request_url(pull_request.url)
        if pull_request.repository != f"{owner}/{repository}":
            raise ValueError("pull request repository does not match its URL")
        if pull_request.pull_request_id != pull_request_id:
            raise ValueError("pull request id does not match its URL")
        return owner, repository, pull_request_id

    def _parse_pull_request_url(self, url: str) -> tuple[str, str, str]:
        parsed = urlsplit(url)
        if (
            parsed.scheme.lower() != self._scheme
            or not parsed.hostname
            or parsed.hostname.casefold() != self._hostname
            or effective_port(parsed.scheme, parsed.port) != self._port
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("pull request URL is outside the configured GitHub base URL")
        segments = safe_url_segments(parsed.path)
        prefix = self._base_segments
        if len(segments) != len(prefix) + 4 or tuple(segments[: len(prefix)]) != prefix:
            raise ValueError("invalid GitHub pull request URL path")
        owner, repository, pulls, pull_request_id = segments[len(prefix) :]
        # Leading zeros would address the same pull request under a second URL,
        # and every id would stop matching the number GitHub echoes back.
        if (
            pulls != "pull"
            or not pull_request_id.isascii()
            or not pull_request_id.isdecimal()
            or pull_request_id.startswith("0")
        ):
            raise ValueError("invalid GitHub pull request URL path")
        return owner, repository, pull_request_id

    @staticmethod
    def _api_location(parsed: SplitResult) -> tuple[str, str, str]:
        """Return the REST origin, path prefix, and host for this deployment."""

        if parsed.hostname.casefold() in _DOT_COM_HOSTS:
            return _DOT_COM_API_ORIGIN, "", "api.github.com"
        base_path = "".join(
            f"/{quote(part, safe='')}" for part in safe_url_segments(parsed.path)
        )
        origin = f"{parsed.scheme.lower()}://{parsed.netloc}"
        return origin, f"{base_path}{_ENTERPRISE_API_PREFIX}", parsed.hostname.casefold()

    @staticmethod
    def _diff_revisions(
        pull_request: PRMetadata,
        base_revision: str | None,
        head_revision: str | None,
    ) -> tuple[str, str]:
        if base_revision is None and head_revision is None:
            base_revision = pull_request.target_revision
            head_revision = pull_request.source_revision
        elif base_revision is None or head_revision is None:
            raise GitHubError("base and head revisions are required together to fetch a diff")
        if not base_revision or not head_revision:
            raise GitHubError("base and head revisions are required to fetch a diff")
        if not _IMMUTABLE_REVISION.fullmatch(base_revision):
            raise GitHubError(
                "base revision must be a lowercase full 40 or 64 character SHA"
            )
        if not _IMMUTABLE_REVISION.fullmatch(head_revision):
            raise GitHubError(
                "head revision must be a lowercase full 40 or 64 character SHA"
            )
        return base_revision, head_revision

    @staticmethod
    def _revision(
        pull_request: PRMetadata, explicit_revision: str | None, purpose: str
    ) -> str:
        """Return an immutable commit id, defaulting legacy reads to the PR head."""

        revision = (
            explicit_revision
            if explicit_revision is not None
            else pull_request.source_revision
        )
        label = "revision" if explicit_revision is not None else "source revision"
        if explicit_revision is None and not revision:
            raise GitHubError(f"source revision is required to {purpose}")
        if not revision or not _IMMUTABLE_REVISION.fullmatch(revision):
            raise GitHubError(
                f"{label} must be a lowercase full 40 or 64 character SHA to {purpose}"
            )
        return revision

    @staticmethod
    def _metadata_revision(value: object, side: str) -> str | None:
        revision = GitHubProvider._optional_string(value)
        if revision is not None and not _IMMUTABLE_REVISION.fullmatch(revision):
            raise GitHubError(f"GitHub {side} revision is not a full immutable SHA")
        return revision

    @staticmethod
    def _decode_base64(value: str) -> str:
        try:
            data = base64.b64decode(value, validate=False)
        except (binascii.Error, ValueError):
            raise GitHubError("GitHub source response is not valid base64") from None
        return decode_text_content(data)

    @staticmethod
    def _diff_text(response: httpx.Response) -> str:
        # Asked for the diff media type, GitHub answers with the unified diff
        # itself; JSON back means it declined and there is no diff to return.
        if "json" in response.headers.get("content-type", "").casefold():
            raise GitHubError("GitHub diff response has no unified diff text")
        return response.text

    @staticmethod
    def _mapping(value: object) -> Mapping[str, Any]:
        return value if isinstance(value, Mapping) else {}

    @staticmethod
    def _first_string(*values: object) -> str:
        return next((value for value in values if isinstance(value, str) and value), "")

    @staticmethod
    def _optional_string(value: object) -> str | None:
        return value if isinstance(value, str) and value else None

    @classmethod
    def _branch(cls, ref: Mapping[str, Any]) -> str:
        value = cls._first_string(ref.get("ref"), ref.get("label"))
        return value.removeprefix("refs/heads/")

    @classmethod
    def _repository_file_path(cls, entry: Mapping[str, Any]) -> str:
        path = entry.get("path")
        if not isinstance(path, str) or not path:
            raise GitHubError("GitHub tree entry has no path")
        try:
            encoded_repository_path(path)
        except ValueError:
            raise GitHubError("GitHub tree response contains an unsafe path") from None
        return path

    @classmethod
    def _changed_file(cls, value: Mapping[str, Any]) -> ChangedFile:
        path = value.get("filename")
        if not isinstance(path, str) or not path:
            raise GitHubError("GitHub change entry has no path")
        status = _STATUSES.get(str(value.get("status", "modified")).casefold(), "modified")
        previous = value.get("previous_filename")
        old_path = previous if isinstance(previous, str) and previous else None
        return ChangedFile(path=path, status=status, old_path=old_path)

    @classmethod
    def _comment(cls, value: Mapping[str, Any]) -> ProviderComment:
        comment_id = value.get("id")
        if isinstance(comment_id, bool) or not isinstance(comment_id, int):
            raise GitHubError("GitHub comment entry has no valid id")
        user = cls._mapping(value.get("user"))
        body = value.get("body")
        return ProviderComment(
            id=str(comment_id),
            author=cls._first_string(user.get("login")),
            body=body if isinstance(body, str) else "",
        )

    @staticmethod
    def _repository_endpoint(owner: str, repository: str) -> str:
        return f"/repos/{quote(owner, safe='')}/{quote(repository, safe='')}"

    @classmethod
    def _pull_request_endpoint(
        cls, owner: str, repository: str, pull_request_id: str
    ) -> str:
        return f"{cls._repository_endpoint(owner, repository)}/pulls/{pull_request_id}"


class GitHubRevisionArtifactProvider:
    """Fetch GitHub's immutable tarball of one exact commit and store it opaquely.

    The REST tarball endpoint answers with a redirect to a short-lived download URL.
    Exactly one redirect is followed, and only when it stays on the deployment's own
    download host (``codeload.github.com`` for GitHub.com; the Enterprise Server host
    itself or its ``codeload.`` subdomain), over the same scheme, with the requested
    SHA in its path. The download request never carries this adapter's credential: the
    redirect URL is itself the time-limited grant. Any other redirect is refused.

    Like the Bitbucket provider, the host never extracts or parses the archive. It
    bounds the byte count while streaming and stores the bytes as a ``revision_archive``
    with ``PREFIXED_ARCHIVE_MEDIA_TYPE``; the sandbox extractor strips GitHub's single
    top-level directory and validates every member before anything runs.
    """

    def __init__(
        self,
        *,
        base_url: str = "https://github.com",
        recorder: Recorder,
        token: str | None = None,
        client: httpx.Client | None = None,
        bounds: ArchiveBounds | None = None,
        retry: RetryingSender | None = None,
    ) -> None:
        parsed = urlsplit(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("GitHub base_url must be an absolute HTTP(S) URL")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("GitHub base_url must not contain credentials, query, or fragment")
        self._scheme = parsed.scheme.lower()
        self._hostname = parsed.hostname.casefold()
        self._api_origin, self._api_base_path, api_host = GitHubProvider._api_location(parsed)
        if self._hostname in _DOT_COM_HOSTS:
            self._download_hosts = frozenset({_DOT_COM_CODELOAD_HOST})
            self._download_port: int | None = None
        else:
            self._download_hosts = frozenset({self._hostname, f"codeload.{self._hostname}"})
            self._download_port = effective_port(self._scheme, parsed.port)
        self._observer = AdapterObserver(recorder, "github", api_host)
        if client is None:
            if not token:
                raise ValueError("token is required when constructing the GitHub HTTP client")
            client = httpx.Client(headers={"Authorization": f"Bearer {token}"})
        self._client = client
        self._bounds = bounds or ArchiveBounds()
        self._retry = retry or RetryingSender()

    @property
    def hostname(self) -> str:
        return self._hostname

    def materialize_revision(
        self, source: SourceRevision, artifacts: ArtifactSink
    ) -> SourceRevision:
        operation = "materialize_revision"
        with self._observer.action(operation):
            owner, repository = self._repository_coordinates(source.repository)
            head = source.head_sha
            if not _IMMUTABLE_REVISION.fullmatch(head):
                raise RevisionArtifactError(
                    "head revision must be a lowercase full immutable SHA to fetch an archive"
                )
            endpoint = f"{GitHubProvider._repository_endpoint(owner, repository)}/tarball/{head}"
            url = f"{self._api_origin}{self._api_base_path}{endpoint}"
            self._egress(operation, url)
            archive = self._fetch_archive(url, head, operation)
            ref = artifacts.store(
                archive,
                media_type=PREFIXED_ARCHIVE_MEDIA_TYPE,
                classification="revision_archive",
            )
            return SourceRevision(
                repository=source.repository,
                base_sha=source.base_sha,
                head_sha=head,
                revision_artifact=ref,
            )

    def _egress(self, operation: str, url: str) -> None:
        byte_count, digest = content_fingerprint(url)
        self._observer.data_egress(
            operation,
            data_categories=("repository_identifiers", "revision_archive_request"),
            byte_count=byte_count,
            content_hash=digest,
        )

    def _fetch_archive(self, url: str, head: str, operation: str) -> bytes:
        request = self._client.build_request(
            "GET",
            url,
            headers={"Accept": _JSON_MEDIA_TYPE, "X-GitHub-Api-Version": _API_VERSION},
        )
        response = self._send(request, operation)
        try:
            if response.is_redirect:
                location = self._download_location(response, head, operation)
            else:
                return self._read_archive(response, head, operation)
        finally:
            response.close()
        # The download URL carries GitHub's own short-lived grant in its query; only
        # its query-free form reaches the event log, and only as a fingerprint.
        self._egress(operation, location.split("?", 1)[0])
        download = self._client.build_request("GET", location)
        download.headers.pop("Authorization", None)
        response = self._send(download, operation)
        try:
            if response.is_redirect:
                raise RevisionArtifactError(f"GitHub {operation} rejected a second redirect")
            return self._read_archive(response, head, operation)
        finally:
            response.close()

    def _send(self, request: httpx.Request, operation: str) -> httpx.Response:
        try:
            return self._retry.send(
                "GET",
                lambda: self._client.send(request, stream=True, follow_redirects=False),
            )
        except RetryExhausted as exc:
            raise _exhausted_error(operation, exc) from None
        except httpx.HTTPError as exc:
            raise RevisionArtifactError(
                f"GitHub {operation} failed ({type(exc).__name__})"
            ) from None

    def _download_location(self, response: httpx.Response, head: str, operation: str) -> str:
        location = response.headers.get("location", "")
        parsed = urlsplit(location)
        if (
            parsed.scheme.lower() != self._scheme
            or not parsed.hostname
            or parsed.hostname.casefold() not in self._download_hosts
            or effective_port(parsed.scheme, parsed.port) != self._download_port
            or parsed.username
            or parsed.password
            or parsed.fragment
            or head not in parsed.path
        ):
            raise RevisionArtifactError(
                f"GitHub {operation} rejected a redirect off the download host"
            )
        try:
            safe_url_segments(parsed.path)
        except ValueError:
            raise RevisionArtifactError(
                f"GitHub {operation} rejected an unsafe download path"
            ) from None
        return location

    def _read_archive(self, response: httpx.Response, head: str, operation: str) -> bytes:
        if response.is_error:
            error = _status_error(operation, response.status_code)
            if isinstance(error, ProviderAuthenticationError | ProviderRateLimitError):
                raise error
            raise RevisionArtifactError(str(error))
        content_type = response.headers.get("content-type", "").split(";")[0].strip().casefold()
        if content_type and content_type not in _ARCHIVE_CONTENT_TYPES:
            raise RevisionArtifactError(f"GitHub {operation} returned a non-archive content type")
        disposition = response.headers.get("content-disposition", "")
        if disposition and head[:7] not in disposition:
            raise RevisionArtifactError(
                f"GitHub {operation} archive does not identify the requested revision"
            )
        limit = self._bounds.max_compressed_bytes
        declared = response.headers.get("content-length")
        if declared is not None and declared.isdecimal() and int(declared) > limit:
            raise RevisionArtifactError(
                f"GitHub {operation} archive exceeds the compressed byte bound"
            )
        chunks: list[bytes] = []
        received = 0
        try:
            for chunk in response.iter_bytes(_ARCHIVE_CHUNK_BYTES):
                received += len(chunk)
                if received > limit:
                    raise RevisionArtifactError(
                        f"GitHub {operation} archive exceeds the compressed byte bound"
                    )
                chunks.append(chunk)
        except httpx.HTTPError as exc:
            raise RevisionArtifactError(
                f"GitHub {operation} failed ({type(exc).__name__})"
            ) from None
        archive = b"".join(chunks)
        if not archive:
            raise RevisionArtifactError(f"GitHub {operation} returned an empty archive")
        return archive

    @staticmethod
    def _repository_coordinates(repository: str) -> tuple[str, str]:
        segments = repository.split("/")
        if len(segments) != 2 or any(
            not segment or segment in {".", ".."} or "\\" in segment or "\x00" in segment
            for segment in segments
        ):
            raise RevisionArtifactError(
                "GitHub repository identity must be '<owner>/<repository>'"
            )
        return segments[0], segments[1]
