"""Snapshot coverage records every requested path and reports incompleteness."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from speccircuit_adapters import LocalGitRepository
from speccircuit_api.demo import DemoBehaviorAnalyzer
from speccircuit_core.events import EventType, SQLiteEventStore
from speccircuit_core.models import ChangedFile, OperationContext, PRDiff, SourceFile
from speccircuit_core.program import SnapshotCoverage
from speccircuit_pr_review import (
    LocalReviewDependencies,
    LocalReviewOrchestrator,
    ProviderTruncation,
    PrReviewArtifactStore,
    PrReviewConfig,
    build_changed_scope,
    build_snapshot_coverage,
    collect_changed_document_snapshot,
    excluded_changed_paths,
    filter_to_source_suffixes,
    unresolved_imports,
)
from speccircuit_pr_review.coverage import coverage_summary, reverse_edge_coverage
from speccircuit_pr_review.sources import _collect_source_snapshot
from support.db import migrated_url

_PY_SUFFIXES = frozenset({".py", ".ts", ".tsx", ".js", ".jsx"})


class _Files:
    def __init__(self, files: dict[str, str], failing: set[str] = frozenset()) -> None:
        self.files = files
        self.failing = set(failing)
        self.requests: list[str] = []

    def read(self, path: str) -> SourceFile:
        self.requests.append(path)
        if path in self.failing:
            raise OSError("provider read failed")
        return SourceFile(path=path, content=self.files[path])


def _collect(files: _Files, diff: PRDiff, *, max_files: int = 10, depth: int = 2):
    return _collect_source_snapshot(
        diff,
        files.files.keys(),
        files.read,
        max_files,
        max_dependency_depth=depth,
        side="head",
        source_suffixes=_PY_SUFFIXES,
    )


def _assert_accounted(coverage: SnapshotCoverage, requested: set[str]) -> None:
    collected = set(coverage.collected_paths)
    omitted = {item.path for item in coverage.omitted_paths}
    assert collected | omitted == requested
    assert not collected & omitted
    assert coverage.requested_paths == len(requested)


def test_every_requested_path_is_collected_or_omitted_with_a_reason() -> None:
    files = _Files(
        {
            "app/service.py": "from app import helper, broken, blob\nfrom app import extra\n",
            "app/helper.py": "VALUE = 1\n",
            "app/broken.py": "VALUE = 2\n",
            "app/blob.py": "\x00\x01binary",
            "app/extra.py": "VALUE = 3\n",
        },
        failing={"app/broken.py"},
    )
    diff = PRDiff(text="", files=(ChangedFile(path="app/service.py"),))
    collection = _collect(files, diff)

    assert collection.omitted == {"app/broken.py": "read_error", "app/blob.py": "binary"}
    assert set(collection.sources) == {"app/service.py", "app/helper.py", "app/extra.py"}
    assert set(collection.requested) == set(files.files) - {"app/__init__.py"}

    coverage = build_snapshot_coverage(
        collections=(collection,),
        sources=collection.sources,
        repository_paths=files.files.keys(),
    )
    _assert_accounted(coverage, set(collection.requested))
    assert coverage.partial
    reasons = {item.path: item.reason for item in coverage.omitted_paths}
    assert reasons == {"app/blob.py": "binary", "app/broken.py": "read_error"}


def test_file_budget_records_limit_omissions_and_flags_partial_coverage() -> None:
    files = _Files(
        {
            "app/service.py": "from app import a, b, c\n",
            "app/a.py": "A = 1\n",
            "app/b.py": "B = 1\n",
            "app/c.py": "C = 1\n",
        }
    )
    diff = PRDiff(text="", files=(ChangedFile(path="app/service.py"),))
    collection = _collect(files, diff, max_files=2)

    assert collection.limit_reached
    assert sorted(path for path, r in collection.omitted.items() if r == "limit") == [
        "app/b.py",
        "app/c.py",
    ]
    assert "app/b.py" not in files.requests
    coverage = build_snapshot_coverage(
        collections=(collection,),
        sources=collection.sources,
        repository_paths=files.files.keys(),
    )
    assert coverage.file_limit_reached and coverage.partial
    _assert_accounted(coverage, set(files.files))


def test_changed_source_read_failure_is_not_swallowed() -> None:
    files = _Files({"app/service.py": "x = 1\n"}, failing={"app/service.py"})
    with pytest.raises(OSError):
        _collect(files, PRDiff(text="", files=(ChangedFile(path="app/service.py"),)))


class _DocumentVcs:
    def __init__(self, files: dict[str, str], failing: set[str] = frozenset()) -> None:
        self.files = files
        self.failing = set(failing)

    def get_file(self, metadata, path, context, revision=None) -> SourceFile:
        if path in self.failing:
            raise OSError("unreadable")
        return SourceFile(path=path, content=self.files[path])


def test_changed_documents_record_binary_lockfile_size_limit_and_read_errors() -> None:
    vcs = _DocumentVcs(
        {
            "docs/guide.md": "Guide\n",
            "docs/huge.md": "x" * 50,
            "docs/nul.txt": "a\x00b",
            "docs/one.md": "1",
            "docs/two.md": "2",
        },
        failing={"docs/missing.md"},
    )
    diff = PRDiff(
        text="",
        files=tuple(
            ChangedFile(path=path)
            for path in (
                "docs/guide.md",
                "docs/huge.md",
                "docs/nul.txt",
                "docs/missing.md",
                "docs/one.md",
                "docs/two.md",
                "icons/logo.png",
                "uv.lock",
                "src/app.py",
            )
        ),
    )
    collection = collect_changed_document_snapshot(
        None,  # the fake provider ignores PR metadata
        diff,
        vcs,
        OperationContext(run_id="r", actor="test", step=2),
        revision="b" * 40,
        side="head",
        max_files=2,
        max_chars=10,
    )
    assert set(collection.sources) == {"docs/guide.md", "docs/one.md"}
    assert collection.omitted == {
        "icons/logo.png": "binary",
        "uv.lock": "unsupported_language",
        "docs/huge.md": "limit",
        "docs/nul.txt": "binary",
        "docs/missing.md": "read_error",
        "docs/two.md": "limit",
    }
    assert "src/app.py" not in collection.requested


def test_unsupported_languages_are_reported_from_filtered_changes() -> None:
    original = PRDiff(
        text="",
        files=(
            ChangedFile(path="src/service.ts"),
            ChangedFile(path="cmd/main.go"),
            ChangedFile(path="tools/build.py"),
            ChangedFile(path="data/rows.jsonl"),
            ChangedFile(path="icons/new.svg", status="added"),
            ChangedFile(path="gone.rb", status="deleted"),
        ),
    )
    filtered = filter_to_source_suffixes(original, frozenset({".ts"})).diff
    excluded = excluded_changed_paths(original, filtered, "head")
    assert excluded == {
        "cmd/main.go": "unsupported_language",
        "data/rows.jsonl": "unsupported_language",
        "icons/new.svg": "binary",
        "tools/build.py": "unsupported_language",
    }
    base_excluded = excluded_changed_paths(original, filtered, "base")
    assert "gone.rb" in base_excluded and "icons/new.svg" not in base_excluded

    coverage = build_snapshot_coverage(
        collections=(),
        sources={"src/service.ts": "export const x = 1;\n"},
        repository_paths=("src/service.ts",),
        excluded=excluded,
    )
    assert coverage.unsupported_languages == ("go", "python")
    _assert_accounted(
        coverage,
        {"src/service.ts", "cmd/main.go", "data/rows.jsonl", "icons/new.svg", "tools/build.py"},
    )


def test_coverage_is_deterministic_for_identical_inputs() -> None:
    def build(order: list[str]) -> SnapshotCoverage:
        sources = {path: f"# {path}\n" for path in order}
        collection_files = _Files(dict(sources))
        return build_snapshot_coverage(
            collections=(),
            sources=collection_files.files,
            repository_paths=reversed(order),
            excluded={"z/last.go": "unsupported_language", "a/first.png": "binary"},
            provider=ProviderTruncation(omitted_paths=("vendor/x.py", "vendor/a.py")),
        )

    first = build(["b.py", "a.py", "c/d.py"])
    second = build(["c/d.py", "a.py", "b.py"])
    assert first == second
    assert first.digest == second.digest
    assert coverage_summary(first) == coverage_summary(second)


_DIFF = """diff --git a/src/app.py b/src/app.py
index 1111111..2222222 100644
--- a/src/app.py
+++ b/src/app.py
@@ -1,3 +1,4 @@
 import os
--- a removed line that looks like a header
+++ an added line that looks like a header
+extra = 1
 value = 2
diff --git a/old/name.py b/new/name.py
similarity index 90%
rename from old/name.py
rename to new/name.py
@@ -2 +2 @@
-a = 1
+a = 2
diff --git a/assets/logo.png b/assets/logo.png
Binary files a/assets/logo.png and b/assets/logo.png differ
diff --git a/bin/run.sh b/bin/run.sh
old mode 100644
new mode 100755
diff --git a/src/new.py b/src/new.py
new file mode 100644
--- /dev/null
+++ b/src/new.py
@@ -0,0 +1,2 @@
+one = 1
+two = 2
diff --git a/src/gone.py b/src/gone.py
deleted file mode 100644
--- a/src/gone.py
+++ /dev/null
@@ -1 +0,0 @@
-gone = True
"""


def test_changed_scope_counts_additions_deletions_renames_binary_and_mode() -> None:
    diff = PRDiff(
        text=_DIFF,
        files=(
            ChangedFile(path="src/app.py"),
            ChangedFile(path="new/name.py", status="renamed", old_path="old/name.py"),
            ChangedFile(path="assets/logo.png"),
            ChangedFile(path="bin/run.sh"),
            ChangedFile(path="src/new.py", status="added"),
            ChangedFile(path="src/gone.py", status="deleted"),
        ),
    )
    scope = build_changed_scope(diff)
    by_path = {item.path: item for item in scope.files}
    assert [item.path for item in scope.files] == sorted(by_path)
    assert (by_path["src/app.py"].additions, by_path["src/app.py"].deletions) == (2, 1)
    renamed = by_path["new/name.py"]
    assert (renamed.change, renamed.previous_path, renamed.additions, renamed.deletions) == (
        "renamed",
        "old/name.py",
        1,
        1,
    )
    assert by_path["assets/logo.png"].binary
    assert by_path["bin/run.sh"].change == "mode_changed"
    assert (by_path["src/new.py"].change, by_path["src/new.py"].additions) == ("added", 2)
    assert (by_path["src/gone.py"].change, by_path["src/gone.py"].deletions) == ("deleted", 1)
    assert (scope.total_additions, scope.total_deletions) == (5, 3)
    assert not scope.truncated
    assert build_changed_scope(diff) == scope

    missing_section = PRDiff(
        text=_DIFF, files=(*diff.files, ChangedFile(path="src/unlisted.py"))
    )
    assert build_changed_scope(missing_section).truncated
    assert build_changed_scope(diff, truncated=True).truncated


def test_unresolved_imports_count_only_repository_local_targets() -> None:
    sources = {
        "app/service.py": (
            "import os\nimport requests\nfrom app import helper\nfrom app import missing\n"
            "from . import sibling\nfrom .gone import thing\n"
        ),
        "app/helper.py": "X = 1\n",
        "app/sibling.py": "Y = 1\n",
        "web/view.ts": (
            "import { a } from './present';\nimport { b } from './absent';\n"
            "import './styles.css';\nimport React from 'react';\n"
        ),
        "web/present.ts": "export const a = 1;\n",
    }
    repository = [*sources, "app/missing.py", "app/gone.py", "README.md"]
    found = unresolved_imports(sources, repository)
    assert found == (
        "app/service.py: .gone",
        "app/service.py: app",
        "web/view.ts: ./absent",
    )
    coverage = build_snapshot_coverage(
        collections=(), sources=sources, repository_paths=repository
    )
    assert coverage.unresolved_imports == 3
    assert coverage.partial


def test_reverse_edge_coverage_counts_changed_symbols_with_resolved_callers() -> None:
    sources = {
        "app/pay.py": "def pay(amount):\n    return amount\n\n\ndef unused():\n    return 0\n",
        "app/checkout.py": "from app.pay import pay\n\n\ndef checkout():\n    return pay(1)\n",
    }
    diff = (
        "diff --git a/app/pay.py b/app/pay.py\n--- a/app/pay.py\n+++ b/app/pay.py\n"
        "@@ -1,2 +1,2 @@\n def pay(amount):\n-    return 0\n+    return amount\n"
        "@@ -5,2 +5,2 @@\n def unused():\n-    return 1\n+    return 0\n"
    )
    edges = reverse_edge_coverage(sources, diff)
    assert edges.changed_symbols == 2
    assert edges.symbols_with_resolved_callers == 1
    assert edges.caller_edges == 1


def test_provider_truncation_makes_coverage_partial_and_names_omitted_paths() -> None:
    sources = {"src/app.py": "x = 1\n"}
    complete = build_snapshot_coverage(
        collections=(), sources=sources, repository_paths=sources
    )
    assert not complete.partial
    for provider in (
        ProviderTruncation(tree_truncated=True),
        ProviderTruncation(compare_truncated=True),
    ):
        partial = build_snapshot_coverage(
            collections=(), sources=sources, repository_paths=sources, provider=provider
        )
        assert partial.partial
        assert partial.digest != complete.digest
    named = build_snapshot_coverage(
        collections=(),
        sources=sources,
        repository_paths=sources,
        provider=ProviderTruncation(omitted_paths=("src/app.py", "src/deep.py")),
    )
    assert [(i.path, i.reason) for i in named.omitted_paths] == [
        ("src/deep.py", "provider_truncated")
    ]


def _git(repository: Path, *arguments: str) -> str:
    return subprocess.run(
        ("git", "-C", str(repository), *arguments), check=True, capture_output=True, text=True
    ).stdout.strip()


def test_local_flow_reports_coverage_in_step_output_and_to_the_sink(tmp_path: Path) -> None:
    repository = tmp_path / "repo"
    (repository / "src").mkdir(parents=True)
    _git(repository, "init", "-b", "main")
    _git(repository, "config", "user.email", "fixture@example.test")
    _git(repository, "config", "user.name", "Fixture")
    (repository / "src" / "helper.js").write_text("export const request = (v) => v;\n")
    (repository / "src" / "service.ts").write_text(
        "import { request } from './helper.js';\nexport const total = (v) => request(v);\n"
    )
    _git(repository, "add", ".")
    _git(repository, "commit", "-m", "base")
    (repository / "src" / "service.ts").write_text(
        "import { request } from './helper.js';\nimport { gone } from './gone';\n"
        "export const total = (v) => request(v) + 1;\n"
    )
    (repository / "tool.py").write_text("print('hi')\n")
    _git(repository, "add", ".")
    _git(repository, "commit", "-m", "head")

    received: list[tuple[str, str, SnapshotCoverage]] = []
    events = SQLiteEventStore(migrated_url(tmp_path / 'events.sqlite'))
    artifacts = PrReviewArtifactStore(tmp_path / "events.sqlite")
    try:
        orchestrator = LocalReviewOrchestrator(
            LocalReviewDependencies(
                repository=LocalGitRepository(repository, approved_roots=(tmp_path,)),
                repository_label="local/repo",
                event_store=events,
                artifacts=artifacts,
                behavior_analyzer=DemoBehaviorAnalyzer(),
                coverage_sink=lambda run_id, side, coverage: received.append(
                    (run_id, side, coverage)
                ),
            ),
            PrReviewConfig(),
        )
        result = orchestrator.start(str(repository), "HEAD~1", "HEAD", run_id="cov-run")
        outputs = [
            event.payload["output"]
            for event in events.read(result.run_id)
            if str(event.type) == EventType.STEP_COMPLETED
            and isinstance(event.payload.get("output"), dict)
            and "snapshot_coverage" in event.payload["output"]
        ]
    finally:
        artifacts.close()
        events.close()

    assert [(run_id, side) for run_id, side, _ in received] == [
        ("cov-run", "base"),
        ("cov-run", "head"),
    ]
    head = received[1][2]
    assert head.collected_paths == ("src/helper.js", "src/service.ts")
    assert head.unsupported_languages == ("python",)
    assert head.unresolved_imports == 1
    assert head.reverse_edges is not None
    assert head.changed_scope is not None and head.changed_scope.total_additions == 3
    summary = outputs[0]["snapshot_coverage"]["head"]
    assert summary["digest"] == head.digest
    assert summary["partial"] is True
    assert "src/" not in repr(outputs[0]["snapshot_coverage"])
