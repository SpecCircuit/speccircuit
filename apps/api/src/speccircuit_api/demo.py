"""Deterministic, no-network providers for demo mode."""

from __future__ import annotations

import json
import re
from contextlib import AbstractContextManager, nullcontext
from typing import Literal

from speccircuit_adapters.observability import AdapterObserver
from speccircuit_adapters.vcs import (
    ARCHIVE_MEDIA_TYPE,
    ArchiveBounds,
    ArchiveEntry,
    build_deterministic_tar,
)
from speccircuit_core.behavior import (
    ActionDraftStep,
    ActionStepPatch,
    BehaviorDraft,
    BehaviorModel,
    BehaviorStep,
    CallStepPatch,
    DecisionStep,
    DecisionStepPatch,
    LoopStep,
    LoopStepPatch,
    OutcomeStepPatch,
    SourceRef,
    UpdateStepCommand,
)
from speccircuit_core.events import Recorder
from speccircuit_core.execution import RevisionUnsupportedError, SourceRevision
from speccircuit_core.models import (
    ChangedFile,
    LLMContent,
    LLMRequest,
    LLMTurn,
    LLMUsage,
    OperationContext,
    PRDiff,
    PRMetadata,
    PullRequestComment,
    PullRequestCommit,
    PullRequestDiscussion,
    RevisionDiff,
    SourceFile,
    ToolUse,
)
from speccircuit_pr_review import (
    BehaviorAnalysisInput,
    BehaviorImpactAnalysis,
    BehaviorImpactCandidate,
    HeadMutationProposal,
)

DEMO_PR_URL = "https://demo.local/projects/DEMO/repos/sample/pull-requests/1"
DEMO_HEAD_REVISION = "a" * 40
DEMO_BASE_REVISION = "b" * 40
_IMMUTABLE_REVISION = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")

_BASE_SOURCE_FILES = {
    "src/service.ts": (
        "import { calculate } from './helper.js';\n\n"
        "export function total(value: number): number {\n"
        "  return value;\n"
        "}\n"
    ),
    "src/helper.js": "export const calculate = (value) => value + 1;\n",
}
_HEAD_SOURCE_FILES = {
    "src/service.ts": (
        "import { calculate } from './helper.js';\n\n"
        "export function total(value: number): number {\n"
        "  return calculate(value);\n"
        "}\n"
    ),
    "src/helper.js": "export const calculate = (value) => value + 1;\n",
}
_SOURCE_FILES_BY_REVISION = {
    DEMO_BASE_REVISION: _BASE_SOURCE_FILES,
    DEMO_HEAD_REVISION: _HEAD_SOURCE_FILES,
}
_DIFF = (
    "diff --git a/src/service.ts b/src/service.ts\n"
    "--- a/src/service.ts\n"
    "+++ b/src/service.ts\n"
    "@@ -1,5 +1,5 @@\n"
    " import { calculate } from './helper.js';\n"
    " \n"
    " export function total(value: number): number {\n"
    "-  return value;\n"
    "+  return calculate(value);\n"
    " }\n"
)


class DemoVcsProvider:
    """Serve one immutable PR fixture through the synchronous VCS port."""

    def __init__(self, recorder: Recorder | None = None) -> None:
        self._observer = AdapterObserver(recorder, "demo_vcs") if recorder else None

    def _action(self, operation: str) -> AbstractContextManager[None]:
        return self._observer.action(operation) if self._observer else nullcontext()

    def get_discussion(
        self,
        pull_request: PRMetadata,
        context: OperationContext,
        *,
        max_comments: int,
        max_commits: int,
    ) -> PullRequestDiscussion:
        del context
        with self._action("get_discussion"):
            if pull_request.url != DEMO_PR_URL:
                raise ValueError("unknown demo pull request URL")
            commits = (
                PullRequestCommit(
                    revision=DEMO_HEAD_REVISION,
                    message="Route the total through the shared helper",
                    author="demo-developer",
                ),
            )
            comments = (
                PullRequestComment(
                    author="demo-reviewer",
                    body="Does the helper keep the old total for existing callers?",
                    path="src/service.ts",
                    line=4,
                ),
            )
            return PullRequestDiscussion(
                commits=commits[:max_commits], comments=comments[:max_comments]
            )

    def get_pull_request(self, url: str, context: OperationContext) -> PRMetadata:
        del context
        with self._action("get_pull_request"):
            if url != DEMO_PR_URL:
                raise ValueError("unknown demo pull request URL")
            return PRMetadata(
                url=DEMO_PR_URL,
                repository="DEMO/sample",
                pull_request_id="1",
                title="Use the shared calculation helper",
                author="demo-developer",
                source_branch="feature/shared-helper",
                target_branch="main",
                description="Route totals through the shared helper.",
                source_revision=DEMO_HEAD_REVISION,
                target_revision=DEMO_BASE_REVISION,
            )

    def get_diff(
        self,
        pull_request: PRMetadata,
        context: OperationContext,
        *,
        base_revision: str | None = None,
        head_revision: str | None = None,
    ) -> RevisionDiff:
        del context
        with self._action("get_diff"):
            self._check_pull_request(pull_request)
            base, head = self._diff_revisions(
                pull_request, base_revision, head_revision
            )
            if (base, head) != (DEMO_BASE_REVISION, DEMO_HEAD_REVISION):
                raise ValueError("unknown demo diff revisions")
            return RevisionDiff(
                base_revision=base,
                head_revision=head,
                diff=PRDiff(
                    text=_DIFF,
                    files=(ChangedFile(path="src/service.ts", status="modified"),),
                ),
            )

    def list_repository_files(
        self,
        pull_request: PRMetadata,
        context: OperationContext,
        *,
        revision: str | None = None,
    ) -> tuple[str, ...]:
        del context
        with self._action("list_repository_files"):
            self._check_pull_request(pull_request)
            source_files, _ = self._sources(pull_request, revision)
            return tuple(sorted(source_files))

    def get_file(
        self,
        pull_request: PRMetadata,
        path: str,
        context: OperationContext,
        *,
        revision: str | None = None,
    ) -> SourceFile:
        del context
        with self._action("get_file"):
            self._check_pull_request(pull_request)
            source_files, requested_revision = self._sources(pull_request, revision)
            try:
                content = source_files[path]
            except KeyError:
                raise ValueError("unknown demo source path") from None
            return SourceFile(
                path=path,
                content=content,
                revision=requested_revision,
                language="typescript" if path.endswith(".ts") else "javascript",
            )

    @staticmethod
    def _diff_revisions(
        pull_request: PRMetadata,
        base_revision: str | None,
        head_revision: str | None,
    ) -> tuple[str, str]:
        if base_revision is None and head_revision is None:
            base_revision = pull_request.target_revision
            head_revision = pull_request.source_revision
        elif base_revision is None or head_revision is None:
            raise ValueError("base and head revisions are required together")
        if not base_revision or not head_revision:
            raise ValueError("base and head revisions are required")
        if not _IMMUTABLE_REVISION.fullmatch(base_revision):
            raise ValueError("base revision must be a lowercase full SHA")
        if not _IMMUTABLE_REVISION.fullmatch(head_revision):
            raise ValueError("head revision must be a lowercase full SHA")
        return base_revision, head_revision

    @staticmethod
    def _sources(
        pull_request: PRMetadata, explicit_revision: str | None
    ) -> tuple[dict[str, str], str]:
        revision = (
            explicit_revision
            if explicit_revision is not None
            else pull_request.source_revision
        )
        if not revision or not _IMMUTABLE_REVISION.fullmatch(revision):
            raise ValueError("revision must be a lowercase full 40 or 64 character SHA")
        try:
            return _SOURCE_FILES_BY_REVISION[revision], revision
        except KeyError:
            raise ValueError("unknown demo revision") from None

    @staticmethod
    def _check_pull_request(pull_request: PRMetadata) -> None:
        if pull_request.url != DEMO_PR_URL:
            raise ValueError("unknown demo pull request")


_DEMO_PATCH_TYPES = {
    "action": ActionStepPatch,
    "decision": DecisionStepPatch,
    "loop": LoopStepPatch,
    "call": CallStepPatch,
    "outcome": OutcomeStepPatch,
}


def _demo_steps(steps: tuple[BehaviorStep, ...]) -> list[BehaviorStep]:
    result: list[BehaviorStep] = []
    for step in steps:
        result.append(step)
        if isinstance(step, DecisionStep):
            result.extend(_demo_steps(step.yes))
            result.extend(_demo_steps(step.no))
        elif isinstance(step, LoopStep):
            result.extend(_demo_steps(step.body))
    return result


class DemoBehaviorAnalyzer:
    """Build one deterministic behavior comparison without an LLM call."""

    def identify_candidates(
        self, input: BehaviorAnalysisInput, context: OperationContext
    ) -> BehaviorImpactAnalysis:
        del context
        return BehaviorImpactAnalysis(
            candidates=(
                BehaviorImpactCandidate(
                    key="total-return-value",
                    title="Calculate total",
                    classification="behavior_modified",
                    rationale="The total function now returns the helper result.",
                    confidence="high",
                    evidence=(
                        SourceRef(
                            repo_relative_path="src/service.ts",
                            revision=input.base_sha,
                            start_line=4,
                            end_line=4,
                            role="implementation",
                        ),
                        SourceRef(
                            repo_relative_path="src/service.ts",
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
            raise ValueError("demo modified behavior is reconstructed from the base")
        return BehaviorDraft(
            title="Calculate total",
            description="Return the total exposed by the service.",
            body=(
                ActionDraftStep(
                    key="return-total",
                    title="Return original total",
                    source_refs=(
                        SourceRef(
                            repo_relative_path="src/service.ts",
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
        head_evidence = SourceRef(
            repo_relative_path="src/service.ts",
            revision=input.head_sha,
            start_line=4,
            end_line=4,
            role="implementation",
        )
        return HeadMutationProposal(
            base_behavior_revision=base_model.revision,
            commands=(
                UpdateStepCommand(
                    command_id="update-total-return-value",
                    step_id=base_model.body[0].id,
                    patch=ActionStepPatch(
                        title="Return the value increased by one",
                        source_refs=(head_evidence,),
                    ),
                    evidence=(head_evidence,),
                    confidence="high",
                ),
            ),
            summary="The total now returns the input value increased by one.",
            confidence="high",
        )

    def propose_seeded_base(
        self,
        candidate: BehaviorImpactCandidate,
        seed: BehaviorModel,
        input: BehaviorAnalysisInput,
        context: OperationContext,
    ) -> HeadMutationProposal:
        """Re-anchor every seeded step to the base revision without changing meaning."""

        del candidate, context
        base_evidence = SourceRef(
            repo_relative_path="src/service.ts",
            revision=input.base_sha,
            start_line=4,
            end_line=4,
            role="implementation",
        )
        commands = []
        for index, step in enumerate(_demo_steps(seed.body)):
            patch_type = _DEMO_PATCH_TYPES[step.type]
            commands.append(
                UpdateStepCommand(
                    command_id=f"seed-refresh-{index}",
                    step_id=step.id,
                    patch=patch_type(source_refs=(base_evidence,)),
                )
            )
        return HeadMutationProposal(
            base_behavior_revision=seed.revision,
            commands=tuple(commands),
            summary="The base implementation still matches the promoted behavior.",
            confidence="high",
        )


class DemoLlmProvider:
    """Return one tool call, then the same valid structured review on every later turn.

    Repeating the verdict answers a refutation challenge the way a reviewer who stands
    by the draft would, so the demo works with or without challenge rounds.
    """

    def __init__(self, recorder: Recorder | None = None) -> None:
        self._turn = 0
        self._observer = AdapterObserver(recorder, "demo_llm") if recorder else None

    def complete(self, request: LLMRequest, context: OperationContext) -> LLMTurn:
        del request, context
        action = self._observer.action("complete") if self._observer else nullcontext()
        with action:
            self._turn += 1
            if self._turn == 1:
                return LLMTurn(
                    content=(
                        LLMContent(
                            type="tool_use",
                            tool_use=ToolUse(
                                id="demo-read-source",
                                name="get_file",
                                input={
                                    "path": "src/service.ts",
                                    "start_line": 3,
                                    "end_line": 4,
                                },
                            ),
                        ),
                    ),
                    stop_reason="tool_use",
                    usage=LLMUsage(tokens_in=40, tokens_out=8, cost=0.0048),
                )
            result = {
                "findings": [
                    {
                        "category": "correctness",
                        "severity": "high",
                        "file": "src/service.ts",
                        "lines": [4, 4],
                        "explanation": (
                            "The shared helper increments the value, changing the prior total."
                        ),
                        "confidence": 0.94,
                    }
                ],
                "summary": "One deterministic correctness finding.",
                "confidence": 0.91,
                "file_verdicts": [
                    {
                        "path": "src/service.ts",
                        "verdict": "findings",
                        "note": "Read the changed return and the helper it now calls.",
                    }
                ],
            }
            return LLMTurn(
                content=(LLMContent(type="text", text=json.dumps(result)),),
                stop_reason="end_turn",
                usage=LLMUsage(tokens_in=55, tokens_out=24, cost=0.0079),
            )


class DemoRevisionArtifactProvider:
    """Materialize the demo head fixture as a deterministic in-memory archive.

    The demo never executes anything: the archive only lets the verification stage build
    an immutable request whose checks are then explicitly policy-denied (the demo
    repository is not on any approved profile) or infrastructure-error (no sandbox).
    """

    def __init__(self, recorder: Recorder | None = None) -> None:
        self._observer = AdapterObserver(recorder, "demo_vcs") if recorder else None

    def materialize_revision(self, source: SourceRevision, artifacts) -> SourceRevision:
        action = self._observer.action("materialize_revision") if self._observer else nullcontext()
        with action:
            files = _SOURCE_FILES_BY_REVISION.get(source.head_sha)
            if files is None:
                raise RevisionUnsupportedError("demo_revision_unknown")
            members = [
                (
                    ArchiveEntry(path=path, kind="file", mode=0o644, size=len(content)),
                    content.encode("utf-8"),
                )
                for path, content in sorted(files.items())
                for content in (content,)
            ]
            archive = build_deterministic_tar(members, ArchiveBounds())
            ref = artifacts.store(
                archive, media_type=ARCHIVE_MEDIA_TYPE, classification="revision_archive"
            )
            return SourceRevision(**{**source.model_dump(), "revision_artifact": ref})
