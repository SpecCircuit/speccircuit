"""Whole-revision text search: the index, grep_repo, and unchanged importers of the change."""

from __future__ import annotations

import dataclasses
import io
import json
import tarfile
from collections.abc import Mapping

import pytest

from speccircuit_core.events import EventType
from speccircuit_core.execution import ArtifactSink, SourceRevision
from speccircuit_core.graph import DependencyGraph, GraphStore
from speccircuit_core.runtime import InMemoryRepositorySearch, RuntimeTools
from speccircuit_core.runtime.loop import _CODE_READ_TOOLS, _EVIDENCE_TOOLS
from speccircuit_pr_review import PrReviewOrchestrator
from speccircuit_pr_review.repository_index import build_repository_search
from speccircuit_pr_review.sources import collect_dependent_sources
from support.db import scratch_database
from test_pr_review import FixtureVcs, make_orchestrator


def _tar(files: Mapping[str, bytes], *, prefix: str = "", gzip: bool = False) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz" if gzip else "w") as archive:
        for path, content in files.items():
            info = tarfile.TarInfo(f"{prefix}{path}")
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
        link = tarfile.TarInfo(f"{prefix}link.ts")
        link.type = tarfile.SYMTYPE
        link.linkname = "a.ts"
        archive.addfile(link)
    return buffer.getvalue()


def test_index_keeps_regular_text_files_and_records_what_it_skips() -> None:
    search = InMemoryRepositorySearch.from_tar(
        _tar(
            {
                "a.ts": b"export const close = 'close';\n",
                "node_modules/pkg/index.js": b"close\n",
                "logo.png": b"\x89PNG\x00\x01",
                "big.ts": b"x" * 2_000,
            }
        ),
        revision="r",
        max_file_bytes=1_000,
    )

    assert search.paths() == ("a.ts",)
    assert search.omitted == {
        "node_modules/pkg/index.js": "skipped",
        "logo.png": "binary",
        "big.ts": "limit",
    }
    assert search.read("a.ts") == "export const close = 'close';\n"
    assert search.read("link.ts") is None


def test_index_strips_the_generated_top_level_directory() -> None:
    search = InMemoryRepositorySearch.from_tar(
        _tar({"src/a.ts": b"a\n"}, prefix="acme-widget-abc123/", gzip=True),
        revision="r",
        strip_top_level=True,
    )

    assert search.paths() == ("src/a.ts",)


def test_search_is_literal_by_default_bounded_and_filterable() -> None:
    search = InMemoryRepositorySearch(
        revision="r",
        files={
            "components/Icon/IconUtils.ts": "case 'close':\n  return intl('Close');\n",
            "apps/Core/Modal.tsx": "<Icon name=\"close\" />\n<Icon name=\"close\" />\n",
            "apps/Core/regex.ts": "const pattern = 'a.c';\n",
        },
    )

    literal = search.search("a.c")
    assert [(match.path, match.line) for match in literal.matches] == [
        ("apps/Core/regex.ts", 1)
    ]
    regex = search.search(r"case '\w+':", regex=True)
    assert [match.text for match in regex.matches] == ["case 'close':"]
    scoped = search.search("close", path_glob="apps/**", limit=1)
    assert scoped.files_with_matches == 1 and scoped.truncated
    assert scoped.matches[0].path == "apps/Core/Modal.tsx"
    with pytest.raises(ValueError, match="invalid regular expression"):
        search.search("(", regex=True)
    with pytest.raises(ValueError, match="pattern must be"):
        search.search("x" * 201)


def _tools(search: InMemoryRepositorySearch | None, **kwargs) -> RuntimeTools:
    store = GraphStore(scratch_database())
    store.save("run-1", DependencyGraph(), {"snap.ts": "export const a = 1;\n"})
    return RuntimeTools("run-1", store, "", repository_search=search, **kwargs)


def test_grep_repo_is_offered_only_with_an_index_and_counts_as_evidence() -> None:
    assert "grep_repo" not in {tool.name for tool in _tools(None).definitions}

    tools = _tools(
        InMemoryRepositorySearch(
            revision="head", files={"lib/titles.ts": "switch (name) {\n  case 'close':\n"}
        )
    )

    assert "grep_repo" in {tool.name for tool in tools.definitions}
    assert tools.is_graph_read("grep_repo")
    assert "grep_repo" in _EVIDENCE_TOOLS and "grep_repo" not in _CODE_READ_TOOLS
    found = json.loads(tools.execute("grep_repo", {"pattern": "case 'close'"}))
    assert found == {
        "files_with_matches": 1,
        "matches": [{"line": 2, "path": "lib/titles.ts", "text": "case 'close':"}],
        "revision": "head",
    }
    invalid = json.loads(tools.execute("grep_repo", {"pattern": "(", "regex": True}))
    assert invalid["error"]["code"] == "invalid_input"


def test_get_file_reads_indexed_files_without_spending_the_fetch_limit() -> None:
    fetched: list[str] = []

    def fetch(path: str) -> str | None:
        fetched.append(path)
        return "fetched\n"

    tools = _tools(
        InMemoryRepositorySearch(revision="head", files={"lib/titles.ts": "indexed\n"}),
        fetch_file=fetch,
        max_fetched_files=1,
    )

    read = json.loads(tools.execute("get_file", {"path": "lib/titles.ts"}))
    assert read["content"] == "indexed\n" and "fetched" not in read
    assert fetched == []


_ICON_REPOSITORY = {
    "components/Icon/package.json": json.dumps({"name": "@acme/icon", "main": "index.ts"}),
    "components/Icon/index.ts": "export * from './IconUtils';\nexport {default} from './Icon';\n",
    "components/Icon/IconUtils.ts": "export const getTitle = (name: string) => name;\n",
    "components/Icon/Icon.tsx": "import {getTitle} from './IconUtils';\n",
    "apps/Core/Modal.tsx": "import {Icon} from '@acme/icon';\n",
    "apps/Core/Modal.test.tsx": "import {getTitle} from '@acme/icon';\n",
    "apps/Core/Unrelated.tsx": "const getTitle = 1;\n",
    "scripts/iconMigrate.ts": "// rewrites <Icon name> literals\n",
}


def test_dependents_include_direct_and_reexported_importers_tests_last() -> None:
    collection = collect_dependent_sources(
        ["components/Icon/IconUtils.ts", "scripts/iconMigrate.ts"],
        _ICON_REPOSITORY,
        exclude=(),
        max_files=2,
    )

    assert list(collection.sources) == ["apps/Core/Modal.tsx", "components/Icon/Icon.tsx"]
    assert collection.requested == (
        "apps/Core/Modal.tsx",
        "components/Icon/Icon.tsx",
        "components/Icon/index.ts",
        "apps/Core/Modal.test.tsx",
    )
    assert collection.omitted == {
        "components/Icon/index.ts": "limit",
        "apps/Core/Modal.test.tsx": "limit",
    }
    assert collection.limit_reached


def test_dependents_skip_snapshot_files_and_honor_a_zero_budget() -> None:
    skipped = collect_dependent_sources(
        ["components/Icon/IconUtils.ts"],
        _ICON_REPOSITORY,
        exclude=("components/Icon/Icon.tsx", "components/Icon/index.ts"),
        max_files=10,
    )
    assert "components/Icon/Icon.tsx" not in skipped.sources
    assert "apps/Core/Unrelated.tsx" not in skipped.requested

    off = collect_dependent_sources(
        ["components/Icon/IconUtils.ts"], _ICON_REPOSITORY, exclude=(), max_files=0
    )
    assert off.sources == {} and off.requested == ()


class _ArchiveProvider:
    def __init__(self, files: Mapping[str, str], *, fail: bool = False) -> None:
        self.files = files
        self.fail = fail
        self.calls: list[SourceRevision] = []

    def materialize_revision(
        self, source: SourceRevision, artifacts: ArtifactSink
    ) -> SourceRevision:
        self.calls.append(source)
        if self.fail:
            raise RuntimeError("archive refused")
        archive = _tar({path: text.encode() for path, text in self.files.items()})
        ref = artifacts.store(
            archive, media_type="application/x-tar", classification="revision_archive"
        )
        return source.model_copy(update={"revision_artifact": ref})


def test_build_repository_search_indexes_the_materialized_head() -> None:
    provider = _ArchiveProvider({"src/a.py": "A = 1\n"})

    search = build_repository_search(
        provider, repository="acme/widget", base_sha="b" * 40, head_sha="a" * 40
    )

    assert search.revision == "a" * 40 and search.paths() == ("src/a.py",)
    assert provider.calls[0].head_sha == "a" * 40


def _with_consumer() -> FixtureVcs:
    vcs = FixtureVcs()
    consumer = "from .service import run\nVALUE = run(1)\n"
    vcs.files["src/consumer.py"] = consumer
    vcs.base_files["src/consumer.py"] = consumer
    vcs.repository_paths = tuple(vcs.files)
    return vcs


def _orchestrator(tmp_path, provider: _ArchiveProvider, vcs: FixtureVcs):
    orchestrator, _vcs, llm, _knowledge, events, _graph, artifacts = make_orchestrator(
        tmp_path / "review.sqlite", vcs=vcs
    )
    dependencies = dataclasses.replace(orchestrator.dependencies, revision_archive=provider)
    return PrReviewOrchestrator(dependencies, orchestrator.config), llm, events, artifacts


def test_flow_adds_unchanged_importers_and_offers_grep_repo(tmp_path) -> None:
    vcs = _with_consumer()
    provider = _ArchiveProvider(vcs.files)
    orchestrator, llm, events, artifacts = _orchestrator(tmp_path, provider, vcs)

    result = orchestrator.start(vcs.metadata.url, run_id="indexed")

    assert result.status == "completed"
    # One archive download serves the snapshot step and the review step.
    assert len(provider.calls) == 1
    recorded = list(events.read("indexed"))
    snapshot = next(
        event.payload["output"]
        for event in recorded
        if str(event.type) == EventType.STEP_COMPLETED and event.payload.get("step") == 2
    )
    assert snapshot["dependent_paths"] == ["src/consumer.py"]
    for side in ("base", "head"):
        sources = artifacts.load_revision_sources("indexed", side).sources
        assert "src/consumer.py" in sources
    index_events = [event for event in recorded if str(event.type) == "repository_index"]
    assert [event.payload["status"] for event in index_events] == ["ready"]
    offered = {tool.name for tool in llm.requests[0].tools}
    assert "grep_repo" in offered
    assert "grep_repo searches the text" in llm.requests[0].system


def test_flow_degrades_to_the_import_neighborhood_when_the_archive_fails(tmp_path) -> None:
    vcs = _with_consumer()
    orchestrator, llm, events, artifacts = _orchestrator(
        tmp_path, _ArchiveProvider(vcs.files, fail=True), vcs
    )

    result = orchestrator.start(vcs.metadata.url, run_id="degraded")

    assert result.status == "completed"
    head = artifacts.load_revision_sources("degraded", "head").sources
    assert "src/consumer.py" not in head
    index_events = [
        event for event in events.read("degraded") if str(event.type) == "repository_index"
    ]
    assert [event.payload for event in index_events] == [
        {"status": "unavailable", "error_type": "RuntimeError"}
    ]
    assert "grep_repo" not in {tool.name for tool in llm.requests[0].tools}
