"""GitHub publication: check runs and one edit-in-place PR comment.

Writes use a GitHub App installation token (``GitHubAppAuth``); the review read token is
never used here. Every upsert looks before it writes, so a retry after the provider
accepted a write but before the caller recorded it updates the same object:

* check runs are found on the target head commit by ``external_id`` *and* owning App ID;
* the comment is found by its hidden ``<!-- speccircuit:{marker} -->`` line *and* by being
  authored through this App; comments written by anyone else are never edited.

Only GETs are retried. Payloads over GitHub's limits are refused, never truncated here
(the program bounds and truncates payloads explicitly before calling).
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

import httpx

from speccircuit_core.program import ProviderObjectRef, PublicationPayload, PublicationTarget
from speccircuit_program.ports import PublicationProviderError

from .._http import RetryingSender, next_link
from ._client import (
    PinnedClient,
    api_location,
    require_identifier,
    require_revision,
    segment,
)
from .github_app_auth import GitHubAppAuth

_DOT_COM_HOSTS = {"github.com", "www.github.com"}
_DOT_COM_API_ORIGIN = "https://api.github.com"
_ENTERPRISE_API_PREFIX = "/api/v3"
_API_VERSION = "2022-11-28"
MAX_CHECK_TEXT = 65_535
MAX_CHECK_TITLE = 1_000
MAX_COMMENT = 65_536
CHECK_NAMES: dict[str, str] = {
    "comparison_report": "SpecCircuit behavior comparison",
    "protected_requirements": "SpecCircuit protected requirements",
}
SUPERSEDED_PREFIX = "Superseded: "
MARKER_PREFIX = "<!-- speccircuit:"


def comment_marker_line(marker: str) -> str:
    return f"{MARKER_PREFIX}{require_identifier(marker, 'comment marker')} -->"


def is_owned_marker(body: str) -> bool:
    return body.startswith(MARKER_PREFIX)


class GitHubPublicationAdapter:
    """``PublicationPort`` for github.com and GitHub Enterprise Server."""

    provider_kind = "github"

    def __init__(
        self,
        *,
        base_url: str,
        app_id: str,
        private_key_path: str,
        client: httpx.Client | None = None,
        retry: RetryingSender | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        scheme, netloc, host, base_path = api_location(base_url, "GitHub")
        if host in _DOT_COM_HOSTS:
            if base_path:
                raise ValueError("github.com base_url must not carry a path")
            origin, api_base, self.host = _DOT_COM_API_ORIGIN, "", "github.com"
        else:
            if base_path:
                raise ValueError(
                    "GitHub Enterprise publication requires a base_url without a context path"
                )
            origin, api_base, self.host = f"{scheme}://{netloc}", _ENTERPRISE_API_PREFIX, host
        self._client = client or httpx.Client(timeout=30.0)
        self._api = PinnedClient(
            origin=origin,
            base_path=api_base,
            provider="GitHub",
            client=self._client,
            retry=retry or RetryingSender(),
        )
        self.auth = GitHubAppAuth(
            app_id=app_id, private_key_path=private_key_path, api=self._api, clock=clock
        )
        self._clock = clock

    def __repr__(self) -> str:
        return f"GitHubPublicationAdapter(host={self.host!r}, app_id={self.auth.app_id})"

    # Destination ---------------------------------------------------------------------
    def _coordinates(self, target: PublicationTarget) -> tuple[str, str]:
        target = PublicationTarget.model_validate(target)
        repository = target.repository
        if repository.provider_kind != self.provider_kind or repository.host != self.host:
            raise PublicationProviderError(
                "destination_refused", "publication target is not on this GitHub deployment"
            )
        parts = repository.repository_key.split("/")
        if len(parts) != 2:
            raise PublicationProviderError(
                "destination_refused", "GitHub repository key must be owner/name"
            )
        return parts[0], parts[1]

    def _headers(self, owner: str, repository: str) -> dict[str, str]:
        token = self.auth.installation_token(owner, repository)
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": _API_VERSION,
        }

    def _repo(self, owner: str, repository: str) -> str:
        return f"/repos/{segment(owner)}/{segment(repository)}"

    def _get_json(self, url: str, operation: str, headers: Mapping[str, str], **kw: Any) -> Any:
        response = self._api.request("GET", url, operation, headers=headers, **kw)
        return self._api.json(response, operation)

    def _write(
        self, method: str, url: str, operation: str, headers: Mapping[str, str], body: Any
    ) -> Mapping[str, Any]:
        response = self._api.request(method, url, operation, headers=headers, json=body)
        return self._api.mapping(self._api.json(response, operation), operation)

    def _owned_by_app(self, value: Mapping[str, Any], field: str) -> bool:
        app = value.get(field)
        return isinstance(app, Mapping) and app.get("id") == self.auth.app_id

    def _paged_list(
        self, url: str, operation: str, headers: Mapping[str, str], key: str | None
    ) -> list[Mapping[str, Any]]:
        items: list[Mapping[str, Any]] = []

        def next_request(response: httpx.Response, payload: Any):
            link = next_link(response)
            return (link, None) if link else (None, None)

        for payload in self._api.pages(
            url,
            operation,
            headers=lambda: headers,
            params={"per_page": 100},
            next_url=next_request,
        ):
            values = (
                payload.get(key) if key is not None and isinstance(payload, Mapping) else payload
            )
            if not isinstance(values, list):
                raise PublicationProviderError(
                    "invalid_response", f"GitHub {operation} returned an unexpected shape"
                )
            items.extend(value for value in values if isinstance(value, Mapping))
        return items

    # Port ----------------------------------------------------------------------------
    def current_head(self, target: PublicationTarget) -> str:
        owner, repository = self._coordinates(target)
        operation = "publication_current_head"
        payload = self._api.mapping(
            self._get_json(
                self._api.url(f"{self._repo(owner, repository)}/pulls/{target.pull_request}"),
                operation,
                self._headers(owner, repository),
            ),
            operation,
        )
        head = payload.get("head")
        return require_revision(head.get("sha") if isinstance(head, Mapping) else None, "head")

    def upsert_report(
        self, target: PublicationTarget, external_id: str, payload: PublicationPayload
    ) -> ProviderObjectRef:
        owner, repository = self._coordinates(target)
        external_id = require_identifier(external_id, "external ID")
        payload = PublicationPayload.model_validate(payload)
        name = CHECK_NAMES.get(payload.artifact_kind)
        if name is None:
            raise PublicationProviderError(
                "destination_refused", "comments are published with upsert_comment"
            )
        output = self._output(payload.title, payload.summary, payload.body)
        headers = self._headers(owner, repository)
        existing = self._find_check_run(owner, repository, target, name, external_id, headers)
        body = {
            "name": name,
            "external_id": external_id,
            "status": "completed",
            "conclusion": payload.conclusion,
            "completed_at": datetime.fromtimestamp(self._clock(), UTC).isoformat(),
            "output": output,
        }
        repo = self._repo(owner, repository)
        if existing is None:
            created = self._write(
                "POST",
                self._api.url(f"{repo}/check-runs"),
                "publication_create_check_run",
                headers,
                {**body, "head_sha": target.head_revision},
            )
            return ProviderObjectRef(kind="check_run", object_id=self._object_id(created))
        updated = self._write(
            "PATCH",
            self._api.url(f"{repo}/check-runs/{existing}"),
            "publication_update_check_run",
            headers,
            body,
        )
        return ProviderObjectRef(kind="check_run", object_id=self._object_id(updated))

    def upsert_comment(
        self, target: PublicationTarget, marker: str, payload: PublicationPayload
    ) -> ProviderObjectRef:
        owner, repository = self._coordinates(target)
        payload = PublicationPayload.model_validate(payload)
        text = f"{comment_marker_line(marker)}\n{payload.body}"
        if len(text) > MAX_COMMENT:
            raise PublicationProviderError(
                "payload_too_large", "comment exceeds GitHub's comment size limit"
            )
        headers = self._headers(owner, repository)
        existing = self._find_comment(owner, repository, target, marker, headers)
        repo = self._repo(owner, repository)
        if existing is None:
            created = self._write(
                "POST",
                self._api.url(f"{repo}/issues/{target.pull_request}/comments"),
                "publication_create_comment",
                headers,
                {"body": text},
            )
            return ProviderObjectRef(kind="comment", object_id=self._object_id(created))
        self._write(
            "PATCH",
            self._api.url(f"{repo}/issues/comments/{existing}"),
            "publication_update_comment",
            headers,
            {"body": text},
        )
        return ProviderObjectRef(kind="comment", object_id=str(existing))

    def list_owned_objects(self, target: PublicationTarget) -> tuple[ProviderObjectRef, ...]:
        owner, repository = self._coordinates(target)
        headers = self._headers(owner, repository)
        refs: list[ProviderObjectRef] = []
        for comment in self._comments(owner, repository, target, headers):
            body = comment.get("body")
            if self._comment_owned(comment) and isinstance(body, str) and is_owned_marker(body):
                refs.append(ProviderObjectRef(kind="comment", object_id=self._object_id(comment)))
        for name in CHECK_NAMES.values():
            for run in self._check_runs(owner, repository, target, name, headers):
                if self._owned_by_app(run, "app"):
                    refs.append(ProviderObjectRef(kind="check_run", object_id=self._object_id(run)))
        return tuple(sorted(set(refs), key=lambda ref: (ref.kind, ref.object_id)))

    def mark_superseded(
        self, target: PublicationTarget, obj: ProviderObjectRef, successor_marker: str
    ) -> None:
        owner, repository = self._coordinates(target)
        successor = require_identifier(successor_marker, "successor marker")
        object_id = self._numeric(obj.object_id)
        headers = self._headers(owner, repository)
        repo = self._repo(owner, repository)
        notice = f"Superseded by a newer SpecCircuit publication ({successor})."
        if obj.kind == "check_run":
            run = self._api.mapping(
                self._get_json(
                    self._api.url(f"{repo}/check-runs/{object_id}"),
                    "publication_get_check_run",
                    headers,
                ),
                "publication_get_check_run",
            )
            if not self._owned_by_app(run, "app"):
                raise PublicationProviderError(
                    "destination_refused", "check run is not owned by this App"
                )
            old = run.get("output") if isinstance(run.get("output"), Mapping) else {}
            title = str(old.get("title") or "SpecCircuit publication")
            if not title.startswith(SUPERSEDED_PREFIX):
                title = f"{SUPERSEDED_PREFIX}{title}"
            self._write(
                "PATCH",
                self._api.url(f"{repo}/check-runs/{object_id}"),
                "publication_supersede_check_run",
                headers,
                {
                    "status": "completed",
                    # A superseded artifact asserts nothing; it is never success or failure.
                    "conclusion": "neutral",
                    "output": self._output(title[:MAX_CHECK_TITLE], notice, None),
                },
            )
            return
        if obj.kind == "comment":
            comment = self._api.mapping(
                self._get_json(
                    self._api.url(f"{repo}/issues/comments/{object_id}"),
                    "publication_get_comment",
                    headers,
                ),
                "publication_get_comment",
            )
            body = comment.get("body")
            if not self._comment_owned(comment) or not isinstance(body, str):
                raise PublicationProviderError(
                    "destination_refused", "comment is not owned by this App"
                )
            if not is_owned_marker(body):
                raise PublicationProviderError(
                    "destination_refused", "comment carries no SpecCircuit marker"
                )
            marker_line, _, rest = body.partition("\n")
            if rest.startswith("> **Superseded**"):
                return
            text = f"{marker_line}\n> **Superseded** — {notice}\n\n{rest}"
            if len(text) > MAX_COMMENT:
                text = f"{marker_line}\n> **Superseded** — {notice}\n"
            self._write(
                "PATCH",
                self._api.url(f"{repo}/issues/comments/{object_id}"),
                "publication_supersede_comment",
                headers,
                {"body": text},
            )
            return
        raise PublicationProviderError(
            "destination_refused", f"GitHub does not publish {obj.kind} objects"
        )

    # Lookups -------------------------------------------------------------------------
    def _check_runs(
        self,
        owner: str,
        repository: str,
        target: PublicationTarget,
        name: str,
        headers: Mapping[str, str],
    ) -> list[Mapping[str, Any]]:
        head = require_revision(target.head_revision, "target head")
        url = self._api.url(f"{self._repo(owner, repository)}/commits/{head}/check-runs")
        runs: list[Mapping[str, Any]] = []

        def next_request(response: httpx.Response, payload: Any):
            link = next_link(response)
            return (link, None) if link else (None, None)

        for payload in self._api.pages(
            url,
            "publication_list_check_runs",
            headers=lambda: headers,
            params={"check_name": name, "filter": "all", "per_page": 100},
            next_url=next_request,
        ):
            values = payload.get("check_runs") if isinstance(payload, Mapping) else None
            if not isinstance(values, list):
                raise PublicationProviderError(
                    "invalid_response", "GitHub check run listing has an unexpected shape"
                )
            runs.extend(value for value in values if isinstance(value, Mapping))
        return runs

    def _find_check_run(
        self,
        owner: str,
        repository: str,
        target: PublicationTarget,
        name: str,
        external_id: str,
        headers: Mapping[str, str],
    ) -> int | None:
        matches = [
            self._numeric(run.get("id"))
            for run in self._check_runs(owner, repository, target, name, headers)
            if run.get("external_id") == external_id and self._owned_by_app(run, "app")
        ]
        return min(matches) if matches else None

    def _comments(
        self, owner: str, repository: str, target: PublicationTarget, headers: Mapping[str, str]
    ) -> list[Mapping[str, Any]]:
        url = self._api.url(
            f"{self._repo(owner, repository)}/issues/{target.pull_request}/comments"
        )
        return self._paged_list(url, "publication_list_comments", headers, None)

    def _comment_owned(self, comment: Mapping[str, Any]) -> bool:
        return self._owned_by_app(comment, "performed_via_github_app")

    def _find_comment(
        self,
        owner: str,
        repository: str,
        target: PublicationTarget,
        marker: str,
        headers: Mapping[str, str],
    ) -> int | None:
        line = comment_marker_line(marker)
        matches = []
        for comment in self._comments(owner, repository, target, headers):
            body = comment.get("body")
            if (
                isinstance(body, str)
                and body.partition("\n")[0] == line
                and self._comment_owned(comment)
            ):
                matches.append(self._numeric(comment.get("id")))
        return min(matches) if matches else None

    # Helpers -------------------------------------------------------------------------
    @staticmethod
    def _output(title: str, summary: str, text: str | None) -> dict[str, str]:
        if len(title) > MAX_CHECK_TITLE or len(summary) > MAX_CHECK_TEXT:
            raise PublicationProviderError(
                "payload_too_large", "check run title or summary exceeds GitHub's limits"
            )
        output = {"title": title, "summary": summary}
        if text is not None:
            if len(text) > MAX_CHECK_TEXT:
                raise PublicationProviderError(
                    "payload_too_large", "check run text exceeds GitHub's limit"
                )
            output["text"] = text
        return output

    @staticmethod
    def _numeric(value: object) -> int:
        if isinstance(value, bool):
            raise PublicationProviderError("invalid_response", "GitHub object ID is not numeric")
        if isinstance(value, int) and value > 0:
            return value
        if isinstance(value, str) and value.isdigit() and int(value) > 0:
            return int(value)
        raise PublicationProviderError("invalid_response", "GitHub object ID is not numeric")

    @classmethod
    def _object_id(cls, value: Mapping[str, Any]) -> str:
        return str(cls._numeric(value.get("id")))


__all__ = [
    "CHECK_NAMES",
    "MAX_CHECK_TEXT",
    "MAX_COMMENT",
    "GitHubPublicationAdapter",
    "comment_marker_line",
    "is_owned_marker",
]
