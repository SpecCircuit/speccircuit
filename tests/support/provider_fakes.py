"""Recorded-style fake GitHub and Bitbucket Data Center servers for the contract suite.

Both fakes serve the **same** canonical scenario (one pull request, one immutable
comparison, one head tree, a comment thread) in each provider's own wire format, so a
single parametrized suite can assert that both adapters normalize it identically. No
network is used: each fake is an ``httpx.MockTransport`` handler.

Failure injection is explicit: ``inject(fragment, *responses)`` queues responses (or
exceptions) that the next requests whose path contains ``fragment`` receive first.
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import unquote

import httpx

TOKEN_CANARY = "SECRET-TOKEN-CANARY-3f9a"
BODY_CANARY = "PROVIDER-BODY-CANARY-77c1"

BASE_SHA = "1" * 40
MERGE_BASE_SHA = "2" * 40
HEAD_SHA = "3" * 40
MOVED_HEAD_SHA = "4" * 40
INTERMEDIATE_SHA = "5" * 40

PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + bytes(range(64))
LARGE_TEXT = b"line of a large text file\n" * 60_000  # ~1.5 MB, past GitHub's inline limit

HEAD_FILES: dict[str, bytes] = {
    "README.md": b"# widgets\n",
    "assets/logo.png": PNG_BYTES,
    "data/big.txt": LARGE_TEXT,
    "data/latin1.txt": b"caf\xe9 au lait\n",
    "pkg/a/b/deep.py": b"DEEP = True\n",
    "scripts/run.sh": b"#!/bin/sh\necho run\n",
    "src/app.py": b"print('app')\n",
    "src/copy.py": b"COPIED = 1\n",
    "src/new.py": b"NEW = 1\n",
    "src/new_name.py": b"RENAMED = 1\n",
    "src/orig.py": b"COPIED = 1\n",
}

# (normalized status, path, old path) — the provider-neutral truth both adapters must yield.
CANONICAL_CHANGES: tuple[tuple[str, str, str | None], ...] = (
    ("added", "src/new.py", None),
    ("modified", "scripts/run.sh", None),  # mode-only change 100644 -> 100755
    ("renamed", "src/new_name.py", "src/old_name.py"),
    ("copied", "src/copy.py", "src/orig.py"),
    ("deleted", "src/gone.py", None),
    ("modified", "assets/logo.png", None),  # binary
    ("modified", "data/big.txt", None),  # large file, no inline patch
)

DIFF_TEXT = (
    "diff --git a/src/new.py b/src/new.py\n"
    "new file mode 100644\n"
    "--- /dev/null\n+++ b/src/new.py\n@@ -0,0 +1 @@\n+NEW = 1\n"
    "diff --git a/scripts/run.sh b/scripts/run.sh\n"
    "old mode 100644\nnew mode 100755\n"
    "diff --git a/src/old_name.py b/src/new_name.py\n"
    "similarity index 100%\nrename from src/old_name.py\nrename to src/new_name.py\n"
    "diff --git a/src/orig.py b/src/copy.py\n"
    "similarity index 100%\ncopy from src/orig.py\ncopy to src/copy.py\n"
    "diff --git a/src/gone.py b/src/gone.py\n"
    "deleted file mode 100644\n"
    "diff --git a/assets/logo.png b/assets/logo.png\n"
    "Binary files a/assets/logo.png and b/assets/logo.png differ\n"
    "diff --git a/data/big.txt b/data/big.txt\n"
)

COMMENTS: tuple[tuple[int, str, str], ...] = (
    (101, "alice", "First comment"),
    (102, "bob", "<script>alert('x')</script> hostile `markdown`"),
    (103, "carol", "Third"),
    (104, "dave", "Fourth"),
    (105, "erin", "Fifth"),
)

_GITHUB_STATUS = {
    "added": "added",
    "modified": "modified",
    "renamed": "renamed",
    "copied": "copied",
    "deleted": "removed",
}
_BITBUCKET_TYPE = {
    "added": "ADD",
    "modified": "MODIFY",
    "renamed": "MOVE",
    "copied": "COPY",
    "deleted": "DELETE",
}

Reply = httpx.Response | Exception


def _tree_sha(directory: str) -> str:
    return hashlib.sha1(f"tree:{directory}".encode()).hexdigest()


def _blob_sha(path: str) -> str:
    return hashlib.sha1(f"blob:{path}".encode()).hexdigest()


def _directories() -> dict[str, tuple[list[str], list[str]]]:
    """Map each directory ('' for root) to (child files, child directories)."""

    layout: dict[str, tuple[list[str], list[str]]] = {"": ([], [])}
    for path in sorted(HEAD_FILES):
        parts = path.split("/")
        for depth in range(1, len(parts)):
            parent = "/".join(parts[: depth - 1])
            current = "/".join(parts[:depth])
            if current not in layout:
                layout[current] = ([], [])
                layout[parent][1].append(current)
        layout["/".join(parts[:-1])][0].append(path)
    return layout


@dataclass
class FakeServer:
    """Common scenario state and failure injection shared by both fakes."""

    head: str = HEAD_SHA
    page_size: int = 2
    requests: list[httpx.Request] = field(default_factory=list)
    injections: list[tuple[str, list[Reply]]] = field(default_factory=list)
    # Bound how many changed files the first comparison response returns.
    compare_file_cap: int | None = None
    # Mark the recursive tree listing as truncated, and directories whose own
    # non-recursive listing is truncated too.
    truncate_recursive_tree: bool = False
    truncated_directories: frozenset[str] = frozenset()
    # Move the PR head after this many PR metadata reads (None: never).
    move_head_after_reads: int | None = None
    _pr_reads: int = 0

    def inject(self, fragment: str, *replies: Reply) -> None:
        self.injections.append((fragment, list(replies)))

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        for fragment, replies in self.injections:
            if fragment in request.url.path and replies:
                reply = replies.pop(0)
                if isinstance(reply, Exception):
                    raise reply
                return reply
        return self.route(request)

    def route(self, request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise NotImplementedError

    def _pr_head(self) -> str:
        self._pr_reads += 1
        if self.move_head_after_reads is not None and self._pr_reads > self.move_head_after_reads:
            return MOVED_HEAD_SHA
        return self.head

    @staticmethod
    def json(payload: object, **headers: str) -> httpx.Response:
        return httpx.Response(200, content=json.dumps(payload).encode(), headers={
            "content-type": "application/json", **headers
        })

    @staticmethod
    def not_found() -> httpx.Response:
        return httpx.Response(404, json={"message": BODY_CANARY})


@dataclass
class GitHubFake(FakeServer):
    """GitHub.com (``api.github.com``) or Enterprise Server (``/api/v3``) REST shapes."""

    api_origin: str = "https://api.github.com"
    api_prefix: str = ""

    def _link(self, path: str, page: int, total_pages: int) -> dict[str, str]:
        if page >= total_pages:
            return {}
        return {"link": f'<{self.api_origin}{path}?per_page=100&page={page + 1}>; rel="next"'}

    def _paged(self, request: httpx.Request, items: list[object]) -> httpx.Response:
        page = int(request.url.params.get("page", "1"))
        size = self.page_size
        total_pages = max(1, -(-len(items) // size))
        chunk = items[(page - 1) * size : page * size]
        return self.json(chunk, **self._link(request.url.path, page, total_pages))

    def route(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if not path.startswith(self.api_prefix):
            return self.not_found()
        path = path[len(self.api_prefix) :]
        repo = "/repos/acme/widgets"
        if not path.startswith(repo):
            return self.not_found()
        rest = path[len(repo) :]
        if rest == "/pulls/7":
            return self.json(
                {
                    "number": 7,
                    "title": "Add widgets",
                    "body": "Pull request description",
                    "user": {"login": "octo"},
                    "head": {"ref": "feature/widgets", "sha": self._pr_head()},
                    "base": {"ref": "main", "sha": BASE_SHA},
                }
            )
        if rest == f"/compare/{BASE_SHA}...{HEAD_SHA}":
            if "diff" in request.headers.get("accept", ""):
                return httpx.Response(200, text=DIFF_TEXT, headers={"content-type": "text/plain"})
            files = [self._file_entry(change) for change in CANONICAL_CHANGES]
            listed = files if self.compare_file_cap is None else files[: self.compare_file_cap]
            return self.json(
                {
                    "base_commit": {"sha": BASE_SHA},
                    "merge_base_commit": {"sha": MERGE_BASE_SHA},
                    "status": "diverged",
                    "total_commits": 2,
                    "commits": [{"sha": INTERMEDIATE_SHA}, {"sha": HEAD_SHA}],
                    "total_files": len(files),
                    "files": listed,
                }
            )
        if rest == "/pulls/7/files":
            return self._paged(request, [self._file_entry(c) for c in CANONICAL_CHANGES])
        if rest == "/issues/7/comments":
            return self._paged(
                request,
                [{"id": i, "user": {"login": a}, "body": b} for i, a, b in COMMENTS],
            )
        if rest.startswith("/git/trees/"):
            return self._tree(request, rest.removeprefix("/git/trees/"))
        if rest.startswith("/contents/"):
            return self._contents(unquote(rest.removeprefix("/contents/")))
        if rest.startswith("/git/blobs/"):
            blob = rest.removeprefix("/git/blobs/")
            for name, content in HEAD_FILES.items():
                if _blob_sha(name) == blob:
                    return httpx.Response(
                        200, content=content, headers={"content-type": "application/octet-stream"}
                    )
        return self.not_found()

    @staticmethod
    def _file_entry(change: tuple[str, str, str | None]) -> dict[str, object]:
        status, path, old = change
        github_status = "changed" if path == "scripts/run.sh" else _GITHUB_STATUS[status]
        entry: dict[str, object] = {"filename": path, "status": github_status}
        if old is not None:
            entry["previous_filename"] = old
        return entry

    def _tree(self, request: httpx.Request, sha: str) -> httpx.Response:
        layout = _directories()
        if request.url.params.get("recursive") == "1":
            if sha != self.head:
                return self.not_found()
            entries = [
                {"path": name, "type": "blob", "sha": _blob_sha(name)} for name in HEAD_FILES
            ] + [
                {"path": name, "type": "tree", "sha": _tree_sha(name)}
                for name in layout
                if name
            ]
            if self.truncate_recursive_tree:
                return self.json({"truncated": True, "tree": entries[:2]})
            return self.json({"truncated": False, "tree": entries})
        directory = "" if sha == self.head else next(
            (name for name in layout if name and _tree_sha(name) == sha), None
        )
        if directory is None:
            return self.not_found()
        if directory in self.truncated_directories:
            return self.json({"truncated": True, "tree": []})
        files, children = layout[directory]
        prefix = f"{directory}/" if directory else ""
        entries = [
            {"path": name.removeprefix(prefix), "type": "blob", "sha": _blob_sha(name)}
            for name in files
        ] + [
            {"path": name.removeprefix(prefix), "type": "tree", "sha": _tree_sha(name)}
            for name in children
        ]
        return self.json({"truncated": False, "tree": entries})

    def _contents(self, path: str) -> httpx.Response:
        content = HEAD_FILES.get(path)
        if content is None:
            return self.not_found()
        if len(content) > 1_000_000:
            return self.json(
                {"type": "file", "encoding": "none", "content": "", "sha": _blob_sha(path)}
            )
        return self.json(
            {
                "type": "file",
                "encoding": "base64",
                "content": base64.b64encode(content).decode("ascii"),
                "sha": _blob_sha(path),
            }
        )


@dataclass
class BitbucketFake(FakeServer):
    """Bitbucket Server/Data Center REST 1.0 shapes under a context path."""

    origin: str = "https://stash.example.test"
    context: str = "/bitbucket"

    def _paged(self, request: httpx.Request, items: list[object]) -> httpx.Response:
        start = int(request.url.params.get("start", "0"))
        chunk = items[start : start + self.page_size]
        last = start + self.page_size >= len(items)
        payload: dict[str, object] = {
            "values": chunk,
            "start": start,
            "size": len(chunk),
            "isLastPage": last,
        }
        if not last:
            payload["nextPageStart"] = start + self.page_size
        return self.json(payload)

    def route(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        repo = f"{self.context}/rest/api/1.0/projects/ACME/repos/widgets"
        if not path.startswith(repo):
            return self.not_found()
        rest = path[len(repo) :]
        params = request.url.params
        if rest == "/pull-requests/7":
            return self.json(
                {
                    "id": 7,
                    "title": "Add widgets",
                    "description": "Pull request description",
                    "author": {"user": {"name": "octo", "slug": "octo", "displayName": "octo"}},
                    "fromRef": {"displayId": "feature/widgets", "latestCommit": self._pr_head()},
                    "toRef": {"displayId": "main", "latestCommit": BASE_SHA},
                }
            )
        if rest == f"/commits/{BASE_SHA}/merge-base":
            if params.get("otherCommitId") != HEAD_SHA:
                return self.not_found()
            return self.json({"id": MERGE_BASE_SHA})
        if rest == "/pull-requests/7/diff":
            if (params.get("sinceId"), params.get("untilId")) != (MERGE_BASE_SHA, HEAD_SHA):
                return self.not_found()
            return httpx.Response(200, text=DIFF_TEXT, headers={"content-type": "text/plain"})
        if rest == "/changes":
            if (params.get("since"), params.get("until")) != (MERGE_BASE_SHA, HEAD_SHA):
                return self.not_found()
            return self._paged(request, [self._change(change) for change in CANONICAL_CHANGES])
        if rest == "/files":
            if params.get("at") != self.head:
                return self.not_found()
            return self._paged(request, sorted(HEAD_FILES))
        if rest == "/pull-requests/7/activities":
            activities: list[object] = [{"action": "APPROVED", "user": {"slug": "zed"}}]
            for comment_id, author, body in COMMENTS:
                activities.append(
                    {
                        "action": "COMMENTED",
                        "comment": {
                            "id": comment_id,
                            "version": 0,
                            "text": body,
                            "author": {"slug": author, "name": author},
                        },
                    }
                )
            return self._paged(request, activities)
        if rest.startswith("/raw/"):
            content = HEAD_FILES.get(unquote(rest.removeprefix("/raw/")))
            if content is None:
                return self.not_found()
            return httpx.Response(
                200, content=content, headers={"content-type": "text/plain; charset=UTF-8"}
            )
        return self.not_found()

    @staticmethod
    def _change(change: tuple[str, str, str | None]) -> dict[str, object]:
        status, path, old = change
        entry: dict[str, object] = {"type": _BITBUCKET_TYPE[status], "path": {"toString": path}}
        if old is not None:
            entry["srcPath"] = {"toString": old}
        return entry


SleepLog = list[float]
ClientFactory = Callable[[httpx.MockTransport], httpx.Client]


def authorized_client(transport: httpx.MockTransport) -> httpx.Client:
    return httpx.Client(transport=transport, headers={"Authorization": f"Bearer {TOKEN_CANARY}"})
