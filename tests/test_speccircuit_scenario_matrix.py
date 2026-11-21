from __future__ import annotations

import json
from typing import Literal

import pytest

from speccircuit_core.behavior import (
    ActionDraftStep,
    ActionStepPatch,
    BehaviorBodyRef,
    BehaviorDraft,
    BehaviorModel,
    DecisionDraftStep,
    DecisionStepPatch,
    InsertStepCommand,
    LoopDraftStep,
    OutcomeDraftStep,
    OutcomeStepPatch,
    RemoveStepCommand,
    SourceRef,
    UpdateStepCommand,
)
from speccircuit_core.events import EventType, SQLiteEventStore
from speccircuit_core.graph import GraphIndexer, GraphStore
from speccircuit_core.models import (
    ChangedFile,
    KnowledgeNote,
    KnowledgeRef,
    LLMContent,
    LLMRequest,
    LLMTurn,
    OperationContext,
    PRDiff,
    PRMetadata,
    RevisionDiff,
    SourceFile,
)
from speccircuit_pr_review import (
    BehaviorAnalysisInput,
    BehaviorImpactAnalysis,
    BehaviorImpactCandidate,
    HeadMutationProposal,
    PrReviewArtifactStore,
    PrReviewConfig,
    PrReviewDependencies,
    PrReviewOrchestrator,
    build_behavior_comparison,
)
from support.db import migrated_path, migrated_url

BASE_SHA = "1" * 40
HEAD_SHA = "2" * 40
_SOURCE_PATH = "src/payment.ts"


def fixture_input(name: str) -> BehaviorAnalysisInput:
    base = "export function run(value: number) { return value; }\n"
    head = "export function run(value: number) { return value + 1; }\n"
    if name == "payment-retry":
        base = (
            "export function chargePayment(order: Order) {\n"
            "  return gateway.charge(order);\n"
            "}\n"
        )
        head = (
            "function retryPayment(order: Order) { return gateway.charge(order); }\n"
            "export function chargePayment(order: Order) {\n"
            "  return retryPayment(order);\n"
            "}\n"
        )
    return BehaviorAnalysisInput(
        repository=f"fixture/{name}",
        base_sha=BASE_SHA,
        head_sha=HEAD_SHA,
        diff=PRDiff(
            text=f"diff --git a/{_SOURCE_PATH} b/{_SOURCE_PATH}\n-{base}+{head}",
            files=(ChangedFile(path=_SOURCE_PATH, status="modified"),),
        ),
        base_sources={_SOURCE_PATH: base},
        head_sources={_SOURCE_PATH: head},
    )


def _ref(input: BehaviorAnalysisInput, side: Literal["base", "head"]) -> SourceRef:
    return SourceRef(
        repo_relative_path=_SOURCE_PATH,
        revision=input.base_sha if side == "base" else input.head_sha,
        start_line=1,
        role="implementation",
    )


def _candidate(
    input: BehaviorAnalysisInput,
    key: str,
    classification: str,
    *,
    confidence: str = "high",
) -> BehaviorImpactCandidate:
    if classification == "behavior_added":
        evidence = (_ref(input, "head"),)
    elif classification == "behavior_removed":
        evidence = (_ref(input, "base"),)
    else:
        evidence = (_ref(input, "base"), _ref(input, "head"))
    return BehaviorImpactCandidate(
        key=key,
        title=key.replace("-", " ").title(),
        classification=classification,
        rationale=f"{key} changes externally observable behavior.",
        confidence=confidence,
        evidence=evidence,
    )


class ScenarioFakeAnalyzer:
    """Deterministic analyzer covering the normative scenario fixture matrix."""

    def __init__(self, *, fail_keys: set[str] | None = None) -> None:
        self.fail_keys = fail_keys or set()
        self.proposals: dict[str, HeadMutationProposal] = {}

    def identify_candidates(
        self, input: BehaviorAnalysisInput, context: OperationContext
    ) -> BehaviorImpactAnalysis:
        del context
        scenario = input.repository.removeprefix("fixture/")
        if scenario in {"behavior-neutral-refactor", "tests-only"}:
            return BehaviorImpactAnalysis(
                non_behavioral_summary=(
                    "The change does not alter externally observable behavior.",
                )
            )
        if scenario == "fan-out":
            candidates = (
                _candidate(input, "email-receipt", "behavior_added"),
                _candidate(input, "audit-receipt", "behavior_added"),
            )
        elif scenario == "added-removed":
            candidates = (
                _candidate(input, "added-flow", "behavior_added"),
                _candidate(input, "removed-flow", "behavior_removed"),
            )
        elif scenario == "one-candidate-failure":
            candidates = (
                _candidate(input, "bad-candidate", "behavior_added"),
                _candidate(input, "good-candidate", "behavior_added"),
            )
        elif scenario == "uncertainty":
            candidates = (
                _candidate(
                    input,
                    "uncertain-timeout",
                    "possibly_behavioral",
                    confidence="low",
                ),
            )
        else:
            candidates = (_candidate(input, scenario, "behavior_modified"),)
        return BehaviorImpactAnalysis(candidates=candidates)

    def build_behavior(
        self,
        candidate: BehaviorImpactCandidate,
        input: BehaviorAnalysisInput,
        side: Literal["base", "head"],
        context: OperationContext,
    ) -> BehaviorDraft:
        del context
        if candidate.key in self.fail_keys:
            raise RuntimeError("PRIVATE_FIXTURE_FAILURE")
        ref = _ref(input, side)
        if candidate.key == "conditional-change":
            body = (
                DecisionDraftStep(
                    key="eligibility",
                    question="Is the customer eligible?",
                    yes=(
                        OutcomeDraftStep(
                            key="approved", title="Apply discount", source_refs=(ref,)
                        ),
                    ),
                    no=(
                        OutcomeDraftStep(
                            key="declined", title="Keep full price", source_refs=(ref,)
                        ),
                    ),
                    source_refs=(ref,),
                ),
            )
        elif candidate.key == "event-removal":
            body = (
                ActionDraftStep(
                    key="save-order", title="Save order", source_refs=(ref,)
                ),
                ActionDraftStep(
                    key="publish-event",
                    title="Publish legacy order event",
                    source_refs=(ref,),
                ),
            )
        else:
            titles = {
                "payment-retry": "Charge payment once",
                "config-behavior": "Wait one second before retrying",
                "uncertain-timeout": "Return timeout immediately",
            }
            body = (
                ActionDraftStep(
                    key=f"{candidate.key}-step",
                    title=titles.get(candidate.key, candidate.title),
                    source_refs=(ref,),
                ),
            )
        return BehaviorDraft(title=candidate.title, body=body)

    def propose_head_mutation(
        self,
        candidate: BehaviorImpactCandidate,
        base_model: BehaviorModel,
        input: BehaviorAnalysisInput,
        context: OperationContext,
    ) -> HeadMutationProposal:
        del context
        head_ref = _ref(input, "head")
        if candidate.key == "payment-retry":
            commands = (
                UpdateStepCommand(
                    command_id="ground-payment-head",
                    step_id=base_model.body[0].id,
                    patch=ActionStepPatch(source_refs=(head_ref,)),
                    evidence=(head_ref,),
                ),
                InsertStepCommand(
                    command_id="insert-payment-retry",
                    sequence=BehaviorBodyRef(),
                    index=1,
                    step=LoopDraftStep(
                        key="retry-loop",
                        title="Retry transient payment failures",
                        condition="the gateway failure is transient",
                        max_iterations=3,
                        body=(
                            ActionDraftStep(
                                key="retry-charge",
                                title="Charge payment again",
                                source_refs=(head_ref,),
                            ),
                        ),
                        source_refs=(head_ref,),
                    ),
                    evidence=(head_ref,),
                    confidence="high",
                ),
            )
        elif candidate.key == "conditional-change":
            decision = base_model.body[0]
            commands = (
                UpdateStepCommand(
                    command_id="narrow-condition",
                    step_id=decision.id,
                    patch=DecisionStepPatch(
                        question="Is the premium customer eligible?",
                        source_refs=(head_ref,),
                    ),
                ),
                UpdateStepCommand(
                    command_id="ground-approved",
                    step_id=decision.yes[0].id,
                    patch=OutcomeStepPatch(source_refs=(head_ref,)),
                ),
                UpdateStepCommand(
                    command_id="ground-declined",
                    step_id=decision.no[0].id,
                    patch=OutcomeStepPatch(source_refs=(head_ref,)),
                ),
            )
        elif candidate.key == "event-removal":
            commands = (
                UpdateStepCommand(
                    command_id="ground-order-head",
                    step_id=base_model.body[0].id,
                    patch=ActionStepPatch(source_refs=(head_ref,)),
                ),
                RemoveStepCommand(
                    command_id="remove-legacy-event",
                    step_id=base_model.body[1].id,
                    evidence=(head_ref,),
                ),
            )
        else:
            titles = {
                "config-behavior": "Use the configured delay before retrying",
                "uncertain-timeout": "Possibly retry after timeout",
            }
            commands = (
                UpdateStepCommand(
                    command_id=f"update-{candidate.key}",
                    step_id=base_model.body[0].id,
                    patch=ActionStepPatch(
                        title=titles[candidate.key], source_refs=(head_ref,)
                    ),
                    evidence=(head_ref,),
                ),
            )
        proposal = HeadMutationProposal(
            base_behavior_revision=base_model.revision,
            commands=commands,
            summary=f"Applied the {candidate.key} behavior change.",
            assumptions=("The supplied revision snapshots are complete.",),
            unresolved_questions=("Runtime traces were not available.",),
            confidence="low" if candidate.key == "uncertain-timeout" else "high",
        )
        self.proposals[candidate.key] = proposal
        return proposal


def _run(name: str, analyzer: ScenarioFakeAnalyzer | None = None):
    selected = analyzer or ScenarioFakeAnalyzer()
    comparison = build_behavior_comparison(
        selected,
        fixture_input(name),
        OperationContext(run_id=f"scenario-{name}", actor="scenario-test", step=4),
        max_candidates=8,
    )
    return comparison, selected


@pytest.mark.parametrize(
    ("name", "change_type", "after_text"),
    [
        ("conditional-change", "step_changed", "premium customer"),
        ("config-behavior", "step_changed", "configured delay"),
        ("event-removal", "step_removed", "Publish legacy order event"),
    ],
)
def test_modified_fixture_scenarios_produce_expected_semantic_and_text_review(
    name, change_type, after_text
) -> None:
    comparison, _ = _run(name)

    assert comparison.status == "complete"
    item = comparison.behaviors[0]
    assert item.before is not None and item.after is not None
    assert item.before.id == item.after.id
    assert change_type in {change.type for change in item.diff.changes}
    projection = item.text_projection
    assert projection.before and projection.changes and projection.after
    if name == "event-removal":
        assert after_text in projection.before and after_text not in projection.after
    else:
        assert after_text in projection.after


def test_payment_retry_flow_runs_base_commands_after_semantic_text_and_source_graph() -> None:
    comparison, analyzer = _run("payment-retry")
    repeated, _ = _run("payment-retry")

    assert comparison == repeated
    assert comparison.status == "complete"
    item = comparison.behaviors[0]
    proposal = analyzer.proposals["payment-retry"]
    assert item.before is not None and item.after is not None
    assert proposal.base_behavior_revision == item.before.revision
    assert [command.type for command in proposal.commands] == [
        "update_step",
        "insert_step",
    ]
    assert item.before.body[0].id == item.after.body[0].id
    assert any(change.type == "step_added" for change in item.diff.changes)
    assert "Retry transient payment failures" in item.text_projection.after
    assert "Retry transient payment failures" in item.text_projection.changes

    graph = GraphIndexer().index(fixture_input("payment-retry").head_sources)
    symbols = {node.name: node for node in graph.query_nodes(path=_SOURCE_PATH)}
    assert {"chargePayment", "retryPayment"} <= set(symbols)
    edges = {(edge.source, edge.target, edge.kind) for edge in graph.edges}
    assert (
        symbols["chargePayment"].id,
        symbols["retryPayment"].id,
        "call",
    ) in edges


def test_behavior_neutral_refactor_and_tests_only_changes_claim_no_behavior() -> None:
    for name in ("behavior-neutral-refactor", "tests-only"):
        comparison, _ = _run(name)
        assert comparison.status == "complete"
        assert comparison.behaviors == ()
        assert comparison.non_behavioral_summary


def test_uncertainty_remains_visible_instead_of_becoming_a_definitive_claim() -> None:
    comparison, _ = _run("uncertainty")

    assert comparison.summary.uncertain_behaviors == 1
    item = comparison.behaviors[0]
    assert item.classification == "possibly_behavioral"
    assert item.confidence == "low"
    assert item.unresolved_questions


def test_fan_out_is_deterministic_and_added_removed_are_first_class() -> None:
    fanout, _ = _run("fan-out")
    presence, _ = _run("added-removed")

    assert [item.title for item in fanout.behaviors] == [
        "Audit Receipt",
        "Email Receipt",
    ]
    assert all(item.classification == "behavior_added" for item in fanout.behaviors)
    assert {item.classification for item in presence.behaviors} == {
        "behavior_added",
        "behavior_removed",
    }
    assert presence.summary.added_behaviors == presence.summary.removed_behaviors == 1


def test_one_candidate_failure_keeps_the_independent_success_and_sanitizes_detail() -> None:
    analyzer = ScenarioFakeAnalyzer(fail_keys={"bad-candidate"})
    comparison, _ = _run("one-candidate-failure", analyzer)

    assert comparison.status == "partial"
    assert [item.title for item in comparison.behaviors] == ["Good Candidate"]
    assert "PRIVATE_FIXTURE_FAILURE" not in json.dumps(comparison.model_dump(mode="json"))


class MalformedFakeAnalyzer(ScenarioFakeAnalyzer):
    def identify_candidates(self, input, context):
        del input, context
        return {"candidates": "not-a-list", "unexpected": "PRIVATE_OUTPUT"}


def test_malformed_analyzer_output_fails_closed_without_leaking_output() -> None:
    comparison = build_behavior_comparison(
        MalformedFakeAnalyzer(),
        fixture_input("malformed-output"),
        OperationContext(run_id="scenario-malformed", actor="scenario-test"),
        max_candidates=8,
    )

    assert comparison.status == "failed"
    assert comparison.behaviors == ()
    serialized = json.dumps(comparison.model_dump(mode="json"))
    assert "PRIVATE_OUTPUT" not in serialized
    assert "did not satisfy the behavior schema" in serialized


class ScenarioFixtureVcs:
    """Revision-aware VCS fake that drives the production orchestrator steps."""

    def __init__(self, name: str) -> None:
        self.input = fixture_input(name)
        self.metadata = PRMetadata(
            url=f"https://example.test/pull/{name}",
            repository=self.input.repository,
            pull_request_id=name,
            title=f"scenario fixture: {name}",
            author="scenario-test",
            source_branch="fixture-head",
            target_branch="fixture-base",
            source_revision=HEAD_SHA,
            target_revision=BASE_SHA,
        )

    def get_pull_request(self, url: str, context: OperationContext) -> PRMetadata:
        assert url == self.metadata.url and context.step == 1
        return self.metadata

    def get_diff(
        self,
        pull_request: PRMetadata,
        context: OperationContext,
        *,
        base_revision: str | None = None,
        head_revision: str | None = None,
    ) -> RevisionDiff:
        assert pull_request == self.metadata and context.step == 2
        assert (base_revision, head_revision) == (BASE_SHA, HEAD_SHA)
        return RevisionDiff(
            base_revision=BASE_SHA,
            head_revision=HEAD_SHA,
            diff=self.input.diff,
        )

    def list_repository_files(
        self,
        pull_request: PRMetadata,
        context: OperationContext,
        *,
        revision: str | None = None,
    ) -> tuple[str, ...]:
        assert pull_request == self.metadata and context.step == 2
        return tuple(self._sources(revision))

    def get_file(
        self,
        pull_request: PRMetadata,
        path: str,
        context: OperationContext,
        *,
        revision: str | None = None,
    ) -> SourceFile:
        assert pull_request == self.metadata and context.step == 2
        return SourceFile(path=path, content=self._sources(revision)[path], revision=revision)

    def _sources(self, revision: str | None) -> dict[str, str]:
        if revision == BASE_SHA:
            return dict(self.input.base_sources)
        if revision in {None, HEAD_SHA}:
            return dict(self.input.head_sources)
        raise ValueError("unknown scenario fixture revision")


class ScenarioReviewLlm:
    """Finish the independent correctness-review step without network access."""

    def complete(self, request: LLMRequest, context: OperationContext) -> LLMTurn:
        assert request.tool_call_budget == 0
        assert context.step == 5
        result = {
            "findings": [],
            "summary": "No independent correctness findings in the deterministic fixture.",
            "confidence": 1.0,
        }
        return LLMTurn(
            content=(LLMContent(type="text", text=json.dumps(result)),),
            stop_reason="end_turn",
        )


class ScenarioKnowledgeStore:
    def write(self, note: KnowledgeNote, context: OperationContext) -> KnowledgeRef:
        return KnowledgeRef(key=note.key, path=f"fixture://{note.key}", title=note.title)

    def get(self, key: str, context: OperationContext) -> KnowledgeNote | None:
        del key, context
        return None

    def search(
        self, query: str, context: OperationContext, *, limit: int = 10
    ) -> tuple[KnowledgeRef, ...]:
        del query, context, limit
        return ()


def _run_through_orchestrator(tmp_path, name: str, analyzer=None, *, suffix: str = ""):
    """Run VCS -> full flow -> SQLite, then retrieve from a fresh connection."""

    selected = analyzer or ScenarioFakeAnalyzer()
    database = tmp_path / f"{name}{suffix}.sqlite"
    events = SQLiteEventStore(migrated_url(database))
    graph = GraphStore(migrated_path(database))
    artifacts = PrReviewArtifactStore(migrated_path(database))
    vcs = ScenarioFixtureVcs(name)
    orchestrator = PrReviewOrchestrator(
        PrReviewDependencies(
            vcs=vcs,
            llm=ScenarioReviewLlm(),
            knowledge=ScenarioKnowledgeStore(),
            event_store=events,
            graph_store=graph,
            artifacts=artifacts,
            behavior_analyzer=selected,
        ),
        PrReviewConfig(
            tool_call_budget=0,
            max_turns=1,
            max_source_files=1,
            max_dependency_depth=0,
            response_cache_enabled=False,
        ),
    )

    run_id = f"scenario-e2e-{name}{suffix}"
    try:
        result = orchestrator.start(vcs.metadata.url, run_id=run_id)
        recorded = tuple(events.read(run_id))
        terminal_steps = {
            event.payload["step"]
            for event in recorded
            if str(event.type) in {EventType.STEP_COMPLETED, EventType.STEP_SKIPPED}
        }
        assert result.status == "completed"
        assert terminal_steps == set(range(1, len(orchestrator.definition.steps) + 1))
        assert any(
            str(event.type) == EventType.BEHAVIOR_COMPARISON_RECORDED
            for event in recorded
        )
        assert graph.load_graph(run_id) is not None
    finally:
        artifacts.close()
        graph.close()
        events.close()

    with PrReviewArtifactStore(migrated_path(database)) as reopened:
        base = reopened.load_revision_sources(run_id, "base")
        head = reopened.load_revision_sources(run_id, "head")
        comparison = reopened.load_behavior_comparison(run_id)
    assert base is not None and base.revision == BASE_SHA
    assert head is not None and head.revision == HEAD_SHA
    assert dict(base.sources) == dict(fixture_input(name).base_sources)
    assert dict(head.sources) == dict(fixture_input(name).head_sources)
    assert comparison is not None
    return comparison, selected, recorded


@pytest.mark.parametrize(
    ("name", "change_type", "review_text"),
    [
        ("conditional-change", "step_changed", "premium customer"),
        ("config-behavior", "step_changed", "configured delay"),
        ("event-removal", "step_removed", "Publish legacy order event"),
    ],
)
def test_modified_normative_scenarios_cross_full_orchestrator_and_sqlite(
    tmp_path, name: str, change_type: str, review_text: str
) -> None:
    comparison, _, _ = _run_through_orchestrator(tmp_path, name)

    assert comparison.status == "complete"
    item = comparison.behaviors[0]
    assert change_type in {change.type for change in item.diff.changes}
    if name == "event-removal":
        assert review_text in item.text_projection.before
        assert review_text not in item.text_projection.after
    else:
        assert review_text in item.text_projection.after


@pytest.mark.parametrize("name", ["behavior-neutral-refactor", "tests-only"])
def test_non_behavioral_scenarios_cross_full_orchestrator_and_sqlite(
    tmp_path, name: str
) -> None:
    comparison, _, _ = _run_through_orchestrator(tmp_path, name)

    assert comparison.status == "complete"
    assert comparison.behaviors == ()
    assert comparison.non_behavioral_summary


@pytest.mark.parametrize(
    ("name", "expected_classifications", "expected_uncertain"),
    [
        ("fan-out", ["behavior_added", "behavior_added"], 0),
        ("added-removed", ["behavior_added", "behavior_removed"], 0),
        ("uncertainty", ["possibly_behavioral"], 1),
    ],
)
def test_presence_fanout_and_uncertainty_cross_full_orchestrator_and_sqlite(
    tmp_path,
    name: str,
    expected_classifications: list[str],
    expected_uncertain: int,
) -> None:
    comparison, _, _ = _run_through_orchestrator(tmp_path, name)

    assert comparison.status == "complete"
    assert sorted(item.classification for item in comparison.behaviors) == sorted(
        expected_classifications
    )
    assert comparison.summary.uncertain_behaviors == expected_uncertain
    if name == "fan-out":
        assert [item.title for item in comparison.behaviors] == [
            "Audit Receipt",
            "Email Receipt",
        ]
    elif name == "added-removed":
        assert comparison.summary.added_behaviors == 1
        assert comparison.summary.removed_behaviors == 1
    else:
        assert comparison.behaviors[0].unresolved_questions


def _step_ids(steps) -> tuple[str, ...]:
    result: list[str] = []
    for step in steps:
        result.append(step.id)
        if step.type == "decision":
            result.extend(_step_ids(step.yes))
            result.extend(_step_ids(step.no))
        elif step.type == "loop":
            result.extend(_step_ids(step.body))
    return tuple(result)


def test_payment_retry_e2e_validates_commands_stable_ids_semantic_diff_and_text(
    tmp_path,
) -> None:
    comparison, analyzer, _ = _run_through_orchestrator(tmp_path, "payment-retry")
    repeated, _, _ = _run_through_orchestrator(
        tmp_path, "payment-retry", suffix="-repeated"
    )

    item = comparison.behaviors[0]
    repeated_item = repeated.behaviors[0]
    proposal = analyzer.proposals["payment-retry"]
    assert item.before is not None and item.after is not None
    assert repeated_item.before is not None and repeated_item.after is not None
    assert comparison == repeated
    assert proposal.base_behavior_revision == item.before.revision
    assert [command.command_id for command in proposal.commands] == [
        "ground-payment-head",
        "insert-payment-retry",
    ]
    assert UpdateStepCommand.model_validate(
        proposal.commands[0].model_dump(exclude_none=True)
    ) == proposal.commands[0]
    insertion = InsertStepCommand.model_validate(proposal.commands[1].model_dump())
    assert insertion == proposal.commands[1]
    assert insertion.sequence == BehaviorBodyRef()
    assert insertion.index == 1
    assert insertion.evidence[0].revision == HEAD_SHA
    assert item.id == repeated_item.id
    assert (
        item.before.id
        == item.after.id
        == repeated_item.before.id
        == repeated_item.after.id
    )
    assert _step_ids(item.before.body) == _step_ids(repeated_item.before.body)
    assert _step_ids(item.after.body) == _step_ids(repeated_item.after.body)
    retry_step = item.after.body[1]
    assert retry_step.type == "loop"
    added = [change for change in item.diff.changes if change.type == "step_added"]
    assert [change.step_id for change in added] == list(_step_ids((retry_step,)))
    assert "Retry transient payment failures" not in item.text_projection.before
    assert "Retry transient payment failures" in item.text_projection.changes
    assert "Retry transient payment failures" in item.text_projection.after


def test_malformed_output_fails_closed_through_full_orchestrator_and_sqlite(
    tmp_path,
) -> None:
    comparison, _, _ = _run_through_orchestrator(
        tmp_path, "malformed-output", MalformedFakeAnalyzer()
    )

    serialized = json.dumps(comparison.model_dump(mode="json"))
    assert comparison.status == "failed"
    assert comparison.behaviors == ()
    assert "PRIVATE_OUTPUT" not in serialized
    assert "did not satisfy the behavior schema" in serialized


def test_candidate_failure_preserves_success_through_full_orchestrator_and_sqlite(
    tmp_path,
) -> None:
    comparison, _, _ = _run_through_orchestrator(
        tmp_path,
        "one-candidate-failure",
        ScenarioFakeAnalyzer(fail_keys={"bad-candidate"}),
    )

    assert comparison.status == "partial"
    assert [item.title for item in comparison.behaviors] == ["Good Candidate"]
    assert "PRIVATE_FIXTURE_FAILURE" not in json.dumps(comparison.model_dump(mode="json"))
