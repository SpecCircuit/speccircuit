from __future__ import annotations

import json
from collections.abc import Sequence

import pytest

from speccircuit_core.behavior import (
    COMMAND_REJECTION_PHASES,
    COMMAND_REJECTION_REASONS,
    ActionDraftStep,
    ActionStepPatch,
    BehaviorCommandError,
    BehaviorDraft,
    BehaviorModel,
    RemoveStepCommand,
    SourceRef,
    UpdateStepCommand,
    canonicalize_behavior_draft,
)
from speccircuit_core.events import EventType, Recorder, SQLiteEventStore
from speccircuit_core.models import (
    ChangedFile,
    LLMContent,
    LLMRequest,
    LLMTurn,
    LLMUsage,
    OperationContext,
    PRDiff,
)
from speccircuit_core.ports import TransientProviderError
from speccircuit_pr_review import (
    BehaviorAnalysisInput,
    BehaviorImpactAnalysis,
    BehaviorImpactCandidate,
    BehaviorPromptBudgetError,
    HeadMutationProposal,
    LlmBehaviorAnalyzer,
    PrReviewConfig,
    build_behavior_comparison,
)
from speccircuit_pr_review.behavior_analysis import (
    BehaviorBudgetExhaustedError,
    BehaviorProviderUnavailableError,
    BehaviorTurnTruncatedError,
)
from speccircuit_pr_review.behavior_pipeline import (
    _COMMAND_REJECTION_DETAILS,
    _COMMAND_REJECTION_REASONS,
    _SAFE_FAILURE_MESSAGES,
    _UNKNOWN_COMMAND_REJECTION,
    _failure_reason,
)
from support.db import migrated_url

BASE_SHA = "a" * 40
HEAD_SHA = "b" * 40
OTHER_SHA = "c" * 40


def analysis_input() -> BehaviorAnalysisInput:
    return BehaviorAnalysisInput(
        repository="acme/widget",
        base_sha=BASE_SHA,
        head_sha=HEAD_SHA,
        diff=PRDiff(
            text="diff --git a/src/service.py b/src/service.py\n-secret\n+marker\n",
            files=(ChangedFile(path="src/service.py"),),
        ),
        base_sources={"src/service.py": "def run():\n    return 'before'\n"},
        head_sources={"src/service.py": "def run():\n    return 'after'\n"},
    )


def evidence(revision: str) -> SourceRef:
    return SourceRef(
        repo_relative_path="src/service.py",
        revision=revision,
        start_line=1,
        role="implementation",
    )


def candidate(
    key: str,
    classification: str,
    *,
    title: str | None = None,
    candidate_evidence: tuple[SourceRef, ...] | None = None,
) -> BehaviorImpactCandidate:
    if candidate_evidence is None:
        if classification == "behavior_added":
            candidate_evidence = (evidence(HEAD_SHA),)
        elif classification == "behavior_removed":
            candidate_evidence = (evidence(BASE_SHA),)
        else:
            candidate_evidence = (evidence(BASE_SHA), evidence(HEAD_SHA))
    return BehaviorImpactCandidate(
        key=key,
        title=title or key.title(),
        classification=classification,
        rationale=f"{key} changes observable behavior.",
        confidence="high",
        evidence=candidate_evidence,
    )


def draft(
    title: str,
    revision: str,
    *,
    action_title: str = "Before",
    evidence_path: str = "src/service.py",
    evidence_line: int = 1,
    include_evidence: bool = True,
) -> BehaviorDraft:
    source_refs = (
        (
            SourceRef(
                repo_relative_path=evidence_path,
                revision=revision,
                start_line=evidence_line,
                role="implementation",
            ),
        )
        if include_evidence
        else ()
    )
    return BehaviorDraft(
        title=title,
        body=(
            ActionDraftStep(
                key="action",
                title=action_title,
                source_refs=source_refs,
                confidence="high",
            ),
        ),
    )


class ScriptedAnalyzer:
    def __init__(
        self,
        candidates: Sequence[BehaviorImpactCandidate],
        *,
        fail_keys: set[str] | None = None,
        evidence_revision: str | None = None,
        evidence_path: str = "src/service.py",
        evidence_line: int = 1,
        wrong_base_revision: bool = False,
        include_step_evidence: bool = True,
        mutation_evidence_revision: str | None = None,
        reject_commands: bool = False,
    ) -> None:
        self.analysis = BehaviorImpactAnalysis(
            candidates=tuple(candidates),
            non_behavioral_summary=("Formatting-only changes were ignored.",),
            coverage_notes=("Snapshot was bounded.",),
        )
        self.fail_keys = fail_keys or set()
        self.evidence_revision = evidence_revision
        self.evidence_path = evidence_path
        self.evidence_line = evidence_line
        self.wrong_base_revision = wrong_base_revision
        self.include_step_evidence = include_step_evidence
        self.mutation_evidence_revision = mutation_evidence_revision
        self.reject_commands = reject_commands
        self.build_calls: list[tuple[str, str]] = []

    def identify_candidates(
        self, input: BehaviorAnalysisInput, context: OperationContext
    ) -> BehaviorImpactAnalysis:
        del input, context
        return self.analysis

    def build_behavior(
        self,
        item: BehaviorImpactCandidate,
        input: BehaviorAnalysisInput,
        side: str,
        context: OperationContext,
    ) -> BehaviorDraft:
        del context
        self.build_calls.append((item.key, side))
        if item.key in self.fail_keys:
            raise RuntimeError("RAW_FAILURE_DETAIL")
        revision = self.evidence_revision or (
            input.base_sha if side == "base" else input.head_sha
        )
        return draft(
            item.title,
            revision,
            evidence_path=self.evidence_path,
            evidence_line=self.evidence_line,
            include_evidence=self.include_step_evidence,
        )

    def propose_head_mutation(
        self,
        item: BehaviorImpactCandidate,
        base_model: BehaviorModel,
        input: BehaviorAnalysisInput,
        context: OperationContext,
    ) -> HeadMutationProposal:
        del context
        if item.key in self.fail_keys:
            raise RuntimeError("RAW_FAILURE_DETAIL")
        revision = "f" * 64 if self.wrong_base_revision else base_model.revision
        head_evidence = evidence(self.mutation_evidence_revision or input.head_sha)
        commands: tuple[UpdateStepCommand | RemoveStepCommand, ...] = (
            UpdateStepCommand(
                command_id=f"update-{item.key}",
                step_id=base_model.body[0].id,
                patch=ActionStepPatch(title="After", source_refs=(head_evidence,)),
                evidence=(head_evidence,),
            ),
        )
        if self.reject_commands:
            # A well-formed command naming a step the base model does not contain --
            # the shape that survived both LLM calls and failed at application.
            commands = (
                RemoveStepCommand(
                    command_id=f"remove-{item.key}", step_id="RAW_FAILURE_DETAIL"
                ),
            )
        return HeadMutationProposal(
            base_behavior_revision=revision,
            commands=commands,
            summary=f"Updated {item.title}.",
            assumptions=("Inputs remain valid.",),
            unresolved_questions=("Legacy callers were not executed.",),
            confidence="medium",
        )


def run_pipeline(analyzer: ScriptedAnalyzer, *, limit: int = 8):
    return build_behavior_comparison(
        analyzer,
        analysis_input(),
        OperationContext(run_id="behavior-test", actor="test", step=5),
        limit,
    )


def test_modified_applies_commands_and_preserves_existing_ids() -> None:
    result = run_pipeline(ScriptedAnalyzer((candidate("checkout", "behavior_modified"),)))

    assert result.status == "complete"
    assert result.summary.modified_behaviors == 1
    item = result.behaviors[0]
    assert item.before is not None and item.after is not None
    assert item.before.id == item.after.id
    assert item.before.body[0].id == item.after.body[0].id
    assert item.before.body[0].title == "Before"
    assert item.after.body[0].title == "After"
    assert item.diff.status == "modified"
    assert item.confidence == "medium"
    assert any("head model sourceRefs" in note for note in item.coverage_notes)


def test_added_and_removed_build_only_the_present_side() -> None:
    analyzer = ScriptedAnalyzer(
        (
            candidate("removed", "behavior_removed"),
            candidate("added", "behavior_added"),
        )
    )

    result = run_pipeline(analyzer)

    assert result.status == "complete"
    assert [item.classification for item in result.behaviors] == [
        "behavior_added",
        "behavior_removed",
    ]
    assert analyzer.build_calls == [("added", "head"), ("removed", "base")]
    assert result.behaviors[0].before is None
    assert result.behaviors[1].after is None
    assert result.summary.added_behaviors == 1
    assert result.summary.removed_behaviors == 1


def test_zero_candidates_is_a_complete_zero_item_comparison() -> None:
    result = run_pipeline(ScriptedAnalyzer(()))

    assert result.status == "complete"
    assert result.behaviors == ()
    assert result.non_behavioral_summary == ("Formatting-only changes were ignored.",)
    assert result.summary.model_dump() == {
        "modified_behaviors": 0,
        "added_behaviors": 0,
        "removed_behaviors": 0,
        "uncertain_behaviors": 0,
    }


def test_fanout_order_and_ids_are_stable() -> None:
    first_candidates = tuple(
        candidate(key, "behavior_added") for key in ("zeta", "alpha", "middle")
    )
    second_candidates = tuple(reversed(first_candidates))

    first = run_pipeline(ScriptedAnalyzer(first_candidates))
    second = run_pipeline(ScriptedAnalyzer(second_candidates))

    assert [item.title for item in first.behaviors] == ["Alpha", "Middle", "Zeta"]
    assert first == second


def test_candidate_cap_is_reported_and_marks_partial_coverage() -> None:
    analyzer = ScriptedAnalyzer(
        tuple(candidate(key, "behavior_added") for key in ("c", "a", "b"))
    )

    result = run_pipeline(analyzer, limit=2)

    assert result.status == "partial"
    assert [item.title for item in result.behaviors] == ["A", "B"]
    assert analyzer.build_calls == [("a", "head"), ("b", "head")]
    assert any("analyzed 2 of 3" in note for note in result.coverage_notes)


def test_candidate_failures_are_sanitized_and_set_partial_or_failed() -> None:
    items = (
        candidate("bad", "behavior_added"),
        candidate("good", "behavior_added"),
    )
    partial = run_pipeline(ScriptedAnalyzer(items, fail_keys={"bad"}))
    failed = run_pipeline(ScriptedAnalyzer(items, fail_keys={"bad", "good"}))

    assert partial.status == "partial"
    assert [item.title for item in partial.behaviors] == ["Good"]
    assert failed.status == "failed"
    assert failed.behaviors == ()
    serialized = json.dumps(failed.model_dump(mode="json"))
    assert "RAW_FAILURE_DETAIL" not in serialized


def test_missing_and_wrong_side_candidate_evidence_isolated_per_candidate() -> None:
    candidates = (
        candidate("good", "behavior_added"),
        candidate("missing", "behavior_added", candidate_evidence=()),
        candidate(
            "wrong-side",
            "behavior_added",
            candidate_evidence=(evidence(BASE_SHA),),
        ),
    )

    result = run_pipeline(ScriptedAnalyzer(candidates))

    assert result.status == "partial"
    assert [item.title for item in result.behaviors] == ["Good"]


def test_model_steps_require_evidence_from_the_exact_comparison_side() -> None:
    missing = run_pipeline(
        ScriptedAnalyzer(
            (candidate("missing-step", "behavior_added"),),
            include_step_evidence=False,
        )
    )
    wrong_before = run_pipeline(
        ScriptedAnalyzer(
            (candidate("removed", "behavior_removed"),),
            evidence_revision=HEAD_SHA,
        )
    )
    wrong_after = run_pipeline(
        ScriptedAnalyzer(
            (candidate("modified", "behavior_modified"),),
            mutation_evidence_revision=BASE_SHA,
        )
    )

    assert missing.status == wrong_before.status == wrong_after.status == "failed"
    assert missing.behaviors == wrong_before.behaviors == wrong_after.behaviors == ()


def test_wrong_base_revision_and_invalid_evidence_fail_the_candidate() -> None:
    modified = candidate("modified", "behavior_modified")
    wrong_revision = run_pipeline(
        ScriptedAnalyzer((modified,), wrong_base_revision=True)
    )
    invalid_evidence = run_pipeline(
        ScriptedAnalyzer(
            (candidate("added", "behavior_added"),),
            evidence_revision=OTHER_SHA,
        )
    )
    invalid_path = run_pipeline(
        ScriptedAnalyzer(
            (candidate("added-path", "behavior_added"),),
            evidence_path="src/missing.py",
        )
    )
    invalid_lines = run_pipeline(
        ScriptedAnalyzer(
            (candidate("added-lines", "behavior_added"),),
            evidence_line=99,
        )
    )

    assert wrong_revision.status == "failed"
    assert invalid_evidence.status == "failed"
    assert invalid_path.status == "failed"
    assert invalid_lines.status == "failed"
    assert wrong_revision.behaviors == invalid_evidence.behaviors == ()


class ScriptedLlm:
    def __init__(
        self,
        texts: Sequence[str],
        output_tokens: Sequence[int] | None = None,
        *,
        transient_failures: int = 0,
        stop_reasons: Sequence[str | None] | None = None,
    ) -> None:
        self.texts = list(texts)
        self.output_tokens = list(output_tokens or (3 for _ in texts))
        self.requests: list[LLMRequest] = []
        self.transient_failures = transient_failures
        self.stop_reasons = list(stop_reasons or (None for _ in texts))

    def complete(self, request: LLMRequest, context: OperationContext) -> LLMTurn:
        del context
        self.requests.append(request)
        if self.transient_failures:
            self.transient_failures -= 1
            raise TransientProviderError("APIConnectionError from the LLM provider")
        if not self.texts:
            raise AssertionError("unexpected LLM call")
        return LLMTurn(
            content=(LLMContent(type="text", text=self.texts.pop(0)),),
            stop_reason=self.stop_reasons.pop(0),
            usage=LLMUsage(
                tokens_in=7, tokens_out=self.output_tokens.pop(0), cost=0.01
            ),
        )


def valid_analysis_json(
    candidates: Sequence[BehaviorImpactCandidate] = (),
) -> str:
    return json.dumps(
        {
            "candidates": [
                item.model_dump(mode="json", by_alias=True) for item in candidates
            ],
            "nonBehavioralSummary": ["No behavior change."],
            "coverageNotes": [],
        }
    )


def valid_draft_json(title: str = "Added") -> str:
    return draft(title, HEAD_SHA).model_dump_json(by_alias=True)


def recorded_analyzer(
    tmp_path,
    texts: Sequence[str],
    *,
    config: PrReviewConfig | None = None,
    output_tokens: Sequence[int] | None = None,
    transient_failures: int = 0,
    stop_reasons: Sequence[str | None] | None = None,
):
    store = SQLiteEventStore(migrated_url(tmp_path / 'behavior-events.sqlite'))
    provider = ScriptedLlm(
        texts,
        output_tokens,
        transient_failures=transient_failures,
        stop_reasons=stop_reasons,
    )
    analyzer = LlmBehaviorAnalyzer(
        provider,
        Recorder(store, "behavior-llm", "behavior-analyzer"),
        config or PrReviewConfig(model="fixture", max_behavior_prompt_chars=120_000),
    )
    return store, provider, analyzer


def test_llm_behavior_analyzer_accepts_fenced_valid_json(tmp_path) -> None:
    store, provider, analyzer = recorded_analyzer(
        tmp_path, [f"```json\n{valid_analysis_json()}\n```"]
    )
    try:
        result = analyzer.identify_candidates(
            analysis_input(), OperationContext(run_id="behavior-llm", actor="test")
        )

        assert result.non_behavioral_summary == ("No behavior change.",)
        assert len(provider.requests) == 1
        assert provider.requests[0].tools == ()
        assert provider.requests[0].tool_call_budget == 0
    finally:
        store.close()


def test_transient_provider_failure_is_retried_rather_than_losing_the_candidate(
    tmp_path,
) -> None:
    """A dropped connection cost run 705d115d a whole behavior.

    A stage is one call of several a candidate needs, and a candidate that loses any
    of them is dropped from the comparison. Nothing retried, so an infrastructure
    blip removed a behavior for a reason unrelated to the revision.
    """

    store, provider, analyzer = recorded_analyzer(
        tmp_path, [valid_analysis_json()], transient_failures=2
    )
    try:
        result = analyzer.identify_candidates(
            analysis_input(), OperationContext(run_id="behavior-llm", actor="test")
        )

        assert result.non_behavioral_summary == ("No behavior change.",)
        assert len(provider.requests) == 3
        # Every attempt is charged, or a flapping provider could outrun the ceiling.
        assert analyzer.requests_used == 3
        retried = [
            event
            for event in store.read("behavior-llm")
            if event.payload.get("outcome") == "provider_transient_failure"
        ]
        assert [event.payload["attempt"] for event in retried] == [1, 2]
    finally:
        store.close()


def test_exhausted_transient_retries_are_named_as_a_provider_failure(tmp_path) -> None:
    """Distinguish "could not reach the provider" from "the provider answered badly"."""

    config = PrReviewConfig(
        model="fixture", max_behavior_prompt_chars=120_000, max_behavior_transient_retries=1
    )
    store, provider, analyzer = recorded_analyzer(
        tmp_path, [valid_analysis_json()], config=config, transient_failures=5
    )
    try:
        with pytest.raises(BehaviorProviderUnavailableError):
            analyzer.identify_candidates(
                analysis_input(), OperationContext(run_id="behavior-llm", actor="test")
            )

        assert len(provider.requests) == 2
    finally:
        store.close()

    assert (
        _failure_reason(BehaviorProviderUnavailableError("unreachable"))
        == "the analyzer could not reach the model provider, after retrying"
    )


def test_a_turn_stopped_at_its_ceiling_is_not_reported_as_an_incomplete_call(
    tmp_path,
) -> None:
    """A truncated answer is an answer, and must not read as an unreached provider.

    Run 705d115d's last repair turn was funded 6137 tokens against an adaptive
    thinking model, spent all of them reasoning, and returned zero characters. That
    parsed as invalid JSON and surfaced as "the analyzer call did not complete" --
    describing a provider that had in fact replied.
    """

    store, provider, analyzer = recorded_analyzer(
        tmp_path, [""], stop_reasons=["max_tokens"]
    )
    try:
        with pytest.raises(BehaviorTurnTruncatedError):
            analyzer.identify_candidates(
                analysis_input(), OperationContext(run_id="behavior-llm", actor="test")
            )

        # One call, not a repair loop: a ceiling is not repaired by re-prompting.
        assert len(provider.requests) == 1
        truncated = [
            event
            for event in store.read("behavior-llm")
            if event.payload.get("outcome") == "turn_truncated"
        ]
        assert [event.payload["stop_reason"] for event in truncated] == ["max_tokens"]
    finally:
        store.close()


def test_an_empty_body_is_truncation_even_without_a_stop_reason(tmp_path) -> None:
    """Adapters that omit stop_reason must not lose the signal."""

    store, _provider, analyzer = recorded_analyzer(tmp_path, ["   \n  "])
    try:
        with pytest.raises(BehaviorTurnTruncatedError):
            analyzer.identify_candidates(
                analysis_input(), OperationContext(run_id="behavior-llm", actor="test")
            )
    finally:
        store.close()


def test_a_turn_is_refused_rather_than_underfunded(tmp_path) -> None:
    """Reasoning and the answer share one ceiling, so a floor beats a starved call.

    Below the floor the provider bills the full allowance and returns nothing, which
    costs a candidate and reports the wrong cause. Refusing keeps the real reason.
    """

    config = PrReviewConfig(
        model="fixture",
        max_behavior_prompt_chars=120_000,
        max_behavior_output_tokens=1_000,
        min_behavior_turn_tokens=2_048,
    )
    store, provider, analyzer = recorded_analyzer(
        tmp_path, [valid_analysis_json()], config=config
    )
    try:
        with pytest.raises(BehaviorBudgetExhaustedError):
            analyzer.identify_candidates(
                analysis_input(), OperationContext(run_id="behavior-llm", actor="test")
            )

        assert provider.requests == []
        exhausted = [
            event
            for event in store.read("behavior-llm")
            if event.payload.get("outcome") == "budget_exhausted"
        ]
        assert [event.payload["budget_reason"] for event in exhausted] == [
            "output_token_limit"
        ]
    finally:
        store.close()


def test_a_truncated_turn_is_named_as_a_ceiling_not_a_failed_call() -> None:
    assert (
        _failure_reason(BehaviorTurnTruncatedError("ceiling"))
        == "the analyzer response stopped at its output token ceiling"
    )
    assert _failure_reason(RuntimeError("something else")) == (
        "the analyzer call did not complete"
    )


def test_transient_retries_cannot_outrun_the_request_budget(tmp_path) -> None:
    """The retry spends the same budget the analyzer is bounded by, not a new one."""

    config = PrReviewConfig(
        model="fixture",
        max_behavior_prompt_chars=120_000,
        max_behavior_requests=2,
        max_behavior_transient_retries=8,
    )
    store, provider, analyzer = recorded_analyzer(
        tmp_path, [valid_analysis_json()], config=config, transient_failures=99
    )
    try:
        with pytest.raises(BehaviorBudgetExhaustedError):
            analyzer.identify_candidates(
                analysis_input(), OperationContext(run_id="behavior-llm", actor="test")
            )

        assert len(provider.requests) == config.max_behavior_requests
    finally:
        store.close()


def test_rejected_mutation_commands_are_not_reported_as_an_unreached_provider() -> None:
    """Both LLM calls succeeded; the mutation was rejected afterwards.

    ``BehaviorCommandError`` is a ``ValueError`` whose message interpolates its cause,
    so it matched neither the pydantic branch nor the safe-message lookup and fell to
    the generic label. Two candidates of run 705d115d were reported as unreachable
    provider calls when the provider had answered both times.
    """

    result = run_pipeline(
        ScriptedAnalyzer(
            (candidate("modified", "behavior_modified"),), reject_commands=True
        )
    )

    assert result.status == "failed"
    notes = " ".join(result.coverage_notes)
    assert _COMMAND_REJECTION_DETAILS["unknown_step"] in notes
    assert "the analyzer call did not complete" not in notes
    # The rejection text quotes the model it rejected, so it must never be repeated.
    assert "RAW_FAILURE_DETAIL" not in json.dumps(result.model_dump(mode="json"))


def test_every_command_rejection_phase_has_its_own_reason() -> None:
    """A new phase must not silently degrade to the catch-all label."""

    for phase, reason in _COMMAND_REJECTION_REASONS.items():
        assert _failure_reason(BehaviorCommandError("RAW_FAILURE_DETAIL", phase=phase)) == reason
    assert (
        _failure_reason(BehaviorCommandError("RAW_FAILURE_DETAIL", phase="unheard-of"))
        == _UNKNOWN_COMMAND_REJECTION
    )
    # Every phase the command layer can raise is one this mapping names.
    assert set(COMMAND_REJECTION_PHASES) == set(_COMMAND_REJECTION_REASONS)


def test_apply_rejections_report_which_mistake_rather_than_only_the_phase() -> None:
    """Nine attempts at run 705d115d failed identically at the apply phase.

    "did not apply to the base behavior" covers a step ID the base never had, a patch
    aimed at the wrong step type, and an index past the end of a sequence — and since
    responses are not retained, the trace could not distinguish them. The reason is
    code-authored, so naming it repeats nothing the analyzer wrote.
    """

    reasons = {
        _failure_reason(
            BehaviorCommandError("RAW_FAILURE_DETAIL", phase="apply", reason=reason)
        )
        for reason in _COMMAND_REJECTION_DETAILS
    }

    assert len(reasons) == len(_COMMAND_REJECTION_DETAILS)
    assert _COMMAND_REJECTION_REASONS["apply"] not in reasons
    # Every reason the command layer can raise is one this mapping names, except the
    # placeholder, which deliberately falls through to the phase.
    assert set(COMMAND_REJECTION_REASONS) - {"unclassified"} == set(
        _COMMAND_REJECTION_DETAILS
    )


def test_an_unclassified_rejection_still_falls_back_to_its_phase() -> None:
    """The detail narrows a phase; it must never replace one it cannot name."""

    assert (
        _failure_reason(
            BehaviorCommandError("RAW", phase="apply", reason="unclassified")
        )
        == _COMMAND_REJECTION_REASONS["apply"]
    )
    assert (
        _failure_reason(
            BehaviorCommandError("RAW", phase="canonicalize", reason="unclassified")
        )
        == _COMMAND_REJECTION_REASONS["canonicalize"]
    )
    assert (
        _failure_reason(BehaviorCommandError("RAW", phase="unheard-of"))
        == _UNKNOWN_COMMAND_REJECTION
    )


def test_candidate_prompt_states_the_grounding_rules_the_gate_enforces(tmp_path) -> None:
    """Candidates are discarded for evidence rules the prompt never mentioned.

    ``_validate_candidate_grounding`` drops a candidate before any reconstruction call,
    so a rule the analyzer is judged by but never told about costs the whole comparison:
    every candidate failing leaves the run ``status="failed"``.
    """

    store, provider, analyzer = recorded_analyzer(tmp_path, [valid_analysis_json()])
    try:
        analyzer.identify_candidates(
            analysis_input(), OperationContext(run_id="behavior-llm", actor="test")
        )
        prompt = provider.requests[0].messages[0].content[0].text or ""
        instruction = prompt.split("SCHEMA:", 1)[0]

        # Both revisions must be nameable, or no candidate can cite either side.
        assert BASE_SHA in instruction
        assert HEAD_SHA in instruction
        for classification in ("behavior_added", "behavior_removed", "possibly_behavioral"):
            assert classification in instruction
        # The rule that failed every candidate of run 705d115d: modified candidates owe
        # evidence on both sides, and citing head is not the "after behavior" the
        # neighbouring sentence forbids.
        assert "must cite both revisions" in instruction
        assert "it is not an after behavior" in instruction
    finally:
        store.close()


def test_every_candidate_grounding_rule_is_reachable_from_the_prompt(tmp_path) -> None:
    """Pin the gate's vocabulary to the prompt so a new rule cannot land unannounced."""

    store, provider, analyzer = recorded_analyzer(tmp_path, [valid_analysis_json()])
    try:
        analyzer.identify_candidates(
            analysis_input(), OperationContext(run_id="behavior-llm", actor="test")
        )
        instruction = (provider.requests[0].messages[0].content[0].text or "").split(
            "SCHEMA:", 1
        )[0]
    finally:
        store.close()

    # Derived from the gate rather than restated, so adding a rule there fails here
    # until the prompt teaches it.
    rules = {
        "behavior candidate must have evidence": "must carry evidence",
        "added behavior evidence must reference only the head revision": "cite head evidence only",
        "removed behavior evidence must reference only the base revision": (
            "cite base evidence only"
        ),
        "modified behavior evidence must reference base and head revisions": (
            "must cite both revisions"
        ),
        "evidence path is absent from its revision snapshot": (
            "paths present in the supplied sources"
        ),
    }
    candidate_rules = {
        message
        for message in _SAFE_FAILURE_MESSAGES
        if "behavior step" not in message
        and "head mutation" not in message
        and "line range" not in message
        and "evidence revision is outside" not in message
    }
    assert candidate_rules == set(rules)
    for message, taught in rules.items():
        assert taught in instruction, f"prompt never teaches: {message}"


def test_mutation_prompt_states_which_ids_a_command_may_address(tmp_path) -> None:
    """Every attempt of run 705d115d died here, and the prompt never named the rule.

    The analyzer reached for the one shape the engine cannot express -- insert a decision,
    then target the branches of the decision it just inserted. An inserted step's ID is
    derived from its content when the command applies, so no ID the model writes can name
    it, and draft steps carry no ``id`` field to pin one. Both proposals were rejected as
    ``unknown_decision`` while the instruction said only "preserve existing IDs".
    """

    base = canonicalize_behavior_draft(draft("Existing", BASE_SHA))
    proposal = HeadMutationProposal(
        base_behavior_revision=base.revision,
        commands=(RemoveStepCommand(command_id="drop", step_id=base.body[0].id),),
        summary="Dropped the step.",
        confidence="medium",
    )
    store, provider, analyzer = recorded_analyzer(
        tmp_path, [proposal.model_dump_json(by_alias=True)]
    )
    try:
        analyzer.propose_head_mutation(
            candidate("gate", "behavior_modified"),
            base,
            analysis_input(),
            OperationContext(run_id="behavior-llm", actor="test"),
        )
        instruction = (provider.requests[0].messages[0].content[0].text or "").split(
            "SCHEMA:", 1
        )[0]
    finally:
        store.close()

    assert "Only IDs already present in baseBehavior are addressable" in instruction
    assert "you cannot predict it" in instruction
    # Naming the rule alone leaves the analyzer with no way to express a new gate, so the
    # prompt has to offer both shapes that do apply.
    assert "replace an existing decision branch" in instruction
    assert "branches already populated" in instruction


def test_llm_behavior_analyzer_repairs_once_and_records_each_token_event(tmp_path) -> None:
    store, provider, analyzer = recorded_analyzer(
        tmp_path, ["not json", valid_analysis_json()]
    )
    try:
        result = analyzer.identify_candidates(
            analysis_input(), OperationContext(run_id="behavior-llm", actor="test", step=5)
        )

        assert result.candidates == ()
        assert len(provider.requests) == 2
        events = store.read("behavior-llm")
        token_events = [event for event in events if str(event.type) == EventType.TOKENS_USED]
        turn_events = [event for event in events if str(event.type) == EventType.AGENT_TURN]
        assert len(token_events) == len(turn_events) == 2
        assert sum(event.tokens_in for event in token_events) == 14
    finally:
        store.close()


def test_repair_retains_original_snapshot_and_sanitized_diagnostics(tmp_path) -> None:
    secret_marker = "RAW_PRIVATE_DIAGNOSTIC_MARKER"
    invalid = json.dumps(
        {
            "candidates": [{"key": "broken", secret_marker: "private-value"}],
            "nonBehavioralSummary": [],
            "coverageNotes": [],
        }
    )
    store, provider, analyzer = recorded_analyzer(
        tmp_path, [invalid, valid_analysis_json()]
    )
    try:
        analyzer.identify_candidates(
            analysis_input(), OperationContext(run_id="behavior-llm", actor="test")
        )

        repair = provider.requests[1].messages[0].content[0].text or ""
        assert "ORIGINAL REQUEST" in repair
        assert '"repository": "acme/widget"' in repair
        assert '"baseSources"' in repair and "return 'before'" in repair
        assert "SANITIZED VALIDATION ERRORS" in repair
        assert '"location": "candidates.0.title"' in repair
        assert '"type": "missing"' in repair
        assert '"message": "Field required"' in repair
        diagnostics = repair.split("SANITIZED VALIDATION ERRORS:\n", 1)[1].split(
            "\n\nINVALID RESPONSE", 1
        )[0]
        assert secret_marker not in diagnostics
        assert "private-value" not in diagnostics
    finally:
        store.close()


def test_repair_fails_if_complete_original_prompt_cannot_be_preserved(tmp_path) -> None:
    probe_store, probe_provider, probe_analyzer = recorded_analyzer(
        tmp_path, [valid_analysis_json()]
    )
    try:
        probe_analyzer.identify_candidates(
            analysis_input(), OperationContext(run_id="behavior-llm", actor="test")
        )
        original = probe_provider.requests[0].messages[0].content[0].text or ""
    finally:
        probe_store.close()

    config = PrReviewConfig(max_behavior_prompt_chars=len(original))
    store, provider, analyzer = recorded_analyzer(
        tmp_path, ["invalid"], config=config
    )
    try:
        with pytest.raises(ValueError, match="cannot preserve the complete original"):
            analyzer.identify_candidates(
                analysis_input(), OperationContext(run_id="behavior-llm", actor="test")
            )
        assert len(provider.requests) == 1
    finally:
        store.close()


def test_request_budget_counts_repairs_and_stops_before_provider_call(tmp_path) -> None:
    config = PrReviewConfig(max_behavior_requests=1)
    store, provider, analyzer = recorded_analyzer(
        tmp_path, ["invalid"], config=config
    )
    try:
        with pytest.raises(RuntimeError, match="request budget exhausted"):
            analyzer.identify_candidates(
                analysis_input(), OperationContext(run_id="behavior-llm", actor="test")
            )
        assert len(provider.requests) == analyzer.requests_used == 1
        budget_events = [
            event
            for event in store.read("behavior-llm")
            if event.payload.get("outcome") == "budget_exhausted"
        ]
        assert budget_events[0].payload["budget_reason"] == "request_limit"
    finally:
        store.close()


def test_request_budget_stops_candidate_fanout(tmp_path) -> None:
    candidates = tuple(
        candidate(key, "behavior_added") for key in ("a", "b", "c")
    )
    config = PrReviewConfig(max_behavior_requests=2)
    store, provider, analyzer = recorded_analyzer(
        tmp_path,
        [valid_analysis_json(candidates), valid_draft_json("A")],
        config=config,
    )
    try:
        result = build_behavior_comparison(
            analyzer,
            analysis_input(),
            OperationContext(run_id="behavior-llm", actor="test"),
            max_candidates=8,
        )

        assert result.status == "partial"
        assert [item.title for item in result.behaviors] == ["A"]
        assert len(provider.requests) == analyzer.requests_used == 2
    finally:
        store.close()


def test_output_budget_bounds_requests_and_tracks_actual_usage(tmp_path) -> None:
    # The floor is pinned separately; a toy budget keeps the arithmetic legible here.
    config = PrReviewConfig(
        max_tokens=4, max_behavior_output_tokens=5, min_behavior_turn_tokens=1
    )
    store, provider, analyzer = recorded_analyzer(
        tmp_path,
        ["invalid", valid_analysis_json()],
        config=config,
        output_tokens=(3, 2),
    )
    try:
        analyzer.identify_candidates(
            analysis_input(), OperationContext(run_id="behavior-llm", actor="test")
        )
        assert [request.max_tokens for request in provider.requests] == [4, 2]
        assert analyzer.requests_used == 2
        assert analyzer.output_tokens_used == 5

        with pytest.raises(RuntimeError, match="output token budget exhausted"):
            analyzer.identify_candidates(
                analysis_input(), OperationContext(run_id="behavior-llm", actor="test")
            )
        assert len(provider.requests) == 2
    finally:
        store.close()


def test_provider_usage_over_remaining_output_budget_is_rejected(tmp_path) -> None:
    config = PrReviewConfig(max_behavior_output_tokens=5, min_behavior_turn_tokens=1)
    store, provider, analyzer = recorded_analyzer(
        tmp_path,
        [valid_analysis_json()],
        config=config,
        output_tokens=(6,),
    )
    try:
        with pytest.raises(RuntimeError, match="provider exceeded"):
            analyzer.identify_candidates(
                analysis_input(), OperationContext(run_id="behavior-llm", actor="test")
            )
        assert provider.requests[0].max_tokens == 5
        assert analyzer.output_tokens_used == 6
    finally:
        store.close()


def test_llm_behavior_analyzer_fails_after_second_invalid_response(tmp_path) -> None:
    store, provider, analyzer = recorded_analyzer(tmp_path, ["bad", "still bad"])
    try:
        with pytest.raises(RuntimeError, match="failed after one repair"):
            analyzer.identify_candidates(
                analysis_input(), OperationContext(run_id="behavior-llm", actor="test")
            )
        assert len(provider.requests) == 2
    finally:
        store.close()


def test_llm_behavior_analyzer_events_never_contain_prompt_source_or_output(tmp_path) -> None:
    marker = "RAW_PRIVATE_MARKER_DO_NOT_EVENT"
    store, _provider, analyzer = recorded_analyzer(
        tmp_path,
        [f"invalid {marker}", valid_analysis_json()],
    )
    input = analysis_input().model_copy(
        update={"head_sources": {"src/service.py": f"value = '{marker}'\n"}}
    )
    try:
        analyzer.identify_candidates(
            input, OperationContext(run_id="behavior-llm", actor="test")
        )
        serialized = json.dumps(
            [event.model_dump(mode="json") for event in store.read("behavior-llm")]
        )
        assert marker not in serialized
    finally:
        store.close()


def test_behavior_config_limits_are_positive_and_bounded() -> None:
    defaults = PrReviewConfig()
    assert defaults.max_behavior_requests == 20
    assert defaults.max_behavior_output_tokens == 65_536

    with pytest.raises(ValueError):
        PrReviewConfig(max_behavior_candidates=0)
    with pytest.raises(ValueError):
        PrReviewConfig(max_behavior_candidates=65)
    with pytest.raises(ValueError):
        PrReviewConfig(max_behavior_requests=0)
    with pytest.raises(ValueError):
        PrReviewConfig(max_behavior_requests=129)
    with pytest.raises(ValueError):
        PrReviewConfig(max_behavior_output_tokens=0)
    with pytest.raises(ValueError):
        PrReviewConfig(max_behavior_output_tokens=16_384_001)
    with pytest.raises(ValueError):
        PrReviewConfig(max_behavior_prompt_chars=0)
    with pytest.raises(ValueError):
        PrReviewConfig(max_source_files=501)


def bulky_analysis_input() -> BehaviorAnalysisInput:
    """Evidence whose raw size dwarfs the default prompt budget several times over."""

    filler = "".join(f"# padding line {index}\n" for index in range(6_000))
    return BehaviorAnalysisInput(
        repository="acme/widget",
        base_sha=BASE_SHA,
        head_sha=HEAD_SHA,
        diff=PRDiff(
            text=f"diff --git a/src/service.py b/src/service.py\n{filler}",
            files=(ChangedFile(path="src/service.py"),),
        ),
        base_sources={"src/service.py": filler, "src/small.py": "x = 1\n"},
        head_sources={"src/service.py": f"{filler}extra\n", "src/small.py": "x = 2\n"},
    )


def test_oversized_material_is_truncated_rather_than_rejected(tmp_path) -> None:
    store, provider, analyzer = recorded_analyzer(tmp_path, [valid_analysis_json()])
    try:
        result = analyzer.identify_candidates(
            bulky_analysis_input(), OperationContext(run_id="behavior-llm", actor="test")
        )

        assert len(provider.requests) == 1
        prompt = provider.requests[0].messages[0].content[0].text or ""
        assert len(prompt) <= 120_000
        assert any("Evidence truncated" in note for note in result.coverage_notes)
    finally:
        store.close()


def test_truncation_spends_the_budget_on_the_large_documents(tmp_path) -> None:
    store, provider, analyzer = recorded_analyzer(tmp_path, [valid_analysis_json()])
    try:
        analyzer.identify_candidates(
            bulky_analysis_input(), OperationContext(run_id="behavior-llm", actor="test")
        )
        prompt = provider.requests[0].messages[0].content[0].text or ""

        # Small sources survive intact; only the oversized ones lose their middle.
        assert "x = 1" in prompt
        assert "x = 2" in prompt
        assert "truncated to fit the behavior analysis prompt budget" in prompt
        # Structure is preserved, so the model still sees every path it may cite.
        assert "src/small.py" in prompt
        assert "src/service.py" in prompt
    finally:
        store.close()


def test_truncation_is_recorded_for_transparency(tmp_path) -> None:
    store, _provider, analyzer = recorded_analyzer(tmp_path, [valid_analysis_json()])
    try:
        analyzer.identify_candidates(
            bulky_analysis_input(), OperationContext(run_id="behavior-llm", actor="test")
        )
        outcomes = [
            event.payload.get("outcome")
            for event in store.read("behavior-llm")
            if event.payload.get("component") == "behavior_analyzer"
        ]
        assert "material_truncated" in outcomes
    finally:
        store.close()


def test_material_that_cannot_be_shrunk_still_reports_the_budget(tmp_path) -> None:
    config = PrReviewConfig(model="fixture", max_behavior_prompt_chars=1)
    store, provider, analyzer = recorded_analyzer(
        tmp_path, [valid_analysis_json()], config=config
    )
    try:
        with pytest.raises(BehaviorPromptBudgetError):
            analyzer.identify_candidates(
                analysis_input(), OperationContext(run_id="behavior-llm", actor="test")
            )
        assert provider.requests == []
    finally:
        store.close()


class _BudgetRefusingAnalyzer:
    """Fails identification the way an oversized prompt does, with leaky detail."""

    def identify_candidates(self, input, context):
        del input, context
        raise BehaviorPromptBudgetError("prompt exceeds limit RAW_FAILURE_DETAIL")

    def build_behavior(self, *args, **kwargs):
        raise AssertionError("identification failed; no draft should be requested")

    def propose_head_mutation(self, *args, **kwargs):
        raise AssertionError("identification failed; no mutation should be proposed")


def test_identification_failure_names_the_cause_without_leaking_it() -> None:
    result = build_behavior_comparison(
        _BudgetRefusingAnalyzer(),
        analysis_input(),
        OperationContext(run_id="behavior-test", actor="test", step=5),
        8,
    )

    assert result.status == "failed"
    assert result.behaviors == ()
    note = result.coverage_notes[0]
    assert "Behavior candidate identification failed" in note
    assert "prompt exceeded the configured character budget" in note
    assert "RAW_FAILURE_DETAIL" not in json.dumps(result.model_dump(mode="json"))
