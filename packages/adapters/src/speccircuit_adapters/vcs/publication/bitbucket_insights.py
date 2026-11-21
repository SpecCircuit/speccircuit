"""Bitbucket Data Center/Server publication: Code Insights reports and one PR comment.

Writes use a separate, repository-scoped publish HTTP access token (Bearer), never the
review read token. Upserts are idempotent:

* a Code Insights report is written with ``PUT`` under a report key derived
  deterministically from the caller's external ID, so a retry overwrites the same report;
  an existing report under that key from another reporter is never overwritten;
* the comment is found among the PR's activities by its hidden
  ``<!-- speccircuit:{marker} -->`` line *and* by being authored by the token's user (resolved
  once through ``/plugins/servlet/applinks/whoami``); anyone else's comment is never edited.

Only GETs are retried. Over-limit payloads are refused, never truncated here.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Any

import httpx

from speccircuit_core.program import ProviderObjectRef, PublicationPayload, PublicationTarget
from speccircuit_program.ports import PublicationProviderError

from .._http import RetryingSender
from ._client import (
    PinnedClient,
    api_location,
    require_identifier,
    require_revision,
    segment,
)
from .github_checks import comment_marker_line, is_owned_marker

REPORTER = "SpecCircuit"
REPORT_KEY_PREFIX = "speccircuit-"
MAX_REPORT_TITLE = 450
MAX_REPORT_DETAILS = 2_000
MAX_COMMENT = 32_000
SUPERSEDED_PREFIX = "Superseded: "


def _owned_report(report: Mapping[str, Any]) -> bool:
    return report.get("reporter") == REPORTER


def report_key(external_id: str) -> str:
    """``speccircuit-`` plus 27 hex of SHA-256(external ID): 39 chars of ``[a-z0-9-]``."""

    external_id = require_identifier(external_id, "external ID")
    return f"{REPORT_KEY_PREFIX}{hashlib.sha256(external_id.encode('utf-8')).hexdigest()[:27]}"


class BitbucketPublicationAdapter:
    """``PublicationPort`` for Bitbucket Data Center/Server."""

    provider_kind = "bitbucket_dc"

    def __init__(
        self,
        *,
        base_url: str,
        publish_token: str,
        client: httpx.Client | None = None,
        retry: RetryingSender | None = None,
    ) -> None:
        if not publish_token:
            raise ValueError("a Bitbucket publish token is required")
        scheme, netloc, host, base_path = api_location(base_url, "Bitbucket")
        self.host = host
        self._token = publish_token
        self._api = PinnedClient(
            origin=f"{scheme}://{netloc}",
            base_path=base_path,
            provider="Bitbucket",
            client=client or httpx.Client(timeout=30.0),
            retry=retry or RetryingSender(),
        )
        self._username: str | None = None

    def __repr__(self) -> str:
        return f"BitbucketPublicationAdapter(host={self.host!r})"

    # Destination and identity --------------------------------------------------------
    def _coordinates(self, target: PublicationTarget) -> tuple[str, str]:
        target = PublicationTarget.model_validate(target)
        repository = target.repository
        if repository.provider_kind != self.provider_kind or repository.host != self.host:
            raise PublicationProviderError(
                "destination_refused", "publication target is not on this Bitbucket deployment"
            )
        parts = repository.repository_key.split("/")
        if len(parts) != 2:
            raise PublicationProviderError(
                "destination_refused", "Bitbucket repository key must be project/repository"
            )
        return parts[0], parts[1]

    def _headers(self, accept: str = "application/json") -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}", "Accept": accept}

    def _repo(self, project: str, repository: str) -> str:
        return f"/projects/{segment(project)}/repos/{segment(repository)}"

    def _pr(self, project: str, repository: str, pull_request: int) -> str:
        return f"/rest/api/1.0{self._repo(project, repository)}/pull-requests/{pull_request}"

    def username(self) -> str:
        if self._username is None:
            response = self._api.request(
                "GET",
                self._api.url("/plugins/servlet/applinks/whoami"),
                "publication_whoami",
                headers=self._headers("text/plain"),
            )
            name = response.text.strip()
            if not name or len(name) > 255 or any(c.isspace() for c in name):
                raise PublicationProviderError(
                    "unauthenticated", "Bitbucket did not identify the publish token's user"
                )
            self._username = name
        return self._username

    def _authored_by_me(self, comment: Mapping[str, Any]) -> bool:
        author = comment.get("author")
        if not isinstance(author, Mapping):
            return False
        me = self.username().casefold()
        return any(
            isinstance(author.get(field), str) and author[field].casefold() == me
            for field in ("name", "slug")
        )

    def _json(self, method: str, url: str, operation: str, **kw: Any) -> Any:
        response = self._api.request(method, url, operation, headers=self._headers(), **kw)
        return self._api.json(response, operation)

    # Port ----------------------------------------------------------------------------
    def current_head(self, target: PublicationTarget) -> str:
        project, repository = self._coordinates(target)
        operation = "publication_current_head"
        payload = self._api.mapping(
            self._json(
                "GET", self._api.url(self._pr(project, repository, target.pull_request)), operation
            ),
            operation,
        )
        from_ref = payload.get("fromRef")
        latest = from_ref.get("latestCommit") if isinstance(from_ref, Mapping) else None
        return require_revision(latest, "head")

    def _report_url(self, project: str, repository: str, head: str, key: str) -> str:
        head = require_revision(head, "target head")
        return self._api.url(
            f"/rest/insights/1.0{self._repo(project, repository)}/commits/{head}/reports/{key}"
        )

    def _get_report(self, url: str) -> Mapping[str, Any] | None:
        response = self._api.request(
            "GET", url, "publication_get_report", headers=self._headers(), accept_status=(404,)
        )
        if response.status_code == 404:
            return None
        return self._api.mapping(self._api.json(response, "publication_get_report"), "report")

    def _put_report(
        self, url: str, *, title: str, details: str, result: str | None, data: list[dict]
    ) -> None:
        if len(title) > MAX_REPORT_TITLE or len(details) > MAX_REPORT_DETAILS:
            raise PublicationProviderError(
                "payload_too_large", "Code Insights title or details exceed Bitbucket's limits"
            )
        body: dict[str, Any] = {
            "title": title,
            "details": details,
            "reporter": REPORTER,
            "data": data,
        }
        if result is not None:
            body["result"] = result
        self._api.request("PUT", url, "publication_put_report", headers=self._headers(), json=body)

    def upsert_report(
        self, target: PublicationTarget, external_id: str, payload: PublicationPayload
    ) -> ProviderObjectRef:
        project, repository = self._coordinates(target)
        payload = PublicationPayload.model_validate(payload)
        if payload.artifact_kind == "comparison_comment":
            raise PublicationProviderError(
                "destination_refused", "comments are published with upsert_comment"
            )
        key = report_key(external_id)
        url = self._report_url(project, repository, target.head_revision, key)
        existing = self._get_report(url)
        if existing is not None and not _owned_report(existing):
            raise PublicationProviderError(
                "destination_refused", "a report under this key belongs to another reporter"
            )
        result = None
        if payload.artifact_kind == "protected_requirements" and payload.conclusion != "neutral":
            result = "PASS" if payload.conclusion == "success" else "FAIL"
        self._put_report(
            url,
            title=payload.title,
            details=payload.summary,
            result=result,
            data=[
                {"title": "Artifact", "type": "TEXT", "value": payload.artifact_kind},
                {"title": "Publication", "type": "TEXT", "value": external_id},
            ],
        )
        return ProviderObjectRef(kind="insights_report", object_id=f"{target.head_revision}:{key}")

    def upsert_comment(
        self, target: PublicationTarget, marker: str, payload: PublicationPayload
    ) -> ProviderObjectRef:
        project, repository = self._coordinates(target)
        payload = PublicationPayload.model_validate(payload)
        text = f"{comment_marker_line(marker)}\n{payload.body}"
        if len(text) > MAX_COMMENT:
            raise PublicationProviderError(
                "payload_too_large", "comment exceeds the Bitbucket comment size limit"
            )
        existing = self._find_comment(project, repository, target, marker)
        base = self._pr(project, repository, target.pull_request)
        if existing is None:
            created = self._api.mapping(
                self._json(
                    "POST",
                    self._api.url(f"{base}/comments"),
                    "publication_create_comment",
                    json={"text": text},
                ),
                "publication_create_comment",
            )
            return ProviderObjectRef(kind="comment", object_id=self._comment_id(created))
        self._edit_comment(base, existing, text)
        return ProviderObjectRef(kind="comment", object_id=str(existing))

    def list_owned_objects(self, target: PublicationTarget) -> tuple[ProviderObjectRef, ...]:
        project, repository = self._coordinates(target)
        refs: list[ProviderObjectRef] = []
        for comment in self._comments(project, repository, target):
            text = comment.get("text")
            if (
                isinstance(text, str)
                and is_owned_marker(text)
                and self._authored_by_me(comment)
            ):
                refs.append(ProviderObjectRef(kind="comment", object_id=self._comment_id(comment)))
        head = require_revision(target.head_revision, "target head")
        listing = self._api.url(
            f"/rest/insights/1.0{self._repo(project, repository)}/commits/{head}/reports"
        )
        for page in self._paged(listing, "publication_list_reports"):
            for report in page:
                key = report.get("key")
                if (
                    isinstance(key, str)
                    and key.startswith(REPORT_KEY_PREFIX)
                    and _owned_report(report)
                ):
                    refs.append(
                        ProviderObjectRef(kind="insights_report", object_id=f"{head}:{key}")
                    )
        return tuple(sorted(set(refs), key=lambda ref: (ref.kind, ref.object_id)))

    def mark_superseded(
        self, target: PublicationTarget, obj: ProviderObjectRef, successor_marker: str
    ) -> None:
        project, repository = self._coordinates(target)
        successor = require_identifier(successor_marker, "successor marker")
        notice = f"Superseded by a newer SpecCircuit publication ({successor})."
        if obj.kind == "insights_report":
            head, _, key = obj.object_id.partition(":")
            if not key.startswith(REPORT_KEY_PREFIX):
                raise PublicationProviderError(
                    "destination_refused", "not a SpecCircuit report key"
                )
            url = self._report_url(project, repository, head, segment(key))
            report = self._get_report(url)
            if report is None or not _owned_report(report):
                raise PublicationProviderError(
                    "destination_refused", "report is missing or owned by another reporter"
                )
            title = str(report.get("title") or "SpecCircuit publication")
            if not title.startswith(SUPERSEDED_PREFIX):
                title = f"{SUPERSEDED_PREFIX}{title}"
            # A superseded report asserts nothing: no PASS or FAIL result.
            self._put_report(
                url,
                title=title[:MAX_REPORT_TITLE],
                details=notice,
                result=None,
                data=[{"title": "Superseded by", "type": "TEXT", "value": successor}],
            )
            return
        if obj.kind == "comment":
            comment_id = self._numeric(obj.object_id)
            base = self._pr(project, repository, target.pull_request)
            comment = self._get_comment(base, comment_id)
            text = comment.get("text")
            if not self._authored_by_me(comment) or not isinstance(text, str):
                raise PublicationProviderError(
                    "destination_refused", "comment is not authored by the publish token's user"
                )
            if not is_owned_marker(text):
                raise PublicationProviderError(
                    "destination_refused", "comment carries no SpecCircuit marker"
                )
            marker_line, _, rest = text.partition("\n")
            if rest.startswith("> **Superseded**"):
                return
            updated = f"{marker_line}\n> **Superseded** — {notice}\n\n{rest}"
            if len(updated) > MAX_COMMENT:
                updated = f"{marker_line}\n> **Superseded** — {notice}\n"
            self._edit_comment(base, comment_id, updated, current=comment)
            return
        raise PublicationProviderError(
            "destination_refused", f"Bitbucket does not publish {obj.kind} objects"
        )

    # Lookups -------------------------------------------------------------------------
    def _paged(self, url: str, operation: str):
        def next_request(response: httpx.Response, payload: Any):
            if not isinstance(payload, Mapping) or payload.get("isLastPage", True):
                return None, None
            start = payload.get("nextPageStart")
            if isinstance(start, bool) or not isinstance(start, int) or start < 0:
                raise PublicationProviderError(
                    "invalid_response", f"Bitbucket {operation} pagination is malformed"
                )
            return url, {"start": start, "limit": 100}

        for payload in self._api.pages(
            url,
            operation,
            headers=self._headers,
            params={"start": 0, "limit": 100},
            next_url=next_request,
        ):
            values = payload.get("values") if isinstance(payload, Mapping) else None
            if not isinstance(values, list):
                raise PublicationProviderError(
                    "invalid_response", f"Bitbucket {operation} returned an unexpected shape"
                )
            yield [value for value in values if isinstance(value, Mapping)]

    def _comments(
        self, project: str, repository: str, target: PublicationTarget
    ) -> list[Mapping[str, Any]]:
        url = self._api.url(f"{self._pr(project, repository, target.pull_request)}/activities")
        latest: dict[int, Mapping[str, Any]] = {}
        for page in self._paged(url, "publication_list_activities"):
            for activity in page:
                comment = activity.get("comment")
                if activity.get("action") != "COMMENTED" or not isinstance(comment, Mapping):
                    continue
                comment_id = self._numeric(comment.get("id"))
                version = comment.get("version")
                known = latest.get(comment_id)
                if known is None or (
                    isinstance(version, int) and version > int(known.get("version") or 0)
                ):
                    latest[comment_id] = comment
        return [latest[key] for key in sorted(latest)]

    def _find_comment(
        self, project: str, repository: str, target: PublicationTarget, marker: str
    ) -> int | None:
        line = comment_marker_line(marker)
        matches = [
            self._numeric(comment.get("id"))
            for comment in self._comments(project, repository, target)
            if isinstance(comment.get("text"), str)
            and comment["text"].partition("\n")[0] == line
            and self._authored_by_me(comment)
        ]
        return min(matches) if matches else None

    def _get_comment(self, base: str, comment_id: int) -> Mapping[str, Any]:
        operation = "publication_get_comment"
        return self._api.mapping(
            self._json("GET", self._api.url(f"{base}/comments/{comment_id}"), operation),
            operation,
        )

    def _edit_comment(
        self,
        base: str,
        comment_id: int,
        text: str,
        *,
        current: Mapping[str, Any] | None = None,
    ) -> None:
        comment = current or self._get_comment(base, comment_id)
        if not self._authored_by_me(comment):
            raise PublicationProviderError(
                "destination_refused", "comment is not authored by the publish token's user"
            )
        version = comment.get("version")
        if isinstance(version, bool) or not isinstance(version, int) or version < 0:
            raise PublicationProviderError(
                "invalid_response", "Bitbucket comment has no edit version"
            )
        self._api.request(
            "PUT",
            self._api.url(f"{base}/comments/{comment_id}"),
            "publication_update_comment",
            headers=self._headers(),
            json={"text": text, "version": version},
        )

    @staticmethod
    def _numeric(value: object) -> int:
        if isinstance(value, bool):
            raise PublicationProviderError("invalid_response", "Bitbucket ID is not numeric")
        if isinstance(value, int) and value >= 0:
            return value
        if isinstance(value, str) and value.isdigit():
            return int(value)
        raise PublicationProviderError("invalid_response", "Bitbucket ID is not numeric")

    @classmethod
    def _comment_id(cls, comment: Mapping[str, Any]) -> str:
        return str(cls._numeric(comment.get("id")))


__all__ = [
    "MAX_COMMENT",
    "MAX_REPORT_DETAILS",
    "MAX_REPORT_TITLE",
    "BitbucketPublicationAdapter",
    "report_key",
]
