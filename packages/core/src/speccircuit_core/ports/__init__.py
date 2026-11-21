"""Synchronous capability ports implemented by fixture or external adapters."""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar, Protocol, runtime_checkable

from pydantic import JsonValue

from speccircuit_core.models import (
    Documentation,
    Issue,
    KnowledgeNote,
    KnowledgeRef,
    LLMRequest,
    LLMTurn,
    Notification,
    OperationContext,
    PRMetadata,
    PullRequestDiscussion,
    RevisionDiff,
    SourceFile,
)


class ProviderAccessError(RuntimeError):
    """A provider refused a read for this credential: 401, 403, or 404.

    ``category`` is a fixed, sanitized label a caller can record or branch on (for
    example to mark a repository attachment ``access_lost``) without parsing messages.
    """

    category: ClassVar[str] = "access_denied"


class ProviderAuthenticationError(ProviderAccessError):
    """A provider rejected the configured credential or its authorization."""

    category: ClassVar[str] = "unauthenticated"


class ProviderPermissionError(ProviderAuthenticationError):
    """The credential is valid but lacks permission for the resource (HTTP 403).

    It stays a ``ProviderAuthenticationError`` so callers written before the split keep
    treating a forbidden read as an authorization failure.
    """

    category: ClassVar[str] = "forbidden"


class ProviderNotFoundError(ProviderAccessError):
    """The resource does not exist or is invisible to this credential (HTTP 404)."""

    category: ClassVar[str] = "not_found"


class TransientProviderError(RuntimeError):
    """A port call failed in a way an identical later call may survive.

    Adapters translate their client's connection, timeout, and overload failures
    into this so a caller can bound its own retries against the port instead of
    against a vendor's exception tree -- and so a dropped connection stays
    distinguishable from a rejected request.
    """


class ProviderRateLimitError(TransientProviderError):
    """A provider explicitly rejected a call because its rate limit was reached."""


class ProviderRetryExhaustedError(TransientProviderError):
    """Bounded retries of an idempotent read ran out on transient failures."""


class HeadMovedError(RuntimeError):
    """The pull request head moved away from the revision a review is pinned to.

    Reads stay pinned to ``expected``; the adapter never silently follows ``observed``.
    """

    def __init__(self, expected: str, observed: str) -> None:
        super().__init__("pull request head moved since the review was pinned")
        self.expected = expected
        self.observed = observed


class BinaryContentError(ValueError):
    """A requested file is binary and was not decoded as text.

    ``reason`` is ``nul_byte`` or ``invalid_utf8``. The content itself is never kept.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(f"file content is binary ({reason})")
        self.reason = reason


class RepositoryListingTruncatedError(RuntimeError):
    """A provider could not list a revision completely; the listing failed closed.

    ``omitted_prefixes`` names the repository directories that stayed unlisted, so a
    caller can record them as omitted paths instead of treating the listing as whole.
    """

    def __init__(self, omitted_prefixes: tuple[str, ...]) -> None:
        super().__init__("repository listing is incomplete")
        self.omitted_prefixes = omitted_prefixes


@runtime_checkable
class LlmProvider(Protocol):
    def complete(self, request: LLMRequest, context: OperationContext) -> LLMTurn: ...


@runtime_checkable
class PackageRegistry(Protocol):
    """Read-only access to published third-party package archives.

    ``package_files`` returns the text files of one exact ``name@version`` keyed by
    their path inside the package (``dist/index.js``, ``package.json``); binary members
    are omitted. It raises ``LookupError`` when the package or version is unknown.
    """

    def package_files(
        self, name: str, version: str, context: OperationContext
    ) -> Mapping[str, str]: ...


@runtime_checkable
class RepositoryComparison(Protocol):
    """Read-only comparison operations bound to one selected repository root."""

    def resolve_ref(self, ref: str) -> str: ...

    def merge_base(self, base_sha: str, head_sha: str) -> str: ...

    def diff(self, base_sha: str, head_sha: str) -> RevisionDiff: ...

    def list_files(self, revision: str) -> tuple[str, ...]: ...

    def read_file(self, revision: str, path: str) -> SourceFile: ...


@runtime_checkable
class VcsProvider(Protocol):
    def get_pull_request(self, url: str, context: OperationContext) -> PRMetadata: ...

    def get_diff(
        self,
        pull_request: PRMetadata,
        context: OperationContext,
        *,
        base_revision: str | None = None,
        head_revision: str | None = None,
    ) -> RevisionDiff:
        """Return the provider-effective immutable comparison and its revisions."""
        ...

    def list_repository_files(
        self,
        pull_request: PRMetadata,
        context: OperationContext,
        *,
        revision: str | None = None,
    ) -> tuple[str, ...]: ...

    def get_file(
        self,
        pull_request: PRMetadata,
        path: str,
        context: OperationContext,
        *,
        revision: str | None = None,
    ) -> SourceFile: ...


@runtime_checkable
class PullRequestHeadSource(Protocol):
    """Re-read a pull request's live head without changing what a review is pinned to."""

    def current_head_revision(
        self, pull_request: PRMetadata, context: OperationContext
    ) -> str: ...


@runtime_checkable
class PullRequestDiscussionSource(Protocol):
    """Read a pull request's commit messages and comments, the newest first kept."""

    def get_discussion(
        self,
        pull_request: PRMetadata,
        context: OperationContext,
        *,
        max_comments: int,
        max_commits: int,
    ) -> PullRequestDiscussion: ...


def ensure_head_unchanged(
    provider: PullRequestHeadSource,
    pull_request: PRMetadata,
    context: OperationContext,
) -> str:
    """Return the pinned head, or raise ``HeadMovedError`` if the live head differs."""

    expected = pull_request.source_revision
    if not expected:
        raise ValueError("pull request has no pinned source revision to compare")
    observed = provider.current_head_revision(pull_request, context)
    if observed != expected:
        raise HeadMovedError(expected, observed)
    return expected


@runtime_checkable
class KnowledgeStore(Protocol):
    def write(self, note: KnowledgeNote, context: OperationContext) -> KnowledgeRef: ...

    def get(self, key: str, context: OperationContext) -> KnowledgeNote | None: ...

    def search(
        self, query: str, context: OperationContext, *, limit: int = 10
    ) -> tuple[KnowledgeRef, ...]: ...


@runtime_checkable
class DocsProvider(Protocol):
    def search(
        self, query: str, context: OperationContext, *, limit: int = 10
    ) -> tuple[Documentation, ...]: ...


@runtime_checkable
class IssueTracker(Protocol):
    def get_issue(self, key: str, context: OperationContext) -> Issue | None: ...


@runtime_checkable
class NotificationSink(Protocol):
    def notify(self, notification: Notification, context: OperationContext) -> None: ...


@runtime_checkable
class Orchestrator(Protocol):
    def start(
        self,
        flow_name: str,
        inputs: Mapping[str, JsonValue],
        context: OperationContext,
    ) -> str: ...

    def resume(
        self,
        run_id: str,
        decision: str,
        context: OperationContext,
        *,
        adjustments: Mapping[str, JsonValue] | None = None,
    ) -> str: ...


LLMProvider = LlmProvider
LLMClient = LlmProvider
VCSProvider = VcsProvider

__all__ = [
    "BinaryContentError",
    "DocsProvider",
    "HeadMovedError",
    "IssueTracker",
    "KnowledgeStore",
    "LLMClient",
    "LLMProvider",
    "LlmProvider",
    "NotificationSink",
    "Orchestrator",
    "ProviderAccessError",
    "ProviderAuthenticationError",
    "ProviderNotFoundError",
    "ProviderPermissionError",
    "ProviderRateLimitError",
    "ProviderRetryExhaustedError",
    "PackageRegistry",
    "PullRequestDiscussionSource",
    "PullRequestHeadSource",
    "RepositoryComparison",
    "RepositoryListingTruncatedError",
    "TransientProviderError",
    "VCSProvider",
    "VcsProvider",
    "ensure_head_unchanged",
]
