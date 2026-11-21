"""Synchronous Bitbucket Server/Data Center VCS adapter."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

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
    ProviderAuthenticationError,
    ProviderNotFoundError,
    ProviderPermissionError,
    ProviderRateLimitError,
    ProviderRetryExhaustedError,
)

from ._content import decode_text_content
from ._http import RetryExhausted, RetryingSender
from ._urls import authority, effective_port, encoded_repository_path, safe_url_segments
from .archive_policy import ARCHIVE_MEDIA_TYPE, ArchiveBounds
from .identity import ProviderComment, RepositoryIdentity
from .revision_artifact import RevisionArtifactError

_IMMUTABLE_REVISION = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_ARCHIVE_CONTENT_TYPES = ("application/x-tar", "application/octet-stream", "application/tar")
_ARCHIVE_CHUNK_BYTES = 1024 * 1024
_MAX_PAGES = 1_000
# Discussion is context, not the change: a few pages of the newest are enough.
_DISCUSSION_PAGES = 3


_SOURCE_ENVELOPE_KEYS = frozenset(
    {"content", "isLastPage", "limit", "nextPageStart", "size", "start"}
)


class BitbucketError(RuntimeError):
    """A sanitized Bitbucket request or response error."""


class BitbucketAuthenticationError(BitbucketError, ProviderAuthenticationError):
    """Bitbucket rejected the configured credential (HTTP 401)."""


class BitbucketPermissionError(BitbucketAuthenticationError, ProviderPermissionError):
    """Bitbucket refused the resource to a valid credential (HTTP 403)."""


class BitbucketNotFoundError(BitbucketError, ProviderNotFoundError):
    """Bitbucket reported the resource missing or invisible (HTTP 404)."""


class BitbucketRateLimitError(BitbucketError, ProviderRateLimitError):
    """Bitbucket kept rejecting a request at its rate limit."""


class BitbucketRetryExhaustedError(BitbucketError, ProviderRetryExhaustedError):
    """Bounded retries of a Bitbucket read ran out on transient failures."""


def _status_error(operation: str, status: int) -> BitbucketError:
    prefix = f"Bitbucket {operation}"
    if status == 401:
        return BitbucketAuthenticationError(f"{prefix} rejected authentication (HTTP 401)")
    if status == 403:
        return BitbucketPermissionError(f"{prefix} rejected authentication: forbidden (HTTP 403)")
    if status == 404:
        return BitbucketNotFoundError(f"{prefix} found no such resource (HTTP 404)")
    if status == 429:
        return BitbucketRateLimitError(f"Bitbucket {operation} reached its rate limit")
    return BitbucketError(f"Bitbucket {operation} failed with HTTP {status}")


def _exhausted_error(operation: str, exhausted: RetryExhausted) -> BitbucketError:
    if exhausted.reason == "rate_limited" or exhausted.status in {403, 429}:
        return BitbucketRateLimitError(f"Bitbucket {operation} reached its rate limit")
    return BitbucketRetryExhaustedError(
        f"Bitbucket {operation} kept failing transiently ({exhausted.reason})"
    )


class BitbucketProvider:
    """Implement the synchronous VCS port for Bitbucket Server/Data Center."""

    def __init__(
        self,
        *,
        base_url: str,
        recorder: Recorder,
        token: str | None = None,
        client: httpx.Client | None = None,
        retry: RetryingSender | None = None,
    ) -> None:
        parsed = urlsplit(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("Bitbucket base_url must be an absolute HTTP(S) URL")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("Bitbucket base_url must not contain credentials, query, or fragment")
        self._base_segments = safe_url_segments(parsed.path)
        self._scheme = parsed.scheme.lower()
        self._hostname = parsed.hostname.casefold()
        self._port = effective_port(self._scheme, parsed.port)
        self._origin = f"{self._scheme}://{parsed.netloc}"
        self._base_path = "".join(f"/{quote(part, safe='')}" for part in self._base_segments)
        self._observer = AdapterObserver(recorder, "bitbucket", parsed.hostname)
        if client is None:
            if not token:
                raise ValueError("token is required when constructing the Bitbucket HTTP client")
            client = httpx.Client(headers={"Authorization": f"Bearer {token}"})
        self._client = client
        self._retry = retry or RetryingSender()

    def repository_identity(self, url: str) -> RepositoryIdentity:
        """Return the one normalized identity every spelling of this PR URL maps to."""

        project, repository, _ = self._parse_pull_request_url(url)
        host = authority(self._scheme, self._hostname, self._port)
        base_path = "/".join(self._base_segments)
        if base_path:
            host = f"{host}/{base_path}"
        return RepositoryIdentity(
            provider="bitbucket_dc",
            host=host,
            repository=f"{project.upper()}/{repository.casefold()}",
        )

    def get_pull_request(self, url: str, context: OperationContext) -> PRMetadata:
        del context
        operation = "get_pull_request"
        with self._observer.action(operation):
            project, repository, pull_request_id = self._parse_pull_request_url(url)
            endpoint = self._pull_request_endpoint(project, repository, pull_request_id)
            payload = self._request_json(endpoint, operation, ("repository_identifiers",))
            return self._metadata(payload, url, project, repository, pull_request_id)

    def current_head_revision(
        self, pull_request: PRMetadata, context: OperationContext
    ) -> str:
        """Re-read the live PR head; pinned reads never follow it."""

        del context
        operation = "current_head_revision"
        with self._observer.action(operation):
            project, repository, pull_request_id = self._coordinates(pull_request)
            endpoint = self._pull_request_endpoint(project, repository, pull_request_id)
            payload = self._request_json(endpoint, operation, ("repository_identifiers",))
            head = self._metadata_revision(
                self._mapping(payload.get("fromRef")).get("latestCommit"), "head"
            )
            if head is None:
                raise BitbucketError("Bitbucket pull request response has no head revision")
            return head

    def list_comments(
        self, pull_request: PRMetadata, context: OperationContext
    ) -> tuple[ProviderComment, ...]:
        """Return every top-level PR comment from the paginated activity stream."""

        del context
        operation = "list_comments"
        with self._observer.action(operation):
            project, repository, pull_request_id = self._coordinates(pull_request)
            endpoint = (
                f"{self._pull_request_endpoint(project, repository, pull_request_id)}"
                "/activities"
            )
            comments: list[ProviderComment] = []
            seen_ids: set[str] = set()
            for values in self._pages(
                endpoint,
                operation,
                ("repository_identifiers", "comment_list_request"),
                {},
            ):
                for value in values:
                    if value.get("action") != "COMMENTED":
                        continue
                    comment = self._comment(self._mapping(value.get("comment")))
                    if comment.id not in seen_ids:
                        seen_ids.add(comment.id)
                        comments.append(comment)
            return tuple(comments)

    def get_discussion(
        self,
        pull_request: PRMetadata,
        context: OperationContext,
        *,
        max_comments: int,
        max_commits: int,
    ) -> PullRequestDiscussion:
        """The newest comments (inline ones with their anchor) and commits, bounded.

        Activities and commits both arrive newest first, so reading stops once enough
        are in hand; ``truncated`` says the pull request had more.
        """

        del context
        operation = "get_discussion"
        with self._observer.action(operation):
            project, repository, pull_request_id = self._coordinates(pull_request)
            endpoint = self._pull_request_endpoint(project, repository, pull_request_id)
            comments: list[PullRequestComment] = []
            truncated = False
            for page_number, values in enumerate(
                self._pages(
                    f"{endpoint}/activities",
                    operation,
                    ("repository_identifiers", "comment_list_request"),
                    {"limit": 50},
                )
            ):
                for value in values:
                    if value.get("action") == "COMMENTED":
                        anchor = self._mapping(value.get("commentAnchor"))
                        comments.extend(
                            self._discussion_comments(
                                self._mapping(value.get("comment")), anchor
                            )
                        )
                if len(comments) >= max_comments:
                    break
                if page_number + 1 >= _DISCUSSION_PAGES:
                    truncated = True
                    break
            commits: list[PullRequestCommit] = []
            for page_number, values in enumerate(
                self._pages(
                    f"{endpoint}/commits",
                    operation,
                    ("repository_identifiers", "commit_list_request"),
                    {"limit": 50},
                )
            ):
                for value in values:
                    revision = self._optional_string(value.get("id"))
                    message = value.get("message")
                    if revision and isinstance(message, str):
                        author = self._mapping(value.get("author"))
                        commits.append(
                            PullRequestCommit(
                                revision=revision,
                                message=message,
                                author=self._first_string(
                                    author.get("displayName"), author.get("name")
                                ),
                            )
                        )
                if len(commits) >= max_commits:
                    break
                if page_number + 1 >= _DISCUSSION_PAGES:
                    truncated = True
                    break
            truncated = truncated or len(comments) > max_comments or len(commits) > max_commits
            return PullRequestDiscussion(
                comments=tuple(comments[:max_comments]),
                commits=tuple(commits[:max_commits]),
                truncated=truncated,
            )

    @classmethod
    def _discussion_comments(
        cls, value: Mapping[str, Any], anchor: Mapping[str, Any]
    ) -> list[PullRequestComment]:
        """A comment and its replies, flattened, the replies sharing its anchor."""

        text = value.get("text")
        author = cls._mapping(value.get("author"))
        path = cls._optional_string(anchor.get("path"))
        line = anchor.get("line")
        found = [
            PullRequestComment(
                author=cls._first_string(
                    author.get("displayName"), author.get("slug"), author.get("name")
                ),
                body=text if isinstance(text, str) else "",
                path=path,
                line=line if isinstance(line, int) and not isinstance(line, bool) else None,
            )
        ]
        replies = value.get("comments")
        if isinstance(replies, list):
            for reply in replies:
                if isinstance(reply, Mapping):
                    found.extend(cls._discussion_comments(reply, anchor))
        return found

    def get_diff(
        self,
        pull_request: PRMetadata,
        context: OperationContext,
        *,
        base_revision: str | None = None,
        head_revision: str | None = None,
    ) -> RevisionDiff:
        del context
        operation = "get_diff"
        with self._observer.action(operation):
            project, repository, pull_request_id = self._coordinates(pull_request)
            target, head = self._diff_revisions(
                pull_request, base_revision, head_revision
            )
            repository_endpoint = self._repository_endpoint(project, repository)
            merge_base_payload = self._request_json(
                f"{repository_endpoint}/commits/{target}/merge-base",
                operation,
                ("repository_identifiers", "merge_base_request"),
                params={"otherCommitId": head},
            )
            merge_base = self._merge_base_revision(merge_base_payload, head)
            pull_request_endpoint = self._pull_request_endpoint(
                project, repository, pull_request_id
            )
            response = self._request(
                f"{pull_request_endpoint}/diff",
                operation,
                ("repository_identifiers", "diff_request"),
                params={"sinceId": merge_base, "untilId": head},
                accept="text/plain",
            )
            text = self._diff_text(response)
            files = self._changed_files(
                f"{repository_endpoint}/changes",
                operation,
                {"since": merge_base, "until": head},
            )
            return RevisionDiff(
                base_revision=merge_base,
                head_revision=head,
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
            project, repository, _ = self._coordinates(pull_request)
            requested_revision = self._revision(
                pull_request, revision, "list repository files"
            )
            endpoint = f"{self._repository_endpoint(project, repository)}/files"
            files: set[str] = set()
            start: int | None = None
            seen: set[int] = set()
            while True:
                params: dict[str, str | int] = {"at": requested_revision}
                if start is not None:
                    params["start"] = start
                page = self._request_json(
                    endpoint,
                    operation,
                    ("repository_identifiers", "repository_file_list_request"),
                    params=params,
                )
                values = page.get("values")
                if not isinstance(values, list):
                    raise BitbucketError("Bitbucket files response has no valid values list")
                files.update(self._repository_file_path(value) for value in values)
                if page.get("isLastPage", True):
                    break
                next_start = page.get("nextPageStart")
                if next_start is None:
                    break
                if not isinstance(next_start, int) or next_start in seen:
                    raise BitbucketError("invalid Bitbucket files pagination response")
                seen.add(next_start)
                start = next_start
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
            project, repository, _ = self._coordinates(pull_request)
            requested_revision = self._revision(
                pull_request, revision, "fetch a source file"
            )
            encoded_path = encoded_repository_path(path)
            endpoint = self._repository_endpoint(project, repository)
            params: dict[str, str | int] = {"at": requested_revision}
            chunks: list[str] = []
            start: int | None = None
            seen: set[int] = set()
            while True:
                if start is not None:
                    params["start"] = start
                response = self._request(
                    f"{endpoint}/raw/{encoded_path}",
                    operation,
                    ("repository_identifiers", "source_file_request"),
                    params=params,
                    accept="text/plain",
                )
                chunk, page = self._source_chunk(response)
                chunks.append(chunk)
                if page is None or page.get("isLastPage", True):
                    break
                next_start = page.get("nextPageStart")
                if next_start is None:
                    break
                if not isinstance(next_start, int) or next_start in seen:
                    raise BitbucketError("invalid Bitbucket source pagination response")
                seen.add(next_start)
                start = next_start
            return SourceFile(
                path=path, content="".join(chunks), revision=requested_revision
            )

    def _request(
        self,
        endpoint: str,
        operation: str,
        categories: tuple[str, ...],
        *,
        params: Mapping[str, str | int] | None = None,
        accept: str | None = None,
    ) -> httpx.Response:
        url = f"{self._origin}{self._base_path}{endpoint}"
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
        headers = {"Accept": accept} if accept else None
        try:
            response = self._retry.send(
                "GET",
                lambda: self._client.get(
                    url,
                    params=params,
                    headers=headers,
                    follow_redirects=False,
                ),
            )
        except RetryExhausted as exc:
            raise _exhausted_error(operation, exc) from None
        except httpx.HTTPError as exc:
            raise BitbucketError(f"Bitbucket {operation} failed ({type(exc).__name__})") from None
        if response.is_redirect:
            raise BitbucketError(f"Bitbucket {operation} rejected an HTTP redirect")
        if response.is_error:
            raise _status_error(operation, response.status_code)
        return response

    def _request_json(
        self,
        endpoint: str,
        operation: str,
        categories: tuple[str, ...],
        *,
        params: Mapping[str, str | int] | None = None,
    ) -> Mapping[str, Any]:
        response = self._request(endpoint, operation, categories, params=params)
        try:
            payload = response.json()
        except ValueError:
            raise BitbucketError(f"Bitbucket {operation} returned invalid JSON") from None
        if not isinstance(payload, Mapping):
            raise BitbucketError(f"Bitbucket {operation} returned an unexpected response shape")
        return payload

    def _changed_files(
        self,
        endpoint: str,
        operation: str,
        revisions: Mapping[str, str | int],
    ) -> tuple[ChangedFile, ...]:
        files: list[ChangedFile] = []
        for values in self._pages(
            endpoint,
            operation,
            ("repository_identifiers", "changed_file_list_request"),
            revisions,
            label="changes",
        ):
            files.extend(self._changed_file(value) for value in values)
        return tuple(files)

    def _pages(
        self,
        endpoint: str,
        operation: str,
        categories: tuple[str, ...],
        base_params: Mapping[str, str | int],
        *,
        label: str = "paged",
    ):
        """Yield each page's ``values`` until ``isLastPage``, refusing loops and gaps."""

        start: int | None = None
        seen: set[int] = set()
        for _ in range(_MAX_PAGES):
            params = dict(base_params)
            if start is not None:
                params["start"] = start
            page = self._request_json(endpoint, operation, categories, params=params)
            values = page.get("values", page.get("changes", ()))
            if not isinstance(values, list) or not all(
                isinstance(value, Mapping) for value in values
            ):
                raise BitbucketError(f"Bitbucket {label} response has no valid values list")
            yield values
            is_last_page = page.get("isLastPage")
            if not isinstance(is_last_page, bool):
                raise BitbucketError(f"invalid Bitbucket {label} pagination response")
            if is_last_page:
                return
            next_start = page.get("nextPageStart")
            # Stash sends isLastPage:false with nextPageStart:null on a final short page.
            if next_start is None:
                return
            if (
                isinstance(next_start, bool)
                or not isinstance(next_start, int)
                or next_start < 0
                or next_start in seen
            ):
                raise BitbucketError(f"invalid Bitbucket {label} pagination response")
            seen.add(next_start)
            start = next_start
        raise BitbucketError(f"Bitbucket {label} pagination exceeded its bound")

    def _metadata(
        self,
        payload: Mapping[str, Any],
        url: str,
        project: str,
        repository: str,
        pull_request_id: str,
    ) -> PRMetadata:
        response_id = str(payload.get("id", pull_request_id))
        if response_id != pull_request_id:
            raise BitbucketError("Bitbucket response pull request id does not match the URL")
        source = self._mapping(payload.get("fromRef"))
        target = self._mapping(payload.get("toRef"))
        author = self._mapping(payload.get("author"))
        author_user = self._mapping(author.get("user"))
        return PRMetadata(
            url=url,
            repository=f"{project}/{repository}",
            pull_request_id=response_id,
            title=str(payload.get("title") or ""),
            author=self._first_string(
                author_user.get("displayName"),
                author.get("displayName"),
                author_user.get("name"),
                author.get("name"),
                author_user.get("slug"),
            ),
            source_branch=self._branch(source),
            target_branch=self._branch(target),
            description=str(payload.get("description") or ""),
            source_revision=self._metadata_revision(source.get("latestCommit"), "source"),
            target_revision=self._metadata_revision(target.get("latestCommit"), "target"),
        )

    def _coordinates(self, pull_request: PRMetadata) -> tuple[str, str, str]:
        project, repository, pull_request_id = self._parse_pull_request_url(pull_request.url)
        if pull_request.repository != f"{project}/{repository}":
            raise ValueError("pull request repository does not match its URL")
        if pull_request.pull_request_id != pull_request_id:
            raise ValueError("pull request id does not match its URL")
        return project, repository, pull_request_id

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
            raise ValueError("pull request URL is outside the configured Bitbucket base URL")
        segments = safe_url_segments(parsed.path)
        prefix = (*self._base_segments, "projects")
        if len(segments) != len(prefix) + 5 or tuple(segments[: len(prefix)]) != prefix:
            raise ValueError("invalid Bitbucket pull request URL path")
        project, repos, repository, pull_requests, pull_request_id = segments[len(prefix) :]
        if repos != "repos" or pull_requests != "pull-requests" or not pull_request_id.isdecimal():
            raise ValueError("invalid Bitbucket pull request URL path")
        return project, repository, pull_request_id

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
            raise BitbucketError(
                "base and head revisions are required together to fetch a diff"
            )
        if not base_revision or not head_revision:
            raise BitbucketError("base and head revisions are required to fetch a diff")
        if not _IMMUTABLE_REVISION.fullmatch(base_revision):
            raise BitbucketError(
                "base revision must be a lowercase full 40 or 64 character SHA"
            )
        if not _IMMUTABLE_REVISION.fullmatch(head_revision):
            raise BitbucketError(
                "head revision must be a lowercase full 40 or 64 character SHA"
            )
        return base_revision, head_revision

    @staticmethod
    def _merge_base_revision(payload: Mapping[str, Any], head_revision: str) -> str:
        merge_base = payload.get("id")
        if not isinstance(merge_base, str) or not _IMMUTABLE_REVISION.fullmatch(
            merge_base
        ):
            raise BitbucketError("Bitbucket merge-base response has no valid full SHA id")
        if merge_base == head_revision:
            raise BitbucketError("Bitbucket merge base equals the head revision")
        return merge_base

    @staticmethod
    def _revision(
        pull_request: PRMetadata, explicit_revision: str | None, purpose: str
    ) -> str:
        revision = (
            explicit_revision
            if explicit_revision is not None
            else pull_request.source_revision
        )
        label = "revision" if explicit_revision is not None else "source revision"
        if explicit_revision is None and not revision:
            raise BitbucketError(f"source revision is required to {purpose}")
        if not revision or not _IMMUTABLE_REVISION.fullmatch(revision):
            raise BitbucketError(
                f"{label} must be a lowercase full 40 or 64 character SHA to {purpose}"
            )
        return revision

    @staticmethod
    def _metadata_revision(value: object, side: str) -> str | None:
        revision = BitbucketProvider._optional_string(value)
        if revision is not None and not _IMMUTABLE_REVISION.fullmatch(revision):
            raise BitbucketError(f"Bitbucket {side} revision is not a full immutable SHA")
        return revision

    @staticmethod
    def _mapping(value: object) -> Mapping[str, Any]:
        return value if isinstance(value, Mapping) else {}

    @staticmethod
    def _first_string(*values: object) -> str:
        return next((value for value in values if isinstance(value, str)), "")

    @staticmethod
    def _optional_string(value: object) -> str | None:
        return value if isinstance(value, str) and value else None

    @classmethod
    def _branch(cls, ref: Mapping[str, Any]) -> str:
        value = cls._first_string(ref.get("displayId"), ref.get("id"))
        return value.removeprefix("refs/heads/")

    @classmethod
    def _path(cls, value: object) -> str:
        if isinstance(value, str):
            return value
        if isinstance(value, Mapping):
            text = value.get("toString")
            if isinstance(text, str):
                return text
            components = value.get("components")
            if isinstance(components, list) and all(isinstance(item, str) for item in components):
                return "/".join(components)
            path = value.get("path")
            if isinstance(path, (str, Mapping)):
                return cls._path(path)
            name = value.get("name")
            if isinstance(name, str):
                return name
        return ""

    @classmethod
    def _repository_file_path(cls, value: object) -> str:
        path = cls._path(value)
        try:
            encoded_repository_path(path)
        except ValueError:
            raise BitbucketError("Bitbucket files response contains an unsafe path") from None
        return path

    @classmethod
    def _changed_file(cls, value: Mapping[str, Any]) -> ChangedFile:
        change_type = str(value.get("type", "MODIFY")).upper()
        statuses = {
            "ADD": "added",
            "ADDED": "added",
            "DELETE": "deleted",
            "DELETED": "deleted",
            "MOVE": "renamed",
            "RENAME": "renamed",
            "COPY": "copied",
        }
        status = statuses.get(change_type, "modified")
        path = cls._path(value.get("path") or value.get("destination"))
        old_path = cls._path(value.get("srcPath") or value.get("source")) or None
        if not path:
            raise BitbucketError("Bitbucket change entry has no path")
        return ChangedFile(path=path, status=status, old_path=old_path)

    @classmethod
    def _comment(cls, value: Mapping[str, Any]) -> ProviderComment:
        comment_id = value.get("id")
        if isinstance(comment_id, bool) or not isinstance(comment_id, int):
            raise BitbucketError("Bitbucket comment entry has no valid id")
        author = cls._mapping(value.get("author"))
        version = value.get("version")
        text = value.get("text")
        return ProviderComment(
            id=str(comment_id),
            author=cls._first_string(author.get("slug"), author.get("name")),
            body=text if isinstance(text, str) else "",
            version=version if isinstance(version, int) and not isinstance(version, bool) else None,
        )

    @staticmethod
    def _diff_text(response: httpx.Response) -> str:
        content_type = response.headers.get("content-type", "")
        if "json" not in content_type.casefold():
            return response.text
        try:
            payload = response.json()
        except ValueError:
            raise BitbucketError("Bitbucket diff response is invalid") from None
        if isinstance(payload, str):
            return payload
        if isinstance(payload, Mapping):
            for key in ("diff", "text", "content"):
                value = payload.get(key)
                if isinstance(value, str):
                    return value
        raise BitbucketError("Bitbucket diff response has no unified diff text")

    @staticmethod
    def _source_chunk(response: httpx.Response) -> tuple[str, Mapping[str, Any] | None]:
        content_type = response.headers.get("content-type", "")
        if "json" not in content_type.casefold():
            return decode_text_content(response.content), None
        try:
            payload = response.json()
        except ValueError:
            raise BitbucketError("Bitbucket source response is invalid") from None
        # The raw endpoint serves a .json file under its own JSON content type, so a
        # body without the paged-source envelope is the file itself.
        if not isinstance(payload, Mapping) or not (
            "lines" in payload
            or (isinstance(payload.get("content"), str) and set(payload) <= _SOURCE_ENVELOPE_KEYS)
        ):
            return decode_text_content(response.content), None
        if isinstance(payload, Mapping):
            direct = payload.get("content")
            if isinstance(direct, str):
                return direct, payload
            lines_value = payload.get("lines", ())
            if isinstance(lines_value, Mapping):
                lines_page = lines_value
                lines = lines_value.get("values", ())
            else:
                lines_page = payload
                lines = lines_value
            if isinstance(lines, list):
                text_lines = [
                    str(line.get("text", "")) if isinstance(line, Mapping) else str(line)
                    for line in lines
                ]
                suffix = "\n" if text_lines else ""
                return "\n".join(text_lines) + suffix, lines_page
        raise BitbucketError("Bitbucket source response has no file content")

    @staticmethod
    def _repository_endpoint(project: str, repository: str) -> str:
        project_segment = quote(project, safe="")
        repository_segment = quote(repository, safe="")
        return f"/rest/api/1.0/projects/{project_segment}/repos/{repository_segment}"

    @classmethod
    def _pull_request_endpoint(cls, project: str, repository: str, pull_request_id: str) -> str:
        return f"{cls._repository_endpoint(project, repository)}/pull-requests/{pull_request_id}"


class BitbucketRevisionArtifactProvider:
    """Fetch the immutable archive of one exact commit and store it opaquely.

    The host never extracts or parses the tar: it only bounds the byte count while
    streaming and hands the bytes to the artifact sink as a ``revision_archive``.
    Validation and extraction happen inside the disposable sandbox.
    """

    def __init__(
        self,
        *,
        base_url: str,
        recorder: Recorder,
        token: str | None = None,
        client: httpx.Client | None = None,
        bounds: ArchiveBounds | None = None,
        retry: RetryingSender | None = None,
    ) -> None:
        parsed = urlsplit(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("Bitbucket base_url must be an absolute HTTP(S) URL")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("Bitbucket base_url must not contain credentials, query, or fragment")
        base_segments = safe_url_segments(parsed.path)
        self._origin = f"{parsed.scheme.lower()}://{parsed.netloc}"
        self._base_path = "".join(f"/{quote(part, safe='')}" for part in base_segments)
        self._observer = AdapterObserver(recorder, "bitbucket", parsed.hostname)
        if client is None:
            if not token:
                raise ValueError("token is required when constructing the Bitbucket HTTP client")
            client = httpx.Client(headers={"Authorization": f"Bearer {token}"})
        self._client = client
        self._bounds = bounds or ArchiveBounds()
        self._retry = retry or RetryingSender()

    def materialize_revision(
        self, source: SourceRevision, artifacts: ArtifactSink
    ) -> SourceRevision:
        operation = "materialize_revision"
        with self._observer.action(operation):
            project, repository = self._repository_coordinates(source.repository)
            head = source.head_sha
            if not _IMMUTABLE_REVISION.fullmatch(head):
                raise RevisionArtifactError(
                    "head revision must be a lowercase full immutable SHA to fetch an archive"
                )
            endpoint = f"{BitbucketProvider._repository_endpoint(project, repository)}/archive"
            params = {"at": head, "format": "tar"}
            url = f"{self._origin}{self._base_path}{endpoint}"
            byte_count, digest = content_fingerprint(
                url + "?" + urlencode(sorted(params.items()))
            )
            self._observer.data_egress(
                operation,
                data_categories=("repository_identifiers", "revision_archive_request"),
                byte_count=byte_count,
                content_hash=digest,
            )
            archive = self._fetch_archive(url, params, head, operation)
            ref = artifacts.store(
                archive, media_type=ARCHIVE_MEDIA_TYPE, classification="revision_archive"
            )
            return SourceRevision(
                repository=source.repository,
                base_sha=source.base_sha,
                head_sha=head,
                revision_artifact=ref,
            )

    def _fetch_archive(
        self, url: str, params: Mapping[str, str], head: str, operation: str
    ) -> bytes:
        limit = self._bounds.max_compressed_bytes
        request = self._client.build_request(
            "GET",
            url,
            params=params,
            headers={"Accept": "application/x-tar, application/octet-stream"},
        )
        try:
            response = self._retry.send(
                "GET",
                lambda: self._client.send(request, stream=True, follow_redirects=False),
            )
        except RetryExhausted as exc:
            raise _exhausted_error(operation, exc) from None
        except httpx.HTTPError as exc:
            raise RevisionArtifactError(
                f"Bitbucket {operation} failed ({type(exc).__name__})"
            ) from None
        try:
            try:
                if response.is_redirect:
                    raise RevisionArtifactError(
                        f"Bitbucket {operation} rejected an HTTP redirect"
                    )
                response.raise_for_status()
                self._check_archive_headers(response, head, operation)
                declared = response.headers.get("content-length")
                if declared is not None and declared.isdecimal() and int(declared) > limit:
                    raise RevisionArtifactError(
                        f"Bitbucket {operation} archive exceeds the compressed byte bound"
                    )
                chunks: list[bytes] = []
                received = 0
                for chunk in response.iter_bytes(_ARCHIVE_CHUNK_BYTES):
                    received += len(chunk)
                    if received > limit:
                        raise RevisionArtifactError(
                            f"Bitbucket {operation} archive exceeds the compressed byte bound"
                        )
                    chunks.append(chunk)
            finally:
                response.close()
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            error = _status_error(operation, status)
            if isinstance(error, ProviderAuthenticationError | ProviderRateLimitError):
                raise error from None
            raise RevisionArtifactError(
                f"Bitbucket {operation} failed with HTTP {status}"
            ) from None
        except httpx.HTTPError as exc:
            raise RevisionArtifactError(
                f"Bitbucket {operation} failed ({type(exc).__name__})"
            ) from None
        archive = b"".join(chunks)
        if not archive:
            raise RevisionArtifactError(f"Bitbucket {operation} returned an empty archive")
        return archive

    @staticmethod
    def _check_archive_headers(response: httpx.Response, head: str, operation: str) -> None:
        content_type = response.headers.get("content-type", "").split(";")[0].strip().casefold()
        if content_type and content_type not in _ARCHIVE_CONTENT_TYPES:
            raise RevisionArtifactError(
                f"Bitbucket {operation} returned a non-archive content type"
            )
        disposition = response.headers.get("content-disposition", "")
        if disposition and head[:7] not in disposition:
            raise RevisionArtifactError(
                f"Bitbucket {operation} archive does not identify the requested revision"
            )

    @staticmethod
    def _repository_coordinates(repository: str) -> tuple[str, str]:
        segments = repository.split("/")
        if len(segments) != 2 or any(
            not segment or segment in {".", ".."} or "\\" in segment or "\x00" in segment
            for segment in segments
        ):
            raise RevisionArtifactError(
                "Bitbucket repository identity must be '<project>/<repository>'"
            )
        return segments[0], segments[1]
