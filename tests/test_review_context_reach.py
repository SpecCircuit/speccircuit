"""The reviewer can reach code outside the diff: workspace packages, head files, libraries."""

from __future__ import annotations

import gzip
import io
import json
import tarfile
from collections.abc import Mapping
from pathlib import Path

import httpx
import pytest

from speccircuit_adapters import BitbucketProvider, NpmRegistry
from speccircuit_core.events import Recorder, SQLiteEventStore
from speccircuit_core.graph import DependencyGraph, GraphStore, WorkspaceResolver
from speccircuit_core.models import ChangedFile, OperationContext, PRDiff, SourceFile
from speccircuit_core.runtime import RuntimeTools
from speccircuit_pr_review.libraries import LockfileLibrarySource, locked_versions
from speccircuit_pr_review.sources import (
    _collect_source_snapshot,
    infer_first_hop_source_paths,
    workspace_resolver,
)
from support.db import migrated_url, scratch_database

_CONTEXT = OperationContext(run_id="run-1", actor="test")

_REPOSITORY = {
    "apps/Events/List.tsx": (
        "import {AgGrid} from '@acme-components/ag-grid';\n"
        "import {DateRangePicker} from '@acme-components/date-range-picker/Picker';\n"
        "import {helper} from './helper';\n"
    ),
    "apps/Events/helper.ts": "export const helper = 1;\n",
    "components/AgGrid/package.json": json.dumps(
        {"name": "@acme-components/ag-grid", "exports": {".": "./index.ts"}}
    ),
    "components/AgGrid/index.ts": "export {AgGrid} from './AgGrid';\n",
    "components/AgGrid/AgGrid.tsx": "export function AgGrid() { return null; }\n",
    "components/DateRangePicker/package.json": json.dumps(
        {"name": "@acme-components/date-range-picker", "main": "dist/index.js"}
    ),
    "components/DateRangePicker/src/index.ts": "export * from './Picker';\n",
    "components/DateRangePicker/Picker.tsx": "export function DateRangePicker() {}\n",
    "components/Unrelated/package.json": json.dumps({"name": "@acme-components/unrelated"}),
    "tsconfig.json": (
        "{\n  // root aliases\n  \"compilerOptions\": {\n    \"baseUrl\": \".\",\n"
        "    \"paths\": {\"@shared/*\": [\"shared/*\"],},\n  },\n}\n"
    ),
    "shared/format.ts": "export const format = 1;\n",
}


def _reader(reads: list[str]):
    def read(path: str) -> str | None:
        reads.append(path)
        return _REPOSITORY.get(path)

    return read


def test_workspace_resolver_maps_package_names_exports_and_tsconfig_paths() -> None:
    reads: list[str] = []
    resolver = WorkspaceResolver(_REPOSITORY, _reader(reads))

    assert resolver.resolve("@acme-components/ag-grid") == ("components/AgGrid/index.ts",)
    # The directory-name guess is read first, so one manifest read resolves it.
    assert [path for path in reads if path.endswith("package.json")] == [
        "components/AgGrid/package.json"
    ]
    assert resolver.resolve("@acme-components/date-range-picker/Picker") == (
        "components/DateRangePicker/Picker.tsx",
    )
    # A build-output entry point falls back to the source tree the snapshot holds.
    assert resolver.resolve("@acme-components/date-range-picker") == (
        "components/DateRangePicker/src/index.ts",
    )
    assert resolver.resolve("@shared/format") == ("shared/format.ts",)
    before = len(reads)
    assert resolver.resolve("react") == ()
    assert len(reads) == before  # a third-party name reads no manifests
    assert resolver.resolve("@acme-components/missing") == ()


def test_workspace_resolver_bounds_manifest_reads() -> None:
    reads: list[str] = []
    resolver = WorkspaceResolver(_REPOSITORY, _reader(reads), max_manifest_reads=1)

    assert resolver.resolve("@acme-components/unrelated") == ()
    assert len(reads) == 1


def test_first_hop_follows_workspace_imports_after_relative_ones() -> None:
    resolver = WorkspaceResolver(_REPOSITORY, _reader([]))
    candidates = infer_first_hop_source_paths(
        {"apps/Events/List.tsx": _REPOSITORY["apps/Events/List.tsx"]}, _REPOSITORY, resolver
    )

    assert candidates == (
        "apps/Events/helper.ts",
        "components/AgGrid/index.ts",
        "components/DateRangePicker/Picker.tsx",
    )
    # Without a resolver the old relative-only behavior is unchanged.
    assert infer_first_hop_source_paths(
        {"apps/Events/List.tsx": _REPOSITORY["apps/Events/List.tsx"]}, _REPOSITORY
    ) == ("apps/Events/helper.ts",)


def test_snapshot_collection_reaches_workspace_package_internals() -> None:
    def read_file(path: str) -> SourceFile:
        return SourceFile(path=path, content=_REPOSITORY[path], revision="head")

    diff = PRDiff(
        text="",
        files=(ChangedFile(path="apps/Events/List.tsx", status="modified"),),
    )
    collection = _collect_source_snapshot(
        diff,
        _REPOSITORY,
        read_file,
        20,
        max_dependency_depth=3,
        side="head",
        source_suffixes=frozenset({".ts", ".tsx"}),
        resolver=workspace_resolver(_REPOSITORY, read_file),
    )

    # Two hops: the package entry, then the component file it re-exports.
    assert "components/AgGrid/index.ts" in collection.sources
    assert "components/AgGrid/AgGrid.tsx" in collection.sources
    assert "components/DateRangePicker/Picker.tsx" in collection.sources


def _tools(**kwargs) -> RuntimeTools:
    store = GraphStore(scratch_database())
    store.save("run-1", DependencyGraph(), {"snap.ts": "export const a = 1;\n"})
    return RuntimeTools("run-1", store, "", **kwargs)


def test_get_file_fetches_head_paths_outside_the_snapshot_within_a_limit() -> None:
    fetched: list[str] = []
    files = {"a.ts": "one\ntwo\nthree\n", "b.ts": "b\n"}

    def fetch(path: str) -> str | None:
        fetched.append(path)
        return files.get(path)

    tools = _tools(fetch_file=fetch, max_fetched_files=2)
    assert "fetched on demand" in next(
        tool.description for tool in tools.definitions if tool.name == "get_file"
    )

    snap = json.loads(tools.execute("get_file", {"path": "snap.ts"}))
    assert snap["content"] == "export const a = 1;\n" and "fetched" not in snap
    sliced = json.loads(tools.execute("get_file", {"path": "a.ts", "start_line": 2, "end_line": 2}))
    assert sliced == {
        "content": "two\n",
        "end_line": 2,
        "fetched": True,
        "path": "a.ts",
        "start_line": 2,
    }
    # A repeat read is served from memory and does not spend the limit.
    json.loads(tools.execute("get_file", {"path": "a.ts"}))
    missing = json.loads(tools.execute("get_file", {"path": "gone.ts"}))
    assert missing["error"]["code"] == "not_found"
    spent = json.loads(tools.execute("get_file", {"path": "b.ts"}))
    assert spent["error"]["code"] == "fetch_limit"
    assert fetched == ["a.ts", "gone.ts"]


def test_get_file_without_fetcher_keeps_snapshot_only_behavior() -> None:
    tools = _tools()
    result = json.loads(tools.execute("get_file", {"path": "other.ts"}))
    assert result["error"] == {"code": "not_found", "message": "file not found in source snapshot"}
    assert "get_library_file" not in {tool.name for tool in tools.definitions}


class _Registry:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def package_files(
        self, name: str, version: str, context: OperationContext
    ) -> Mapping[str, str]:
        self.calls.append((name, version))
        if name != "react-aria":
            raise LookupError("unknown package")
        return {"package.json": "{}", "dist/radio/useRadio.mjs": "let tabIndex = -1;\n"}


_PNPM_LOCK = """lockfileVersion: '9.0'

packages:

  '@react-aria/radio@3.13.1':
    resolution: {integrity: sha512-x}

  react-aria@3.51.0:
    resolution: {integrity: sha512-y}

  react-aria@3.52.1:
    resolution: {integrity: sha512-z}

snapshots:

  react-aria@3.52.1(react@18.3.1):
    dependencies: {}
"""


def test_locked_versions_reads_pnpm_npm_and_yarn_lockfiles() -> None:
    assert locked_versions({"pnpm-lock.yaml": _PNPM_LOCK}, "react-aria") == ["3.52.1", "3.51.0"]
    assert locked_versions({"pnpm-lock.yaml": _PNPM_LOCK}, "@react-aria/radio") == ["3.13.1"]
    npm = json.dumps(
        {"packages": {"": {}, "node_modules/clsx": {"version": "2.1.1"}}}
    )
    assert locked_versions({"package-lock.json": npm}, "clsx") == ["2.1.1"]
    yarn = 'clsx@^2.0.0:\n  version "2.1.0"\n  resolved "x"\n'
    assert locked_versions({"yarn.lock": yarn}, "clsx") == ["2.1.0"]


def test_library_tool_serves_the_lockfile_pinned_version() -> None:
    registry = _Registry()
    reads: list[str] = []

    def read_repository_file(path: str) -> str | None:
        reads.append(path)
        return _PNPM_LOCK if path == "pnpm-lock.yaml" else None

    source = LockfileLibrarySource(registry, read_repository_file, _CONTEXT)
    tools = _tools(library_source=source)
    assert "get_library_file" in {tool.name for tool in tools.definitions}
    assert reads == []  # lockfiles are only read when a library is first requested

    listing = json.loads(tools.execute("get_library_file", {"package": "react-aria"}))
    assert listing["version"] == "3.52.1"
    assert listing["other_locked_versions"] == ["3.51.0"]
    assert listing["files"] == ["dist/radio/useRadio.mjs", "package.json"]

    file = json.loads(
        tools.execute(
            "get_library_file",
            {
                "package": "react-aria@3.51.0",
                "path": "node_modules/react-aria/dist/radio/useRadio.mjs",
            },
        )
    )
    assert file["content"] == "let tabIndex = -1;\n"
    assert file["version"] == "3.51.0"
    assert registry.calls == [("react-aria", "3.52.1"), ("react-aria", "3.51.0")]

    unpinned = json.loads(tools.execute("get_library_file", {"package": "lodash"}))
    assert unpinned["error"]["code"] == "not_found"
    traversal = json.loads(
        tools.execute("get_library_file", {"package": "react-aria", "path": "../secret"})
    )
    assert traversal["error"]["code"] == "not_found"


@pytest.fixture
def recorder(tmp_path: Path):
    store = SQLiteEventStore(migrated_url(tmp_path / "events.db"))
    try:
        yield store, Recorder(store, "run-1", "test-adapter")
    finally:
        store.close()


def _tarball(files: Mapping[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as bundle:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            bundle.addfile(info, io.BytesIO(data))
    return gzip.compress(buffer.getvalue())


def test_npm_registry_fetches_text_files_without_credentials(recorder) -> None:
    store, rec = recorder
    seen: list[httpx.Request] = []
    archive = _tarball(
        {
            "package/package.json": b'{"name": "@scope/pkg"}',
            "package/dist/index.mjs": b"export const x = 1;\n",
            "package/logo.png": b"\x89PNG\x00\x01",
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.raw_path == b"/@scope%2Fpkg/1.0.0":
            return httpx.Response(
                200,
                json={"dist": {"tarball": "https://registry.example.test/@scope/pkg/-/pkg-1.0.0.tgz"}},
            )
        if request.url.raw_path == b"/@scope/pkg/-/pkg-1.0.0.tgz":
            return httpx.Response(200, content=archive)
        return httpx.Response(404)

    registry = NpmRegistry(
        base_url="https://registry.example.test",
        recorder=rec,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    files = registry.package_files("@scope/pkg", "1.0.0", _CONTEXT)

    assert dict(files) == {
        "dist/index.mjs": "export const x = 1;\n",
        "package.json": '{"name": "@scope/pkg"}',
    }
    assert all("authorization" not in request.headers for request in seen)
    # Cached: a second read makes no request.
    registry.package_files("@scope/pkg", "1.0.0", _CONTEXT)
    assert len(seen) == 2
    with pytest.raises(LookupError):
        registry.package_files("missing", "1.0.0", _CONTEXT)
    egress = [event for event in store.read("run-1") if event.type == "data_egress"]
    assert {event.payload["adapter"] for event in egress} == {"npm_registry"}


def test_npm_registry_refuses_tarballs_hosted_elsewhere(recorder) -> None:
    _store, rec = recorder

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"dist": {"tarball": "https://evil.test/pkg.tgz"}})

    registry = NpmRegistry(
        base_url="https://registry.example.test",
        recorder=rec,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(RuntimeError, match="outside the configured registry"):
        registry.package_files("pkg", "1.0.0", _CONTEXT)


def test_bitbucket_raw_json_file_is_returned_verbatim(recorder) -> None:
    _store, rec = recorder
    manifest = '{"name": "@acme/widget", "content": 1}'

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/pull-requests/7"):
            return httpx.Response(
                200,
                json={
                    "id": 7,
                    "title": "t",
                    "author": {"user": {"displayName": "Ada"}},
                    "fromRef": {"displayId": "f", "latestCommit": "a" * 40},
                    "toRef": {"displayId": "m", "latestCommit": "b" * 40},
                },
            )
        assert request.url.path.endswith("/raw/components/Widget/package.json")
        return httpx.Response(
            200, content=manifest.encode(), headers={"content-type": "application/json"}
        )

    provider = BitbucketProvider(
        base_url="https://stash.example.test",
        recorder=rec,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    metadata = provider.get_pull_request(
        "https://stash.example.test/projects/PROJ/repos/repo/pull-requests/7", _CONTEXT
    )
    source = provider.get_file(metadata, "components/Widget/package.json", _CONTEXT)
    assert source.content == manifest


class _BigLibrary:
    def __init__(self, content: str, files: list[str]) -> None:
        self.content = content
        self.files = files

    def read(self, package: str, path: str | None) -> Mapping[str, object]:
        if path is None:
            return {"package": package, "files": list(self.files)}
        return {"package": package, "path": path, "content": self.content}


def _paged_tools(**kwargs) -> RuntimeTools:
    long_file = "".join(f"line {number:04d}\n" for number in range(1, 501))
    store = GraphStore(scratch_database())
    store.save(
        "run-1",
        DependencyGraph(),
        {"big.ts": long_file, "small.ts": "export const a = 1;\n", "min.js": "x" * 500},
    )
    return RuntimeTools("run-1", store, "", **kwargs)


def test_long_file_reads_return_a_page_and_say_where_the_rest_starts() -> None:
    tools = _paged_tools(max_read_chars=100)
    assert "next_start_line" in next(
        tool.description for tool in tools.definitions if tool.name == "get_file"
    )

    first = json.loads(tools.execute("get_file", {"path": "big.ts"}))
    # Each line is 10 characters, so ten whole lines fit in 100.
    assert first["content"] == "".join(f"line {n:04d}\n" for n in range(1, 11))
    assert first["truncated"] is True
    assert first["total_lines"] == 500
    assert first["returned_lines"] == [1, 10]
    assert first["next_start_line"] == 11

    page = json.loads(
        tools.execute("get_file", {"path": "big.ts", "start_line": 11, "end_line": 15})
    )
    assert page["content"] == "".join(f"line {n:04d}\n" for n in range(11, 16))
    assert "truncated" not in page

    # A ranged read is bounded too, so asking for everything cannot bypass the limit.
    wide = json.loads(
        tools.execute("get_file", {"path": "big.ts", "start_line": 491, "end_line": 9999})
    )
    assert wide["content"] == "".join(f"line {n:04d}\n" for n in range(491, 501))
    assert "truncated" not in wide

    minified = json.loads(tools.execute("get_file", {"path": "min.js"}))
    assert minified["content"] == "x" * 100
    assert minified["returned_lines"] == [1, 1]


def test_reads_within_the_limit_are_unchanged() -> None:
    small = json.loads(_paged_tools().execute("get_file", {"path": "small.ts"}))
    assert small == {
        "content": "export const a = 1;\n",
        "end_line": None,
        "path": "small.ts",
        "start_line": None,
    }
    unbounded = json.loads(
        _paged_tools(max_read_chars=None).execute("get_file", {"path": "big.ts"})
    )
    assert "truncated" not in unbounded and unbounded["content"].count("\n") == 500
    with pytest.raises(ValueError):
        _paged_tools(max_read_chars=0)


def test_fetched_and_library_reads_are_paged_with_the_same_limit() -> None:
    long_file = "".join(f"line {number:04d}\n" for number in range(1, 101))
    tools = _paged_tools(
        max_read_chars=50,
        fetch_file=lambda path: long_file,
        max_fetched_files=1,
        library_source=_BigLibrary(long_file, [f"dist/file{n:03d}.d.ts" for n in range(200)]),
    )

    fetched = json.loads(tools.execute("get_file", {"path": "outside.ts"}))
    assert fetched["fetched"] is True and fetched["returned_lines"] == [1, 5]

    library = json.loads(
        tools.execute("get_library_file", {"package": "ag-grid", "path": "types.d.ts"})
    )
    assert library["content"] == "".join(f"line {n:04d}\n" for n in range(1, 6))
    assert library["next_start_line"] == 6
    paged = json.loads(
        tools.execute(
            "get_library_file",
            {"package": "ag-grid", "path": "types.d.ts", "start_line": 6, "end_line": 7},
        )
    )
    assert paged["content"] == "line 0006\nline 0007\n" and "truncated" not in paged

    listing = json.loads(tools.execute("get_library_file", {"package": "ag-grid"}))
    assert listing["truncated"] is True and listing["total_files"] == 200
    assert 0 < len(listing["files"]) < 200
    assert len(json.dumps(listing["files"])) <= 50 + 10
