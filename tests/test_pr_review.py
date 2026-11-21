from __future__ import annotations

import base64
import json
from collections.abc import Sequence
from typing import Literal
from urllib.parse import unquote

import httpx
import pytest

from speccircuit_adapters import GitHubProvider
from speccircuit_api.demo import (
    DEMO_BASE_REVISION,
    DEMO_HEAD_REVISION,
    DEMO_PR_URL,
    DemoBehaviorAnalyzer,
    DemoVcsProvider,
)
from speccircuit_core.behavior import (
    ActionDraftStep,
    ActionStepPatch,
    BehaviorDraft,
    BehaviorModel,
    SourceRef,
    UpdateStepCommand,
)
from speccircuit_core.events import EventType, Recorder, SQLiteEventStore
from speccircuit_core.graph import GraphStore
from speccircuit_core.models import (
    ChangedFile,
    KnowledgeNote,
    KnowledgeRef,
    LLMContent,
    LLMRequest,
    LLMTurn,
    LLMUsage,
    OperationContext,
    PRDiff,
    PRMetadata,
    RevisionDiff,
    SourceFile,
    ToolUse,
)
from speccircuit_core.policy import AttentionPolicy
from speccircuit_core.ports import TransientProviderError
from speccircuit_core.projections import ProjectionStore
from speccircuit_pr_review import (
    BEHAVIOR_RERUN_KEY,
    BEHAVIOR_STEP_NAME,
    COMPLETE_STEP_NAME,
    BehaviorAnalysisInput,
    BehaviorImpactAnalysis,
    BehaviorImpactCandidate,
    HeadMutationProposal,
    PrReviewArtifactStore,
    PrReviewConfig,
    PrReviewDependencies,
    PrReviewOrchestrator,
    build_behavior_comparison,
    collect_source_paths,
    filter_added_assets,
    filter_non_reviewable_files,
)
from support.db import migrated_path, migrated_url, scratch_database

_CHANGED_MARKER = "RAW_CHANGED_SOURCE_MARKER"
_NEIGHBOR_MARKER = "RAW_NEIGHBOR_SOURCE_MARKER"
_DIFF_MARKER = "RAW_DIFF_MARKER"


class FixtureVcs:
    def __init__(self, *, effective_base_revision: str | None = None) -> None:
        self.metadata = PRMetadata(
            url="https://example.test/repositories/acme/widget/pull-requests/7",
            repository="acme/widget",
            pull_request_id="7",
            title="Correct the calculation",
            author="developer",
            source_branch="fix-calculation",
            target_branch="main",
            description="Use the shared helper for the calculation.",
            source_revision="a" * 40,
            target_revision="b" * 40,
        )
        self.effective_base_revision = (
            effective_base_revision or self.metadata.target_revision
        )
        self.diff = PRDiff(
            text=(
                "diff --git a/src/service.py b/src/service.py\n"
                "--- a/src/service.py\n"
                "+++ b/src/service.py\n"
                "@@ -1,4 +1,5 @@\n"
                " from .helper import calculate\n"
                f"+MARKER = '{_DIFF_MARKER}'\n"
                " def run(value):\n"
                "-    return value\n"
                "+    return calculate(value)\n"
            ),
            files=(ChangedFile(path="src/service.py", status="modified"),),
        )
        self.files = {
            "src/service.py": (
                "from .helper import calculate\n"
                f"MARKER = '{_CHANGED_MARKER}'\n"
                "def run(value):\n"
                "    return calculate(value)\n"
            ),
            "src/helper.py": (
                "from .deep import normalize\n"
                f"MARKER = '{_NEIGHBOR_MARKER}'\n"
                "def calculate(value):\n"
                "    return normalize(value) + 1\n"
            ),
            "src/deep.py": "def normalize(value):\n    return value\n",
            "src/unrelated.py": "UNRELATED_RAW_MARKER = True\n",
            "web/view.tsx": "import { formatValue } from './format';\n",
            "web/format.ts": "export const formatValue = (value: number) => `${value}`;\n",
            "web/app.js": "import { View } from './view-component';\n",
            "web/view-component.jsx": "export const View = () => null;\n",
        }
        self.base_files = dict(self.files)
        self.base_files["src/service.py"] = (
            "from .helper import calculate\n"
            f"MARKER = '{_CHANGED_MARKER}'\n"
            "def run(value):\n"
            "    return value\n"
        )
        self.repository_paths = tuple(self.files)
        self.file_requests: list[str] = []
        self.file_revisions: list[str | None] = []
        self.list_revisions: list[str | None] = []
        self.diff_revisions: list[tuple[str | None, str | None]] = []

    def get_pull_request(self, url: str, context: OperationContext) -> PRMetadata:
        assert url == self.metadata.url
        assert context.step == 1
        return self.metadata

    def get_diff(
        self,
        pull_request: PRMetadata,
        context: OperationContext,
        *,
        base_revision: str | None = None,
        head_revision: str | None = None,
    ) -> RevisionDiff:
        assert pull_request == self.metadata
        assert context.step == 2
        self.diff_revisions.append((base_revision, head_revision))
        return RevisionDiff(
            base_revision=self.effective_base_revision,
            head_revision=self.metadata.source_revision,
            diff=self.diff,
        )

    def list_repository_files(
        self,
        pull_request: PRMetadata,
        context: OperationContext,
        *,
        revision: str | None = None,
    ) -> tuple[str, ...]:
        assert pull_request == self.metadata
        assert context.step == 2
        self.list_revisions.append(revision)
        self._files_for_revision(revision)
        return self.repository_paths

    def get_file(
        self,
        pull_request: PRMetadata,
        path: str,
        context: OperationContext,
        *,
        revision: str | None = None,
    ) -> SourceFile:
        assert pull_request == self.metadata
        self.file_requests.append(path)
        self.file_revisions.append(revision)
        files = self._files_for_revision(revision)
        return SourceFile(
            path=path,
            content=files[path],
            revision=revision or self.metadata.source_revision,
        )

    def _files_for_revision(self, revision: str | None) -> dict[str, str]:
        if revision in {None, self.metadata.source_revision}:
            return self.files
        if revision in {self.metadata.target_revision, self.effective_base_revision}:
            return self.base_files
        raise ValueError("unknown fixture revision")


class FixtureBehaviorAnalyzer:
    def __init__(self) -> None:
        self.identify_calls = 0

    def identify_candidates(
        self, input: BehaviorAnalysisInput, context: OperationContext
    ) -> BehaviorImpactAnalysis:
        del context
        self.identify_calls += 1
        return BehaviorImpactAnalysis(
            candidates=(
                BehaviorImpactCandidate(
                    key="run-return-value",
                    title="Run calculation",
                    classification="behavior_modified",
                    rationale="The run function now returns the helper result.",
                    confidence="high",
                    evidence=(
                        SourceRef(
                            repo_relative_path="src/service.py",
                            revision=input.base_sha,
                            start_line=4,
                            end_line=4,
                            role="implementation",
                        ),
                        SourceRef(
                            repo_relative_path="src/service.py",
                            revision=input.head_sha,
                            start_line=4,
                            end_line=4,
                            role="implementation",
                        ),
                    ),
                ),
            ),
        )

    def build_behavior(
        self,
        candidate: BehaviorImpactCandidate,
        input: BehaviorAnalysisInput,
        side: Literal["base", "head"],
        context: OperationContext,
    ) -> BehaviorDraft:
        del candidate, context
        if side != "base":
            raise ValueError("modified fixture behavior must start from base")
        return BehaviorDraft(
            title="Run calculation",
            body=(
                ActionDraftStep(
                    key="return-value",
                    title="Return original value",
                    source_refs=(
                        SourceRef(
                            repo_relative_path="src/service.py",
                            revision=input.base_sha,
                            start_line=4,
                            end_line=4,
                            role="implementation",
                        ),
                    ),
                    confidence="high",
                ),
            ),
        )

    def propose_head_mutation(
        self,
        candidate: BehaviorImpactCandidate,
        base_model: BehaviorModel,
        input: BehaviorAnalysisInput,
        context: OperationContext,
    ) -> HeadMutationProposal:
        del candidate, context
        evidence = SourceRef(
            repo_relative_path="src/service.py",
            revision=input.head_sha,
            start_line=4,
            end_line=4,
            role="implementation",
        )
        return HeadMutationProposal(
            base_behavior_revision=base_model.revision,
            commands=(
                UpdateStepCommand(
                    command_id="update-run-return-value",
                    step_id=base_model.body[0].id,
                    patch=ActionStepPatch(
                        title="Return the calculated value",
                        source_refs=(evidence,),
                    ),
                    evidence=(evidence,),
                    confidence="high",
                ),
            ),
            summary="Run now returns the calculated value.",
            confidence="high",
        )


class FailingFixtureBehaviorAnalyzer(FixtureBehaviorAnalyzer):
    def identify_candidates(
        self, input: BehaviorAnalysisInput, context: OperationContext
    ) -> BehaviorImpactAnalysis:
        del input, context
        self.identify_calls += 1
        raise RuntimeError("private analyzer failure")


class RecoveringFixtureBehaviorAnalyzer(FixtureBehaviorAnalyzer):
    """Fails until ``failing`` is cleared, standing in for a transient/bounded failure."""

    def __init__(self) -> None:
        super().__init__()
        self.failing = True

    def identify_candidates(
        self, input: BehaviorAnalysisInput, context: OperationContext
    ) -> BehaviorImpactAnalysis:
        if self.failing:
            self.identify_calls += 1
            del input, context
            raise RuntimeError("private analyzer failure")
        return super().identify_candidates(input, context)


class ScriptedLlm:
    def __init__(self, turns: Sequence[LLMTurn] | None = None) -> None:
        self.turns = list(turns or scripted_turns())
        self.requests: list[LLMRequest] = []
        self.contexts: list[OperationContext] = []

    def complete(self, request: LLMRequest, context: OperationContext) -> LLMTurn:
        self.requests.append(request)
        self.contexts.append(context)
        if not self.turns:
            raise AssertionError("unexpected LLM call")
        return self.turns.pop(0)


class FakeKnowledgeStore:
    def __init__(self) -> None:
        self.writes: list[tuple[KnowledgeNote, OperationContext]] = []

    def write(self, note: KnowledgeNote, context: OperationContext) -> KnowledgeRef:
        self.writes.append((note, context))
        return KnowledgeRef(key=note.key, path=f"vault://{note.key}", title=note.title)

    def get(self, key: str, context: OperationContext) -> KnowledgeNote | None:
        return None

    def search(
        self, query: str, context: OperationContext, *, limit: int = 10
    ) -> tuple[KnowledgeRef, ...]:
        return ()


def scripted_turns() -> tuple[LLMTurn, LLMTurn]:
    tool_turn = LLMTurn(
        content=(
            LLMContent(
                type="tool_use",
                tool_use=ToolUse(
                    id="read-source",
                    name="get_file",
                    input={"path": "src/service.py", "start_line": 3, "end_line": 4},
                ),
            ),
        ),
        stop_reason="tool_use",
        usage=LLMUsage(tokens_in=20, tokens_out=4, cost=0.02),
    )
    result = {
        "findings": [
            {
                "category": "correctness",
                "severity": "high",
                "file": "src/service.py",
                "lines": [4, 4],
                "explanation": "The new helper changes the returned value.",
                "confidence": 0.91,
            }
        ],
        "summary": "One correctness finding.",
        "confidence": 0.88,
    }
    final_turn = LLMTurn(
        content=(LLMContent(type="text", text=json.dumps(result)),),
        stop_reason="end_turn",
        usage=LLMUsage(tokens_in=30, tokens_out=12, cost=0.03),
    )
    return tool_turn, final_turn


def make_orchestrator(
    database,
    *,
    vcs: FixtureVcs | None = None,
    llm: ScriptedLlm | None = None,
    knowledge: FakeKnowledgeStore | None = None,
    event_store: SQLiteEventStore | None = None,
    behavior_analyzer: FixtureBehaviorAnalyzer | None = None,
    threshold: int = 100,
    max_tokens: int = 4096,
    thinking: str | None = None,
) -> tuple[
    PrReviewOrchestrator,
    FixtureVcs,
    ScriptedLlm,
    FakeKnowledgeStore,
    SQLiteEventStore,
    GraphStore,
    PrReviewArtifactStore,
]:
    selected_vcs = vcs or FixtureVcs()
    selected_llm = llm or ScriptedLlm()
    selected_knowledge = knowledge or FakeKnowledgeStore()
    selected_events = event_store or SQLiteEventStore(migrated_url(database))
    selected_behavior_analyzer = behavior_analyzer or FixtureBehaviorAnalyzer()
    graph = GraphStore(migrated_path(database))
    artifacts = PrReviewArtifactStore(migrated_path(database))
    dependencies = PrReviewDependencies(
        vcs=selected_vcs,
        llm=selected_llm,
        knowledge=selected_knowledge,
        event_store=selected_events,
        graph_store=graph,
        artifacts=artifacts,
        behavior_analyzer=selected_behavior_analyzer,
    )
    orchestrator = PrReviewOrchestrator(
        dependencies,
        PrReviewConfig(
            tool_call_budget=2,
            max_turns=3,
            max_blast_radius=threshold,
            max_source_files=4,
            max_tokens=max_tokens,
            thinking=thinking,
            model="fixture-model",
        ),
    )
    return (
        orchestrator,
        selected_vcs,
        selected_llm,
        selected_knowledge,
        selected_events,
        graph,
        artifacts,
    )


def test_collect_source_paths_is_changed_first_hop_only_and_bounded() -> None:
    vcs = FixtureVcs()
    diff = PRDiff(
        text="",
        files=(
            ChangedFile(path="src/service.py"),
            ChangedFile(path="web/view.tsx"),
            ChangedFile(path="deleted.py", status="deleted"),
        ),
    )
    context = OperationContext(run_id="sources", actor="test", step=2)

    sources = collect_source_paths(
        vcs.metadata,
        diff,
        vcs.repository_paths,
        vcs,
        context,
        max_files=4,
        max_dependency_depth=1,
    )

    assert list(sources) == [
        "src/service.py",
        "web/view.tsx",
        "src/helper.py",
        "web/format.ts",
    ]
    assert vcs.file_requests[:2] == ["src/service.py", "web/view.tsx"]
    assert "src/unrelated.py" not in vcs.file_requests
    assert "deleted.py" not in vcs.file_requests

    vcs.file_requests.clear()
    limited = collect_source_paths(
        vcs.metadata,
        diff,
        vcs.repository_paths,
        vcs,
        context,
        max_files=3,
        max_dependency_depth=1,
    )
    assert set(limited) == {"src/helper.py", "src/service.py", "web/view.tsx"}
    assert vcs.file_requests == ["src/service.py", "web/view.tsx", "src/helper.py"]

    vcs.files.pop("src/helper.py")
    optional_missing = collect_source_paths(
        vcs.metadata,
        PRDiff(text="", files=(ChangedFile(path="src/service.py"),)),
        vcs.repository_paths,
        vcs,
        context,
        max_files=2,
    )
    assert optional_missing == {"src/service.py": vcs.files["src/service.py"]}

    vcs.files.pop("src/service.py")
    with pytest.raises(KeyError):
        collect_source_paths(
            vcs.metadata,
            PRDiff(text="", files=(ChangedFile(path="src/service.py"),)),
            vcs.repository_paths,
            vcs,
            context,
            max_files=2,
        )


def test_collect_source_paths_supports_js_dependencies_and_explicit_revision() -> None:
    vcs = FixtureVcs()
    revision = "b" * 40
    sources = collect_source_paths(
        vcs.metadata,
        PRDiff(text="", files=(ChangedFile(path="web/app.js"),)),
        vcs.repository_paths,
        vcs,
        OperationContext(run_id="js-sources", actor="test", step=2),
        max_files=2,
        max_dependency_depth=1,
        revision=revision,
    )

    assert list(sources) == ["web/app.js", "web/view-component.jsx"]
    assert vcs.file_requests == ["web/app.js", "web/view-component.jsx"]
    assert vcs.file_revisions == [revision, revision]


def test_collect_source_paths_selects_added_deleted_and_renamed_paths_by_side() -> None:
    vcs = FixtureVcs()
    side_files = {
        "src/added.py": "ADDED = True\n",
        "src/deleted.py": "DELETED = True\n",
        "src/new_name.py": "RENAMED = True\n",
        "src/old_name.py": "RENAMED = False\n",
    }
    vcs.files.update(side_files)
    vcs.base_files.update(side_files)
    vcs.repository_paths = tuple(vcs.files)
    diff = PRDiff(
        text="",
        files=(
            ChangedFile(path="src/added.py", status="added"),
            ChangedFile(path="src/deleted.py", status="deleted"),
            ChangedFile(
                path="src/new_name.py",
                old_path="src/old_name.py",
                status="renamed",
            ),
        ),
    )
    context = OperationContext(run_id="side-sources", actor="test", step=2)

    head = collect_source_paths(
        vcs.metadata,
        diff,
        vcs.repository_paths,
        vcs,
        context,
        max_files=3,
        max_dependency_depth=0,
        revision="a" * 40,
        side="head",
    )
    base = collect_source_paths(
        vcs.metadata,
        diff,
        vcs.repository_paths,
        vcs,
        context,
        max_files=3,
        max_dependency_depth=0,
        revision="b" * 40,
        side="base",
    )

    assert list(head) == ["src/added.py", "src/new_name.py"]
    assert list(base) == ["src/deleted.py", "src/old_name.py"]


def test_demo_vcs_reads_distinct_base_and_head_revisions() -> None:
    vcs = DemoVcsProvider()
    context = OperationContext(run_id="demo-revisions", actor="test")
    metadata = vcs.get_pull_request(DEMO_PR_URL, context)

    legacy_diff = vcs.get_diff(metadata, context)
    pinned_diff = vcs.get_diff(
        metadata,
        context,
        base_revision=DEMO_BASE_REVISION,
        head_revision=DEMO_HEAD_REVISION,
    )
    legacy = vcs.get_file(metadata, "src/service.ts", context)
    base = vcs.get_file(
        metadata, "src/service.ts", context, revision=DEMO_BASE_REVISION
    )
    head = vcs.get_file(
        metadata, "src/service.ts", context, revision=DEMO_HEAD_REVISION
    )

    assert legacy_diff == pinned_diff
    assert legacy == head
    assert base.content != head.content
    assert base.revision == DEMO_BASE_REVISION
    assert head.revision == DEMO_HEAD_REVISION
    assert vcs.list_repository_files(
        metadata, context, revision=DEMO_BASE_REVISION
    ) == ("src/helper.js", "src/service.ts")


def test_demo_behavior_analyzer_builds_reviewer_useful_modified_behavior() -> None:
    vcs = DemoVcsProvider()
    context = OperationContext(run_id="demo-behavior", actor="test", step=4)
    metadata = vcs.get_pull_request(DEMO_PR_URL, context)
    base_sources = {
        path: vcs.get_file(metadata, path, context, revision=DEMO_BASE_REVISION).content
        for path in vcs.list_repository_files(
            metadata, context, revision=DEMO_BASE_REVISION
        )
    }
    head_sources = {
        path: vcs.get_file(metadata, path, context, revision=DEMO_HEAD_REVISION).content
        for path in vcs.list_repository_files(
            metadata, context, revision=DEMO_HEAD_REVISION
        )
    }

    comparison = build_behavior_comparison(
        DemoBehaviorAnalyzer(),
        BehaviorAnalysisInput(
            repository=metadata.repository,
            base_sha=DEMO_BASE_REVISION,
            head_sha=DEMO_HEAD_REVISION,
            diff=vcs.get_diff(metadata, context).diff,
            base_sources=base_sources,
            head_sources=head_sources,
        ),
        context,
        max_candidates=8,
    )

    assert comparison.status == "complete"
    assert comparison.summary.modified_behaviors == 1
    behavior = comparison.behaviors[0]
    assert behavior.before is not None and behavior.after is not None
    assert behavior.before.body[0].title == "Return original total"
    assert behavior.after.body[0].title == "Return the value increased by one"
    assert behavior.before.body[0].source_refs[0].revision == DEMO_BASE_REVISION
    assert behavior.after.body[0].source_refs[0].revision == DEMO_HEAD_REVISION
    assert behavior.before.body[0].source_refs[0].start_line == 4
    assert behavior.after.body[0].source_refs[0].start_line == 4


def test_collect_source_paths_transitive_depth_excludes_unrelated() -> None:
    vcs = FixtureVcs()
    context = OperationContext(run_id="sources", actor="test", step=2)
    diff = PRDiff(text="", files=(ChangedFile(path="src/service.py"),))

    changed_only = collect_source_paths(
        vcs.metadata,
        diff,
        vcs.repository_paths,
        vcs,
        context,
        max_files=10,
        max_dependency_depth=0,
    )
    assert list(changed_only) == ["src/service.py"]

    depth_one = collect_source_paths(
        vcs.metadata,
        diff,
        vcs.repository_paths,
        vcs,
        context,
        max_files=10,
        max_dependency_depth=1,
    )
    assert list(depth_one) == ["src/service.py", "src/helper.py"]

    vcs.file_requests.clear()
    depth_two = collect_source_paths(
        vcs.metadata,
        diff,
        vcs.repository_paths,
        vcs,
        context,
        max_files=10,
        max_dependency_depth=2,
    )
    assert list(depth_two) == ["src/service.py", "src/helper.py", "src/deep.py"]
    assert "src/unrelated.py" not in vcs.file_requests


def test_full_pr_review_flow_is_bounded_replayable_and_leak_safe(tmp_path) -> None:
    database = tmp_path / "review.sqlite"
    orchestrator, vcs, llm, knowledge, events, graph_store, artifacts = make_orchestrator(
        database
    )

    result = orchestrator.start(vcs.metadata.url, run_id="full-review")

    assert result.status == "completed"
    assert orchestrator.definition.name == "pr-review-speccircuit-v3"
    assert [step.name for step in orchestrator.definition.steps] == [
        "Collect PR Metadata",
        "Fetch Revision Snapshots",
        "Blast Radius",
        "Behavior comparison",
        "Code review",
        "Verification",
        "Reconciliation",
        "Publication",
        "Complete",
    ]
    recorded = list(events.read("full-review"))
    skipped = [event for event in recorded if str(event.type) == EventType.STEP_SKIPPED]
    # Without a bound verification kernel, step 6 is explicitly skipped, never passed; without
    # a persistent program, reconciliation (7) and publication (8) are explicitly skipped.
    assert [(event.payload["step"], event.payload["reason"]) for event in skipped] == [
        (6, "verification_not_configured"),
        (7, "program_not_configured"),
        (8, "program_not_configured"),
    ]
    assert str(recorded[-1].type) == EventType.RUN_COMPLETED
    assert any(str(event.type) == EventType.REVIEW_RESULT for event in recorded)
    assert any(str(event.type) == EventType.GRAPH_NODE_READ for event in recorded)

    expected_source_paths = {"src/deep.py", "src/helper.py", "src/service.py"}
    assert set(artifacts.load_sources("full-review") or {}) == expected_source_paths
    base_snapshot = artifacts.load_revision_sources("full-review", "base")
    head_snapshot = artifacts.load_revision_sources("full-review", "head")
    assert base_snapshot is not None and head_snapshot is not None
    assert base_snapshot.side == "base"
    assert base_snapshot.revision == vcs.metadata.target_revision
    assert head_snapshot.side == "head"
    assert head_snapshot.revision == vcs.metadata.source_revision
    assert (
        set(base_snapshot.sources) == set(head_snapshot.sources) == expected_source_paths
    )
    assert (
        base_snapshot.sources["src/service.py"]
        != head_snapshot.sources["src/service.py"]
    )
    assert vcs.diff_revisions == [
        (vcs.metadata.target_revision, vcs.metadata.source_revision)
    ]
    assert vcs.list_revisions == [
        vcs.metadata.target_revision,
        vcs.metadata.source_revision,
    ]
    assert set(vcs.file_revisions) == {
        vcs.metadata.target_revision,
        vcs.metadata.source_revision,
    }

    comparison = artifacts.load_behavior_comparison("full-review")
    assert comparison is not None and comparison.status == "complete"
    assert comparison.base_sha == vcs.metadata.target_revision
    assert comparison.head_sha == vcs.metadata.source_revision
    assert comparison.summary.modified_behaviors == 1
    assert len(comparison.behaviors) == 1
    behavior = comparison.behaviors[0]
    assert behavior.diff.status == "modified"
    assert behavior.before is not None and behavior.after is not None
    assert behavior.before.body[0].title == "Return original value"
    assert behavior.after.body[0].title == "Return the calculated value"
    assert "Return original value" in behavior.text_projection.before
    assert "Return the calculated value" in behavior.text_projection.after
    assert behavior.text_projection.changes

    comparison_events = [
        event
        for event in recorded
        if str(event.type) == EventType.BEHAVIOR_COMPARISON_RECORDED
    ]
    assert len(comparison_events) == 1
    assert set(comparison_events[0].payload) == {
        "comparison_id",
        "content_sha",
        "base_sha",
        "head_sha",
        "status",
        "item_count",
        "counts",
        "schema_version",
        "format",
    }
    assert comparison_events[0].payload["item_count"] == 1
    assert comparison_events[0].payload["counts"] == {
        "modified_behaviors": 1,
        "added_behaviors": 0,
        "removed_behaviors": 0,
        "uncertain_behaviors": 0,
    }
    complete_output = next(
        event.payload["output"]
        for event in recorded
        if str(event.type) == EventType.STEP_COMPLETED
        and event.payload.get("step") == 9
    )
    assert complete_output["finding_count"] == 1
    assert complete_output["comparison_status"] == "complete"
    assert complete_output["comparison_item_count"] == 1
    assert (
        complete_output["comparison_summary"]
        == comparison_events[0].payload["counts"]
    )

    graph = graph_store.load_graph("full-review")
    assert graph is not None and graph.nodes and graph.edges
    assert len(knowledge.writes) == 1
    assert knowledge.writes[0][1].step == 5
    assert knowledge.writes[0][1].skill == "correctness"

    assert len(llm.requests) == 2
    assert llm.requests[0].tool_call_budget == 2
    assert llm.requests[0].model == "fixture-model"
    assert "name: correctness" in llm.requests[0].system
    assert llm.contexts[0].step == 5 and llm.contexts[0].skill == "correctness"
    token_events = [event for event in recorded if str(event.type) == EventType.TOKENS_USED]
    assert len(token_events) == 2
    assert sum(event.cost for event in token_events) == pytest.approx(0.05)
    assert len([event for event in recorded if str(event.type) == EventType.TOOL_USE]) == 1

    serialized_events = json.dumps(
        [event.model_dump(mode="json") for event in recorded], sort_keys=True
    )
    for marker in (_CHANGED_MARKER, _NEIGHBOR_MARKER, _DIFF_MARKER):
        assert marker not in serialized_events
    comparison_event_json = json.dumps(comparison_events[0].payload, sort_keys=True)
    for forbidden in ("sourceRefs", "textProjection", "before", "after", "sources"):
        assert forbidden not in comparison_event_json

    projections = ProjectionStore(migrated_url(tmp_path / 'projections.sqlite'))
    assert projections.rebuild(events) == len(recorded)
    assert projections.get_run("full-review")["status"] == "completed"
    assert [step["status"] for step in projections.list_steps("full-review")] == [
        "completed",
        "completed",
        "completed",
        "completed",
        "completed",
        "skipped",  # Verification: no kernel bound in this fixture
        "skipped",  # Reconciliation: no persistent program bound
        "skipped",  # Publication: no persistent program bound
        "completed",
    ]
    # The pipeline UI renders whatever the API reports, so a projected name that
    # disagrees with the flow is exactly what mislabels a step for a reader.
    assert [step["name"] for step in projections.list_steps("full-review")] == [
        step.name for step in orchestrator.definition.steps
    ]
    assert len(projections.list_findings("full-review")) == 1
    assert projections.list_costs("full-review")[0]["cost"] == pytest.approx(0.05)
    assert projections.rebuild(events) == len(recorded)

    projections.close()
    artifacts.close()
    graph_store.close()
    events.close()


def test_flow_uses_provider_effective_base_for_all_snapshots_and_comparison(
    tmp_path,
) -> None:
    effective_base = "c" * 40
    vcs = FixtureVcs(effective_base_revision=effective_base)
    parts = make_orchestrator(tmp_path / "effective-base.sqlite", vcs=vcs)
    orchestrator, _, _, _, events, graph, artifacts = parts

    result = orchestrator.start(vcs.metadata.url, run_id="effective-base")

    assert result.status == "completed"
    assert vcs.diff_revisions == [
        (vcs.metadata.target_revision, vcs.metadata.source_revision)
    ]
    assert vcs.list_revisions == [effective_base, vcs.metadata.source_revision]
    assert set(vcs.file_revisions) == {
        effective_base,
        vcs.metadata.source_revision,
    }
    base_snapshot = artifacts.load_revision_sources("effective-base", "base")
    head_snapshot = artifacts.load_revision_sources("effective-base", "head")
    assert base_snapshot is not None and base_snapshot.revision == effective_base
    assert head_snapshot is not None
    assert head_snapshot.revision == vcs.metadata.source_revision
    comparison = artifacts.load_behavior_comparison("effective-base")
    assert comparison is not None
    assert comparison.base_sha == effective_base
    assert comparison.head_sha == vcs.metadata.source_revision
    metadata = artifacts.load_metadata("effective-base")
    assert metadata is not None
    assert metadata.target_revision == vcs.metadata.target_revision
    snapshot_output = next(
        event.payload["output"]
        for event in events.read("effective-base")
        if str(event.type) == EventType.STEP_COMPLETED
        and event.payload.get("step") == 2
    )
    assert snapshot_output["base_sha"] == effective_base
    assert snapshot_output["target_sha"] == vcs.metadata.target_revision
    assert snapshot_output["head_sha"] == vcs.metadata.source_revision

    artifacts.close()
    graph.close()
    events.close()


def test_failed_behavior_comparison_is_visible_and_code_review_continues(tmp_path) -> None:
    analyzer = FailingFixtureBehaviorAnalyzer()
    parts = make_orchestrator(
        tmp_path / "failed-behavior.sqlite", behavior_analyzer=analyzer
    )
    orchestrator, vcs, llm, _knowledge, events, graph, artifacts = parts

    result = orchestrator.start(vcs.metadata.url, run_id="failed-behavior")

    assert result.status == "completed"
    comparison = artifacts.load_behavior_comparison("failed-behavior")
    assert comparison is not None and comparison.status == "failed"
    assert comparison.behaviors == ()
    comparison_event = next(
        event
        for event in events.read("failed-behavior")
        if str(event.type) == EventType.BEHAVIOR_COMPARISON_RECORDED
    )
    assert comparison_event.payload["status"] == "failed"
    assert comparison_event.payload["item_count"] == 0
    assert len(llm.requests) == 2

    artifacts.close()
    graph.close()
    events.close()


def test_behavior_step_rerun_replaces_a_failed_comparison_and_refreshes_complete(
    tmp_path,
) -> None:
    analyzer = RecoveringFixtureBehaviorAnalyzer()
    parts = make_orchestrator(
        tmp_path / "behavior-rerun.sqlite", behavior_analyzer=analyzer
    )
    orchestrator, vcs, _llm, _knowledge, events, graph, artifacts = parts

    result = orchestrator.start(vcs.metadata.url, run_id="behavior-rerun")
    # The run reads as clean even though the artifact it produced reports a failure —
    # the reason a plain retry cannot reach this step.
    assert result.status == "completed"
    assert artifacts.load_behavior_comparison("behavior-rerun").status == "failed"
    steps = {step.name: step for step in orchestrator.definition.steps}
    assert set(steps) >= {BEHAVIOR_STEP_NAME, COMPLETE_STEP_NAME}
    assert orchestrator.step_number(BEHAVIOR_STEP_NAME) == 4
    assert orchestrator.step_number(COMPLETE_STEP_NAME) == 9
    with pytest.raises(ValueError, match="unknown step: Nonexistent"):
        orchestrator.step_number("Nonexistent")

    analyzer.failing = False
    failed_identify_calls = analyzer.identify_calls
    selected = orchestrator.begin_step_rerun(
        "behavior-rerun",
        steps=(BEHAVIOR_STEP_NAME, COMPLETE_STEP_NAME),
        adjustments={BEHAVIOR_RERUN_KEY: True},
    )
    assert selected == (4, 9)
    rerun = orchestrator.continue_run("behavior-rerun", rerun_steps=selected)

    assert rerun.status == "completed"
    # The stored failure was deleted and genuinely recomputed, not replayed.
    assert analyzer.identify_calls == failed_identify_calls + 1
    replaced = artifacts.load_behavior_comparison("behavior-rerun")
    assert replaced is not None and replaced.status == "complete"
    assert len(replaced.behaviors) == 1

    comparison_events = [
        event
        for event in events.read("behavior-rerun")
        if str(event.type) == EventType.BEHAVIOR_COMPARISON_RECORDED
    ]
    # Both attempts stay in the append-only log; the newest is the replacement.
    assert [event.payload["status"] for event in comparison_events] == [
        "failed",
        "complete",
    ]

    # Step 8 re-ran, so its summary no longer quotes the artifact it replaced.
    complete_events = [
        event
        for event in events.read("behavior-rerun")
        if str(event.type) == EventType.STEP_COMPLETED
        and event.payload.get("step") == 9
    ]
    assert len(complete_events) == 2
    assert "(failed)" in complete_events[0].payload["output"]["summary"]
    latest_summary = complete_events[-1].payload["output"]["summary"]
    assert "1 behavior item (complete)" in latest_summary
    assert "(failed)" not in latest_summary

    artifacts.close()
    graph.close()
    events.close()


def test_behavior_step_rerun_without_the_marker_replays_the_failed_artifact(
    tmp_path,
) -> None:
    """The delete is keyed on the adjustment, so ordinary resumes stay immutable."""

    analyzer = RecoveringFixtureBehaviorAnalyzer()
    parts = make_orchestrator(
        tmp_path / "behavior-rerun-nomarker.sqlite", behavior_analyzer=analyzer
    )
    orchestrator, vcs, _llm, _knowledge, events, graph, artifacts = parts

    orchestrator.start(vcs.metadata.url, run_id="no-marker")
    analyzer.failing = False
    failed_identify_calls = analyzer.identify_calls

    selected = orchestrator.begin_step_rerun("no-marker", steps=(BEHAVIOR_STEP_NAME,))
    orchestrator.continue_run("no-marker", rerun_steps=selected)

    assert analyzer.identify_calls == failed_identify_calls
    assert artifacts.load_behavior_comparison("no-marker").status == "failed"

    artifacts.close()
    graph.close()
    events.close()


def test_oversized_behavior_source_is_visible_failure_and_review_continues(tmp_path) -> None:
    vcs = FixtureVcs()
    padding = "\n# " + ("x" * 500_000)
    vcs.files["src/service.py"] += padding
    vcs.base_files["src/service.py"] += padding
    analyzer = FixtureBehaviorAnalyzer()
    parts = make_orchestrator(
        tmp_path / "oversized-behavior.sqlite",
        vcs=vcs,
        behavior_analyzer=analyzer,
    )
    orchestrator, _vcs, llm, _knowledge, events, graph, artifacts = parts

    result = orchestrator.start(vcs.metadata.url, run_id="oversized-behavior")

    assert result.status == "completed"
    comparison = artifacts.load_behavior_comparison("oversized-behavior")
    assert comparison is not None and comparison.status == "failed"
    assert comparison.coverage_notes == (
        "Behavior analysis input exceeded supported limits.",
    )
    assert analyzer.identify_calls == 0
    assert len(llm.requests) == 2

    artifacts.close()
    graph.close()
    events.close()


def test_retry_reuses_completed_behavior_comparison(tmp_path) -> None:
    analyzer = FixtureBehaviorAnalyzer()
    first_tool_turn = scripted_turns()[0]
    parts = make_orchestrator(
        tmp_path / "behavior-retry.sqlite",
        llm=ScriptedLlm((first_tool_turn,)),
        behavior_analyzer=analyzer,
    )
    orchestrator, vcs, llm, _knowledge, events, graph, artifacts = parts

    failed = orchestrator.start(vcs.metadata.url, run_id="behavior-retry")
    assert failed.status == "failed"
    persisted = artifacts.load_behavior_comparison("behavior-retry")
    assert persisted is not None
    assert analyzer.identify_calls == 1

    llm.turns.extend(scripted_turns())
    completed = orchestrator.retry("behavior-retry")

    assert completed.status == "completed"
    assert artifacts.load_behavior_comparison("behavior-retry") == persisted
    assert analyzer.identify_calls == 1
    assert sum(
        str(event.type) == EventType.BEHAVIOR_COMPARISON_RECORDED
        for event in events.read("behavior-retry")
    ) == 1

    artifacts.close()
    graph.close()
    events.close()


def test_pause_survives_recreated_snapshot_connections_and_resume_or_abort(tmp_path) -> None:
    database = tmp_path / "durable.sqlite"
    first = make_orchestrator(database, threshold=0)
    orchestrator, vcs, llm, knowledge, events, graph_store, artifacts = first

    paused = orchestrator.start(vcs.metadata.url, run_id="paused-review")
    assert paused.status == "paused" and paused.request_id
    assert graph_store.load_graph("paused-review") is not None
    assert artifacts.load_blast_seed_ids("paused-review")
    assert not llm.requests

    graph_store.close()
    artifacts.close()
    resumed_parts = make_orchestrator(
        database,
        vcs=vcs,
        llm=llm,
        knowledge=knowledge,
        event_store=events,
        threshold=0,
    )
    resumed_orchestrator = resumed_parts[0]
    resumed_graph = resumed_parts[5]
    resumed_artifacts = resumed_parts[6]
    completed = resumed_orchestrator.resume(
        "paused-review",
        decision="adjust",
        adjustments={"review_scope": "continue carefully"},
        request_id=paused.request_id,
    )
    assert completed.status == "completed"
    assert "continue carefully" in llm.requests[0].messages[0].content[0].text
    assert resumed_orchestrator.resume("paused-review") == completed
    recorded = list(events.read("paused-review"))
    assert sum(str(event.type) == EventType.ATTENTION_REQUESTED for event in recorded) == 1
    assert sum(str(event.type) == EventType.HUMAN_DECISION for event in recorded) == 1
    assert sum(str(event.type) == EventType.RUN_COMPLETED for event in recorded) == 1

    abort_llm = ScriptedLlm()
    abort_parts = make_orchestrator(
        database,
        vcs=FixtureVcs(),
        llm=abort_llm,
        knowledge=FakeKnowledgeStore(),
        event_store=events,
        threshold=0,
    )
    abort_orchestrator, abort_vcs = abort_parts[:2]
    abort_paused = abort_orchestrator.start(abort_vcs.metadata.url, run_id="abort-review")
    aborted = abort_orchestrator.resume(
        "abort-review", decision="abort", request_id=abort_paused.request_id
    )
    assert aborted.status == "aborted"
    assert abort_orchestrator.resume("abort-review") == aborted
    assert not abort_llm.requests
    abort_events = list(events.read("abort-review"))
    assert sum(str(event.type) == EventType.HUMAN_DECISION for event in abort_events) == 1

    abort_parts[6].close()
    abort_parts[5].close()
    resumed_artifacts.close()
    resumed_graph.close()
    events.close()


class MovingHeadVcs(FixtureVcs):
    """A pull request whose author can push while a review is paused."""

    def __init__(self) -> None:
        super().__init__()
        self.live_head: str | Exception = self.metadata.source_revision or ""

    def push(self, revision: str, marker: str) -> None:
        self.metadata = self.metadata.model_copy(update={"source_revision": revision})
        self.files["src/service.py"] += f"# {marker}\n"
        self.live_head = revision

    def current_head_revision(self, pull_request: PRMetadata, context: OperationContext) -> str:
        if isinstance(self.live_head, Exception):
            raise self.live_head
        return self.live_head


def _payloads(events: SQLiteEventStore, run_id: str, event_type: str) -> list[dict]:
    return [event.payload for event in events.read(run_id) if str(event.type) == event_type]


def _step_starts(events: SQLiteEventStore, run_id: str, name: str) -> int:
    return sum(
        payload.get("name") == name
        for payload in _payloads(events, run_id, EventType.STEP_STARTED)
    )


def test_resume_re_pins_a_paused_review_to_the_head_pushed_during_the_pause(tmp_path) -> None:
    orchestrator, vcs, _llm, _knowledge, events, graph, artifacts = make_orchestrator(
        tmp_path / "moved.sqlite", vcs=MovingHeadVcs(), threshold=0
    )
    assert isinstance(vcs, MovingHeadVcs)
    pinned = vcs.metadata.source_revision
    paused = orchestrator.start(vcs.metadata.url, run_id="moved-head")
    assert paused.status == "paused"
    moved = "c" * 40
    vcs.push(moved, "PUSHED_AFTER_PAUSE")

    completed = orchestrator.resume(
        "moved-head", decision="resume", request_id=paused.request_id
    )

    assert completed.status == "completed"
    assert _payloads(events, "moved-head", "source_revision_check") == [
        {
            "status": "moved",
            "pinned_revision": pinned,
            "observed_revision": moved,
            "rerun_steps": [1, 2],
        }
    ]
    refreshed = _payloads(events, "moved-head", "source_revision_refreshed")
    assert [(item["previous_revision"], item["revision"]) for item in refreshed] == [
        (pinned, moved)
    ]
    assert _step_starts(events, "moved-head", "Collect PR Metadata") == 2
    assert _step_starts(events, "moved-head", "Fetch Revision Snapshots") == 2
    assert vcs.diff_revisions[-1] == (vcs.metadata.target_revision, moved)
    metadata = artifacts.load_metadata("moved-head")
    head = artifacts.load_revision_sources("moved-head", "head")
    assert metadata is not None and metadata.source_revision == moved
    assert head is not None and head.revision == moved
    assert "PUSHED_AFTER_PAUSE" in head.sources["src/service.py"]
    snapshots = [
        payload["output"]
        for payload in _payloads(events, "moved-head", EventType.STEP_COMPLETED)
        if payload["name"] == "Fetch Revision Snapshots"
    ]
    assert snapshots[-1]["head_sha"] == moved
    # The human decision covers the re-pinned blast radius too; the run does not pause again.
    assert len(_payloads(events, "moved-head", EventType.ATTENTION_REQUESTED)) == 1

    artifacts.close()
    graph.close()
    events.close()


def test_resume_keeps_the_pinned_head_when_unchanged_or_unreadable(tmp_path) -> None:
    orchestrator, vcs, llm, _knowledge, events, graph, artifacts = make_orchestrator(
        tmp_path / "pinned.sqlite", vcs=MovingHeadVcs(), threshold=0
    )
    assert isinstance(vcs, MovingHeadVcs)
    pinned = vcs.metadata.source_revision

    unchanged = orchestrator.start(vcs.metadata.url, run_id="unchanged")
    assert unchanged.status == "paused"
    assert orchestrator.resume("unchanged", decision="resume").status == "completed"
    assert [p["status"] for p in _payloads(events, "unchanged", "source_revision_check")] == [
        "unchanged"
    ]
    assert _step_starts(events, "unchanged", "Collect PR Metadata") == 1

    vcs.live_head = TransientProviderError("connection reset")
    llm.turns.extend(scripted_turns())
    orchestrator.start(vcs.metadata.url, run_id="unreadable")
    assert orchestrator.resume("unreadable", decision="adjust").status == "completed"
    assert _payloads(events, "unreadable", "source_revision_check") == [
        {
            "status": "unavailable",
            "error_type": "TransientProviderError",
            "pinned_revision": pinned,
        }
    ]
    assert _step_starts(events, "unreadable", "Collect PR Metadata") == 1

    # An abort never reads the provider: the run ends on the snapshot it has.
    vcs.live_head = "d" * 40
    aborted = orchestrator.start(vcs.metadata.url, run_id="aborted")
    assert aborted.status == "paused"
    assert orchestrator.resume("aborted", decision="abort").status == "aborted"
    assert _payloads(events, "aborted", "source_revision_check") == []

    artifacts.close()
    graph.close()
    events.close()


def test_config_and_artifacts_validate_inputs() -> None:
    with pytest.raises(ValueError):
        PrReviewConfig(max_turns=0)
    with pytest.raises(ValueError):
        PrReviewConfig(tool_call_budget=-1)
    with pytest.raises(ValueError):
        PrReviewConfig(max_dependency_depth=6)
    with PrReviewArtifactStore(scratch_database()) as artifacts:
        with pytest.raises(ValueError):
            artifacts.save_sources("unsafe", {"../secret.py": "do not persist"})
        artifacts.save_sources("safe", {"./src//ok.py": "pass\n"})
        assert artifacts.load_sources("safe") == {"src/ok.py": "pass\n"}


def test_explicit_policy_overrides_config_threshold(tmp_path) -> None:
    database = tmp_path / "policy.sqlite"
    events = SQLiteEventStore(migrated_url(database))
    graph = GraphStore(migrated_path(database))
    artifacts = PrReviewArtifactStore(migrated_path(database))
    vcs = FixtureVcs()
    orchestrator = PrReviewOrchestrator(
        PrReviewDependencies(
            vcs=vcs,
            llm=ScriptedLlm(),
            knowledge=FakeKnowledgeStore(),
            event_store=events,
            graph_store=graph,
            artifacts=artifacts,
            behavior_analyzer=FixtureBehaviorAnalyzer(),
        ),
        PrReviewConfig(max_blast_radius=0),
        policy=AttentionPolicy(max_blast_radius=100),
    )
    assert orchestrator.start(vcs.metadata.url, run_id="policy").status == "completed"
    artifacts.close()
    graph.close()
    events.close()


_ASSET_DIFF = (
    "diff --git a/components/Icon/icons/new-a.svg b/components/Icon/icons/new-a.svg\n"
    "new file mode 100644\n"
    "index 0000000..1111111\n"
    "--- /dev/null\n"
    "+++ b/components/Icon/icons/new-a.svg\n"
    "@@ -0,0 +1 @@\n"
    "+<svg><path d=\"M0 0\"/></svg>\n"
    "diff --git a/src/service.py b/src/service.py\n"
    "--- a/src/service.py\n"
    "+++ b/src/service.py\n"
    "@@ -1,2 +1,2 @@\n"
    "-old\n"
    "+new\n"
    "diff --git a/components/Icon/icons/edited.svg b/components/Icon/icons/edited.svg\n"
    "--- a/components/Icon/icons/edited.svg\n"
    "+++ b/components/Icon/icons/edited.svg\n"
    "@@ -1 +1 @@\n"
    "-<svg>old</svg>\n"
    "+<svg>new</svg>\n"
)


def _asset_diff() -> PRDiff:
    return PRDiff(
        text=_ASSET_DIFF,
        files=(
            ChangedFile(path="components/Icon/icons/new-a.svg", status="added"),
            ChangedFile(path="src/service.py", status="modified"),
            ChangedFile(path="components/Icon/icons/edited.svg", status="modified"),
            ChangedFile(path="assets/logo.png", status="added"),
        ),
    )


def test_filter_drops_added_assets_from_files_and_text() -> None:
    result = filter_added_assets(_asset_diff())

    kept_paths = [file.path for file in result.diff.files]
    assert kept_paths == [
        "src/service.py",
        "components/Icon/icons/edited.svg",
    ]
    assert result.excluded_count == 2
    assert result.excluded_by_suffix == {".png": 1, ".svg": 1}

    # Added-svg hunk is gone from the text; the code hunk and the *modified* svg stay.
    assert "new-a.svg" not in result.diff.text
    assert "src/service.py" in result.diff.text
    assert "edited.svg" in result.diff.text
    assert "+new\n" in result.diff.text


def test_filter_keeps_modified_assets() -> None:
    diff = PRDiff(
        text=(
            "diff --git a/icon.svg b/icon.svg\n"
            "--- a/icon.svg\n+++ b/icon.svg\n@@ -1 +1 @@\n-a\n+b\n"
        ),
        files=(ChangedFile(path="icon.svg", status="modified"),),
    )
    result = filter_added_assets(diff)
    assert result.excluded_count == 0
    assert [file.path for file in result.diff.files] == ["icon.svg"]
    assert result.diff.text == diff.text
    assert result.diff is diff


def test_filter_noop_when_no_assets() -> None:
    diff = PRDiff(
        text="diff --git a/a.py b/a.py\n",
        files=(ChangedFile(path="a.py", status="added"),),
    )
    result = filter_added_assets(diff)
    assert result.excluded_count == 0
    assert result.diff is diff


_JSON_DIFF = (
    "diff --git a/docs/examples/generated.json b/docs/examples/generated.json\n"
    "--- /dev/null\n+++ b/docs/examples/generated.json\n@@ -0,0 +1 @@\n"
    '+{"objects": [1, 2, 3]}\n'
    "diff --git a/fixtures/updated.json b/fixtures/updated.json\n"
    "--- a/fixtures/updated.json\n+++ b/fixtures/updated.json\n@@ -1 +1 @@\n"
    '-{"a": 1}\n+{"a": 2}\n'
    "diff --git a/package-lock.json b/package-lock.json\n"
    "--- a/package-lock.json\n+++ b/package-lock.json\n@@ -1 +1 @@\n-x\n+y\n"
    "diff --git a/package.json b/package.json\n"
    "--- a/package.json\n+++ b/package.json\n@@ -1 +1 @@\n"
    '-"start": "old"\n+"start": "new"\n'
    "diff --git a/docs/schema/document.schema.json b/docs/schema/document.schema.json\n"
    "--- a/docs/schema/document.schema.json\n+++ b/docs/schema/document.schema.json\n"
    '@@ -1 +1 @@\n-"required": []\n+"required": ["id"]\n'
    "diff --git a/src/service.py b/src/service.py\n"
    "--- a/src/service.py\n+++ b/src/service.py\n@@ -1,2 +1,2 @@\n-old\n+new\n"
)


def _json_diff() -> PRDiff:
    return PRDiff(
        text=_JSON_DIFF,
        files=(
            ChangedFile(path="docs/examples/generated.json", status="added"),
            ChangedFile(path="fixtures/updated.json", status="modified"),
            ChangedFile(path="package-lock.json", status="modified"),
            ChangedFile(path="package.json", status="modified"),
            ChangedFile(path="docs/schema/document.schema.json", status="modified"),
            ChangedFile(path="src/service.py", status="modified"),
            ChangedFile(path="telemetry/events.ndjson", status="added"),
        ),
    )


def test_filter_drops_data_json_at_any_status_but_keeps_configuration() -> None:
    result = filter_non_reviewable_files(_json_diff())

    kept_paths = [file.path for file in result.diff.files]
    assert kept_paths == [
        "package.json",
        "docs/schema/document.schema.json",
        "src/service.py",
    ]
    # Generated data goes whether it was added or edited; a lockfile is data too.
    assert result.excluded_count == 4
    assert result.excluded_by_reason == {"data_document": 4}

    assert "docs/examples/generated.json" not in result.diff.text
    assert "fixtures/updated.json" not in result.diff.text
    assert "package-lock.json" not in result.diff.text
    # Configuration and contract JSON survive, as does the code.
    assert '+"start": "new"' in result.diff.text
    assert '+"required": ["id"]' in result.diff.text
    assert "+new\n" in result.diff.text


def test_filter_keeps_split_tsconfig_variants() -> None:
    diff = PRDiff(
        text="diff --git a/tsconfig.build.json b/tsconfig.build.json\n",
        files=(ChangedFile(path="tsconfig.build.json", status="modified"),),
    )
    result = filter_non_reviewable_files(diff)
    assert result.excluded_count == 0
    assert result.diff is diff


def test_filter_reports_both_exclusion_reasons_together() -> None:
    diff = PRDiff(
        text=(
            "diff --git a/icons/new.svg b/icons/new.svg\n"
            "diff --git a/data/rows.jsonl b/data/rows.jsonl\n"
        ),
        files=(
            ChangedFile(path="icons/new.svg", status="added"),
            ChangedFile(path="data/rows.jsonl", status="added"),
        ),
    )
    result = filter_non_reviewable_files(diff)

    assert result.excluded_count == 2
    assert result.excluded_by_reason == {"added_asset": 1, "data_document": 1}
    assert result.excluded_by_suffix == {".jsonl": 1, ".svg": 1}
    assert result.diff.files == ()


def test_fetch_diff_step_records_excluded_added_assets(tmp_path) -> None:
    database = tmp_path / "review.sqlite"
    orchestrator, vcs, llm, knowledge, events, graph_store, artifacts = make_orchestrator(
        database
    )
    vcs.diff = _asset_diff()
    vcs.repository_paths = ("src/service.py",)

    orchestrator.start(vcs.metadata.url, run_id="asset-run")

    fetch_completed = [
        event
        for event in events.read("asset-run")
        if str(event.type) == EventType.STEP_COMPLETED and event.payload.get("step") == 2
    ]
    assert fetch_completed, "fetch-diff step did not complete"
    output = fetch_completed[0].payload["output"]
    assert output["excluded_file_count"] == 2
    assert output["excluded_by_suffix"] == {".png": 1, ".svg": 1}
    assert output["changed_file_count"] == 2

    saved = artifacts.load_diff("asset-run")
    assert saved is not None
    assert "new-a.svg" not in saved.text


def test_correctness_skill_is_valid_yaml() -> None:
    # The runtime injects this file into the system prompt as raw text, so a
    # syntax error would otherwise ship silently instead of failing a parse.
    yaml = pytest.importorskip("yaml")
    from importlib.resources import files

    skill = yaml.safe_load(
        files("speccircuit_pr_review").joinpath("skills", "correctness.yaml").read_text(
            encoding="utf-8"
        )
    )

    assert set(skill) >= {"method", "rubric", "calibration"}
    assert all(isinstance(entry, str) and entry.strip() for entry in skill["rubric"])


_GITHUB_HEAD_SHA = "a" * 40
_GITHUB_BASE_SHA = "c" * 40
_GITHUB_PR_URL = "https://github.com/acme/widget/pull/7"


def _github_transport(fixture: FixtureVcs) -> httpx.MockTransport:
    """Serve the fixture repository in GitHub's REST shapes."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/acme/widget/pulls/7":
            return httpx.Response(
                200,
                json={
                    "number": 7,
                    "title": fixture.metadata.title,
                    "body": fixture.metadata.description,
                    "user": {"login": fixture.metadata.author},
                    "head": {"ref": "fix-calculation", "sha": _GITHUB_HEAD_SHA},
                    "base": {"ref": "main", "sha": _GITHUB_BASE_SHA},
                },
            )
        if path == (
            f"/repos/acme/widget/compare/{_GITHUB_BASE_SHA}...{_GITHUB_HEAD_SHA}"
        ):
            if "diff" in request.headers.get("Accept", ""):
                return httpx.Response(
                    200, text=fixture.diff.text, headers={"content-type": "text/plain"}
                )
            files = [
                {"filename": changed.path, "status": "modified"}
                for changed in fixture.diff.files
            ]
            return httpx.Response(
                200,
                json={
                    "base_commit": {"sha": _GITHUB_BASE_SHA},
                    "merge_base_commit": {"sha": _GITHUB_BASE_SHA},
                    "status": "ahead",
                    "commits": [{"sha": _GITHUB_HEAD_SHA}],
                    "total_files": len(files),
                    "files": files,
                },
            )
        if path in {
            f"/repos/acme/widget/git/trees/{_GITHUB_HEAD_SHA}",
            f"/repos/acme/widget/git/trees/{_GITHUB_BASE_SHA}",
        }:
            revision = path.rsplit("/", 1)[1]
            source_files = (
                fixture.base_files if revision == _GITHUB_BASE_SHA else fixture.files
            )
            return httpx.Response(
                200,
                json={
                    "truncated": False,
                    "tree": [{"path": name, "type": "blob"} for name in source_files],
                },
            )
        if path.startswith("/repos/acme/widget/contents/"):
            relative = unquote(path.split("/contents/", 1)[1])
            revision = request.url.params.get("ref")
            source_files = (
                fixture.base_files if revision == _GITHUB_BASE_SHA else fixture.files
            )
            body = source_files[relative].encode()
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "encoding": "base64",
                    "sha": "b" * 40,
                    "content": base64.b64encode(body).decode(),
                },
            )
        if path == "/repos/acme/widget/issues/7/comments":
            return httpx.Response(
                200, json=[{"id": 1, "user": {"login": "reviewer"}, "body": "Why the helper?"}]
            )
        if path == "/repos/acme/widget/pulls/7/comments":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 2,
                        "user": {"login": "reviewer"},
                        "body": "Off by one?",
                        "path": "src/service.py",
                        "line": 4,
                    }
                ],
            )
        if path == "/repos/acme/widget/pulls/7/commits":
            return httpx.Response(
                200,
                json=[
                    {
                        "sha": _GITHUB_HEAD_SHA,
                        "commit": {"message": "Use the helper", "author": {"name": "Dev"}},
                    }
                ],
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def test_review_flow_runs_end_to_end_through_the_github_adapter(tmp_path) -> None:
    """The vertical is provider-neutral: the same flow completes over real GitHub shapes."""

    database = tmp_path / "github-review.sqlite"
    fixture = FixtureVcs()
    events = SQLiteEventStore(migrated_url(database))
    client = httpx.Client(
        transport=_github_transport(fixture),
        headers={"Authorization": "Bearer gh-token-do-not-event"},
    )
    provider = GitHubProvider(
        recorder=Recorder(events, "github-review", "github"), client=client
    )
    orchestrator, _, _, knowledge, _, graph_store, artifacts = make_orchestrator(
        database, vcs=provider, event_store=events
    )

    result = orchestrator.start(_GITHUB_PR_URL, run_id="github-review")

    assert result.status == "completed"
    recorded = list(events.read("github-review"))
    assert str(recorded[-1].type) == EventType.RUN_COMPLETED

    started = next(event for event in recorded if str(event.type) == EventType.RUN_STARTED)
    assert started.payload["inputs"]["pr_url"] == _GITHUB_PR_URL

    # The GitHub payloads resolve to the pull request the fixture describes.
    stored = artifacts.load_metadata("github-review")
    assert stored is not None
    assert stored.repository == "acme/widget"
    assert stored.pull_request_id == "7"
    assert stored.source_branch == "fix-calculation"
    assert stored.target_branch == "main"
    assert stored.source_revision == _GITHUB_HEAD_SHA
    assert stored.target_revision == _GITHUB_BASE_SHA

    base_snapshot = artifacts.load_revision_sources("github-review", "base")
    head_snapshot = artifacts.load_revision_sources("github-review", "head")
    assert base_snapshot is not None and head_snapshot is not None
    assert base_snapshot.revision == _GITHUB_BASE_SHA
    assert head_snapshot.revision == _GITHUB_HEAD_SHA
    assert (
        base_snapshot.sources["src/service.py"]
        != head_snapshot.sources["src/service.py"]
    )

    # The review reached the same source snapshot and finding as the fixture provider.
    assert set(artifacts.load_sources("github-review") or {}) == {
        "src/deep.py",
        "src/helper.py",
        "src/service.py",
    }
    assert knowledge.writes

    completed = {
        str(event.payload.get("operation"))
        for event in recorded
        if str(event.type) == EventType.ADAPTER_CALL_COMPLETED
        and event.payload.get("adapter") == "github"
    }
    assert completed == {
        "get_pull_request",
        "get_diff",
        "list_repository_files",
        "get_file",
        "get_discussion",
    }
    assert not [
        event for event in recorded if str(event.type) == EventType.ADAPTER_CALL_FAILED
    ]
    projections = ProjectionStore(migrated_url(tmp_path / 'github-projections.sqlite'))
    projections.rebuild(events)
    assert projections.get_run("github-review")["status"] == "completed"
    findings = projections.list_findings("github-review")
    assert [finding["file"] for finding in findings] == ["src/service.py"]
    projections.close()

    serialized = json.dumps([event.model_dump(mode="json") for event in recorded])
    assert "gh-token-do-not-event" not in serialized
    for marker in (_CHANGED_MARKER, _NEIGHBOR_MARKER, _DIFF_MARKER):
        assert marker not in serialized

    artifacts.close()
    graph_store.close()
    events.close()
    client.close()


def test_review_config_token_ceiling_and_thinking_mode_reach_the_provider(tmp_path) -> None:
    """The regression guard: a thinking model needs room for reasoning AND the verdict.

    Reasoning tokens are drawn from max_tokens. When these two are not carried
    through together, a model that thinks by default silently truncates its own
    JSON verdict and the review step fails with an unparseable result.
    """

    database = tmp_path / "budget.sqlite"
    orchestrator, vcs, llm, _knowledge, events, graph, artifacts = make_orchestrator(
        database, max_tokens=16_000, thinking="adaptive"
    )

    assert orchestrator.start(vcs.metadata.url, run_id="budget").status == "completed"

    assert llm.requests
    for request in llm.requests:
        assert request.max_tokens == 16_000
        assert request.thinking == "adaptive"

    artifacts.close()
    graph.close()
    events.close()
