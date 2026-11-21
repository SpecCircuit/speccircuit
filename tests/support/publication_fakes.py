"""Stateful in-memory GitHub and Bitbucket DC publication APIs over httpx.MockTransport.

Each fake keeps the provider-side objects (check runs, Code Insights reports, comments),
counts requests per method, checks credentials, and can inject failures: a status for the
next matching requests, a "lost acknowledgement" (the write is applied, then the client
sees a transport error), a redirect, or a cross-origin pagination link.
"""

from __future__ import annotations

import base64
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

INSTALLATION_TOKEN = "ghs_INSTALLATIONTOKENCANARY0123456789"
PUBLISH_TOKEN = "BBDC-PUBLISHTOKENCANARY0123456789"
BOT_USER = "speccircuit-bot"
EVIL_ORIGIN = "https://evil.example.test"


@dataclass
class _Injected:
    method: str
    path_pattern: str
    status: int
    remaining: int
    headers: dict[str, str] = field(default_factory=dict)


class _BaseFake:
    def __init__(self, origin: str, prefix: str) -> None:
        self.origin = origin
        self.prefix = prefix
        self.requests: list[tuple[str, str, str]] = []
        self.method_counts: Counter[str] = Counter()
        self._injected: list[_Injected] = []
        self._lose_ack: str | None = None
        self.redirect_next: str | None = None
        self.evil_link_next = False

    def inject(self, method: str, path_pattern: str, status: int, times: int = 1, **headers):
        self._injected.append(_Injected(method, path_pattern, status, times, dict(headers)))

    def lose_next_ack(self, method: str) -> None:
        self._lose_ack = method

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._dispatch)

    def _dispatch(self, request: httpx.Request) -> httpx.Response:
        url = urlsplit(str(request.url))
        origin = f"{url.scheme}://{url.netloc}"
        self.requests.append((request.method, origin, url.path))
        self.method_counts[request.method] += 1
        if origin != self.origin:
            return httpx.Response(599, json={"message": "wrong origin contacted"})
        if not url.path.startswith(self.prefix):
            return httpx.Response(404)
        path = url.path[len(self.prefix) :]
        if self.redirect_next and request.method == "GET" and re.search(self.redirect_next, path):
            self.redirect_next = None
            return httpx.Response(302, headers={"Location": f"{EVIL_ORIGIN}/steal"})
        for injected in self._injected:
            if (
                injected.remaining > 0
                and injected.method == request.method
                and re.search(injected.path_pattern, path)
            ):
                injected.remaining -= 1
                return httpx.Response(
                    injected.status, headers=injected.headers, json={"message": "SECRETBODY"}
                )
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        body = json.loads(request.content) if request.content else None
        response = self.handle(request, path, query, body)
        if self._lose_ack is not None and request.method == self._lose_ack:
            self._lose_ack = None
            raise httpx.ReadTimeout("acknowledgement lost", request=request)
        return response


def _paginate_github(fake: _BaseFake, path: str, query: dict, items: list, key: str | None):
    page = int(query.get("page", "1"))
    chunk = items[page - 1 : page]
    payload: Any = chunk if key is None else {"total_count": len(items), key: chunk}
    headers = {}
    if page < len(items):
        target = (
            f"{EVIL_ORIGIN}{fake.prefix}{path}"
            if fake.evil_link_next
            else f"{fake.origin}{fake.prefix}{path}"
        )
        params = "&".join(f"{k}={v}" for k, v in query.items() if k != "page")
        headers["Link"] = f'<{target}?{params}&page={page + 1}>; rel="next"'
    return httpx.Response(200, json=payload, headers=headers)


class GitHubPublicationFake(_BaseFake):
    """api.github.com (``prefix`` "") or a GHES host (``prefix`` "/api/v3")."""

    def __init__(
        self, origin: str = "https://api.github.com", prefix: str = "", *, app_id: int = 4242
    ):
        super().__init__(origin, prefix)
        self.app_id = app_id
        self.head = "b" * 40
        self.check_runs: dict[int, dict[str, Any]] = {}
        self.comments: dict[int, dict[str, Any]] = {}
        self.jwts: list[str] = []
        self.token_requests = 0
        self.token_bodies: list[Any] = []
        self.token_expires_at = "2099-01-01T00:00:00Z"
        self._next_id = 100

    def _new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def seed_foreign_comment(self, body: str) -> int:
        identifier = self._new_id()
        self.comments[identifier] = {
            "id": identifier,
            "body": body,
            "user": {"login": "mallory", "type": "User"},
            "performed_via_github_app": None,
        }
        return identifier

    def handle(self, request: httpx.Request, path: str, query: dict, body: Any) -> httpx.Response:
        auth = request.headers.get("authorization", "")
        if path.endswith("/installation") or path.startswith("/app/"):
            if not auth.startswith("Bearer ") or auth.count(".") != 2:
                return httpx.Response(401)
            self.jwts.append(auth.removeprefix("Bearer "))
            if path.endswith("/installation"):
                return httpx.Response(200, json={"id": 77})
            if request.method == "POST" and path == "/app/installations/77/access_tokens":
                self.token_requests += 1
                self.token_bodies.append(body)
                return httpx.Response(
                    201, json={"token": INSTALLATION_TOKEN, "expires_at": self.token_expires_at}
                )
            return httpx.Response(404)
        if auth != f"Bearer {INSTALLATION_TOKEN}":
            return httpx.Response(401)
        repo = r"^/repos/acme/payments"
        if request.method == "GET" and re.fullmatch(repo + r"/pulls/7", path):
            return httpx.Response(200, json={"number": 7, "head": {"sha": self.head}})
        match = re.fullmatch(repo + r"/commits/([0-9a-f]{40})/check-runs", path)
        if request.method == "GET" and match:
            runs = [
                run
                for run in self.check_runs.values()
                if run["head_sha"] == match.group(1) and run["name"] == query.get("check_name")
            ]
            return _paginate_github(self, path, query, runs, "check_runs")
        if request.method == "POST" and re.fullmatch(repo + r"/check-runs", path):
            identifier = self._new_id()
            self.check_runs[identifier] = {**body, "id": identifier, "app": {"id": self.app_id}}
            return httpx.Response(201, json=self.check_runs[identifier])
        match = re.fullmatch(repo + r"/check-runs/(\d+)", path)
        if match:
            run = self.check_runs.get(int(match.group(1)))
            if run is None:
                return httpx.Response(404)
            if request.method == "PATCH":
                run.update(body)
            return httpx.Response(200, json=run)
        if re.fullmatch(repo + r"/issues/7/comments", path):
            if request.method == "GET":
                return _paginate_github(self, path, query, list(self.comments.values()), None)
            identifier = self._new_id()
            self.comments[identifier] = {
                "id": identifier,
                "body": body["body"],
                "user": {"login": "speccircuit-app[bot]", "type": "Bot"},
                "performed_via_github_app": {"id": self.app_id},
            }
            return httpx.Response(201, json=self.comments[identifier])
        match = re.fullmatch(repo + r"/issues/comments/(\d+)", path)
        if match:
            comment = self.comments.get(int(match.group(1)))
            if comment is None:
                return httpx.Response(404)
            if request.method == "PATCH":
                if comment["performed_via_github_app"] is None:
                    return httpx.Response(403)
                comment["body"] = body["body"]
            return httpx.Response(200, json=comment)
        return httpx.Response(404)

    @property
    def report_count(self) -> int:
        return len(self.check_runs)

    def report(self, ref_id: str) -> dict[str, Any]:
        run = self.check_runs[int(ref_id)]
        return {
            "title": run["output"]["title"],
            "summary": run["output"]["summary"],
            "conclusion": run["conclusion"],
        }

    def own_comments(self) -> list[dict[str, Any]]:
        return [c for c in self.comments.values() if c["performed_via_github_app"]]

    def comment_text(self, identifier: int) -> str:
        return self.comments[identifier]["body"]


class BitbucketPublicationFake(_BaseFake):
    def __init__(self, origin: str = "https://bitbucket.example.test", prefix: str = "/bitbucket"):
        super().__init__(origin, prefix)
        self.head = "b" * 40
        self.reports: dict[tuple[str, str], dict[str, Any]] = {}
        self.comments: dict[int, dict[str, Any]] = {}
        self.activities: list[dict[str, Any]] = []
        self._next_id = 10

    def seed_foreign_comment(self, body: str) -> int:
        self._next_id += 1
        comment = {
            "id": self._next_id,
            "version": 0,
            "text": body,
            "author": {"name": "mallory", "slug": "mallory"},
        }
        self.comments[comment["id"]] = comment
        self.activities.append(
            {"action": "COMMENTED", "commentAction": "ADDED", "comment": comment}
        )
        return comment["id"]

    def seed_foreign_report(self, sha: str, key: str) -> None:
        self.reports[(sha, key)] = {"key": key, "title": "Theirs", "reporter": "other-tool"}

    def handle(self, request: httpx.Request, path: str, query: dict, body: Any) -> httpx.Response:
        if request.headers.get("authorization") != f"Bearer {PUBLISH_TOKEN}":
            return httpx.Response(401)
        if path == "/plugins/servlet/applinks/whoami":
            return httpx.Response(200, text=BOT_USER)
        pr = "/rest/api/1.0/projects/PAY/repos/payments/pull-requests/7"
        if request.method == "GET" and path == pr:
            return httpx.Response(200, json={"id": 7, "fromRef": {"latestCommit": self.head}})
        if request.method == "GET" and path == f"{pr}/activities":
            start = int(query.get("start", "0"))
            chunk = self.activities[start : start + 1]
            last = start + 1 >= len(self.activities)
            payload: dict[str, Any] = {"values": chunk, "isLastPage": last}
            if not last:
                payload["nextPageStart"] = start + 1
            return httpx.Response(200, json=payload)
        if request.method == "POST" and path == f"{pr}/comments":
            self._next_id += 1
            comment = {
                "id": self._next_id,
                "version": 0,
                "text": body["text"],
                "author": {"name": BOT_USER, "slug": BOT_USER},
            }
            self.comments[comment["id"]] = comment
            self.activities.append(
                {"action": "COMMENTED", "commentAction": "ADDED", "comment": dict(comment)}
            )
            return httpx.Response(201, json=comment)
        match = re.fullmatch(re.escape(pr) + r"/comments/(\d+)", path)
        if match:
            comment = self.comments.get(int(match.group(1)))
            if comment is None:
                return httpx.Response(404)
            if request.method == "PUT":
                if comment["author"]["name"] != BOT_USER:
                    return httpx.Response(403)
                if body.get("version") != comment["version"]:
                    return httpx.Response(409)
                comment["text"] = body["text"]
                comment["version"] += 1
                self.activities.append(
                    {"action": "COMMENTED", "commentAction": "EDITED", "comment": dict(comment)}
                )
            return httpx.Response(200, json=comment)
        insights = "/rest/insights/1.0/projects/PAY/repos/payments/commits/"
        match = re.fullmatch(re.escape(insights) + r"([0-9a-f]{40})/reports/([a-z0-9-]+)", path)
        if match:
            key = (match.group(1), match.group(2))
            if request.method == "PUT":
                self.reports[key] = {**body, "key": match.group(2)}
                return httpx.Response(200, json=self.reports[key])
            report = self.reports.get(key)
            return httpx.Response(404) if report is None else httpx.Response(200, json=report)
        match = re.fullmatch(re.escape(insights) + r"([0-9a-f]{40})/reports", path)
        if request.method == "GET" and match:
            values = [r for (sha, _), r in self.reports.items() if sha == match.group(1)]
            return httpx.Response(200, json={"values": values, "isLastPage": True})
        return httpx.Response(404)

    @property
    def report_count(self) -> int:
        return len(self.reports)

    def report(self, ref_id: str) -> dict[str, Any]:
        sha, _, key = ref_id.partition(":")
        report = self.reports[(sha, key)]
        return {
            "title": report["title"],
            "summary": report["details"],
            "conclusion": {"PASS": "success", "FAIL": "failure"}.get(
                report.get("result"), "neutral"
            ),
        }

    def own_comments(self) -> list[dict[str, Any]]:
        return [c for c in self.comments.values() if c["author"]["name"] == BOT_USER]

    def comment_text(self, identifier: int) -> str:
        return self.comments[identifier]["text"]


def decode_jwt_segment(segment: str) -> dict[str, Any]:
    padded = segment + "=" * (-len(segment) % 4)
    return json.loads(base64.urlsafe_b64decode(padded))
