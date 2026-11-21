from __future__ import annotations

from speccircuit_core.models import ChangedFile, OperationContext, PRDiff
from speccircuit_pr_review import BehaviorAnalysisInput
from speccircuit_pr_review.sources import code_sources, collect_changed_documents
from test_pr_review import FixtureBehaviorAnalyzer, FixtureVcs, make_orchestrator

_GUIDE = "No `position: absolute` unless the design overlays one element on another.\n"


def _context() -> OperationContext:
    return OperationContext(run_id="documents", actor="test", step=2)


def _vcs_with(files: dict[str, str]) -> FixtureVcs:
    vcs = FixtureVcs()
    vcs.files.update(files)
    vcs.base_files.update(files)
    vcs.repository_paths = tuple(vcs.files)
    return vcs


def test_collects_changed_text_files_and_skips_code_assets_and_lockfiles() -> None:
    vcs = _vcs_with(
        {
            "docs/SKILL.md": _GUIDE,
            "pnpm-lock.yaml": "lockfileVersion: 9\n",
            "web/logo.png": "binary",
            "web/oversized.md": "x" * 150,
            "web/nul.txt": "a\x00b",
            "web/added.md": "new\n",
        }
    )
    diff = PRDiff(
        text="",
        files=(
            ChangedFile(path="docs/SKILL.md", status="modified"),
            ChangedFile(path="src/service.py", status="modified"),
            ChangedFile(path="pnpm-lock.yaml", status="modified"),
            ChangedFile(path="web/logo.png", status="modified"),
            ChangedFile(path="web/oversized.md", status="modified"),
            ChangedFile(path="web/nul.txt", status="modified"),
            ChangedFile(path="web/added.md", status="added"),
        ),
    )
    collect = lambda side, revision, max_files=10: collect_changed_documents(  # noqa: E731
        vcs.metadata,
        diff,
        vcs,
        _context(),
        revision=revision,
        side=side,
        max_files=max_files,
        max_chars=100,
    )

    head = collect("head", vcs.metadata.source_revision)
    base = collect("base", vcs.metadata.target_revision)

    assert head == {"docs/SKILL.md": _GUIDE, "web/added.md": "new\n"}
    assert base == {"docs/SKILL.md": _GUIDE}
    assert list(collect("head", vcs.metadata.source_revision, max_files=1)) == ["docs/SKILL.md"]


def test_code_sources_drops_documents() -> None:
    assert code_sources({"a.ts": "x", "b.md": "y", "c.py": "z"}) == {"a.ts": "x", "c.py": "z"}


class RecordingBehaviorAnalyzer(FixtureBehaviorAnalyzer):
    def __init__(self) -> None:
        super().__init__()
        self.inputs: list[BehaviorAnalysisInput] = []

    def identify_candidates(self, input, context):  # type: ignore[no-untyped-def]
        self.inputs.append(input)
        return super().identify_candidates(input, context)


def test_changed_documents_reach_the_reviewer_but_not_behavior_analysis(tmp_path) -> None:
    vcs = _vcs_with({"docs/SKILL.md": _GUIDE})
    vcs.diff = PRDiff(
        text=vcs.diff.text,
        files=(*vcs.diff.files, ChangedFile(path="docs/SKILL.md", status="modified")),
    )
    analyzer = RecordingBehaviorAnalyzer()
    orchestrator, vcs, _llm, _knowledge, events, graph_store, artifacts = make_orchestrator(
        tmp_path / "review.sqlite", vcs=vcs, behavior_analyzer=analyzer
    )

    result = orchestrator.start(vcs.metadata.url, run_id="documents")

    assert result.status == "completed"
    head = artifacts.load_revision_sources("documents", "head")
    base = artifacts.load_revision_sources("documents", "base")
    assert head is not None and base is not None
    assert head.sources["docs/SKILL.md"] == _GUIDE
    assert base.sources["docs/SKILL.md"] == _GUIDE
    assert graph_store.get_file("documents", "docs/SKILL.md", None, None) == _GUIDE
    assert analyzer.inputs
    assert all(
        "docs/SKILL.md" not in item.head_sources and "docs/SKILL.md" not in item.base_sources
        for item in analyzer.inputs
    )
    fetched = next(
        event.payload["output"]
        for event in events.read("documents")
        if str(event.type) == "step_completed"
        and event.payload["name"] == "Fetch Revision Snapshots"
    )
    assert fetched["document_paths"] == ["docs/SKILL.md"]
