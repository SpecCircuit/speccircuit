"""Deterministic product-owned behavior comparison coordination."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field

from pydantic import JsonValue, ValidationError

from speccircuit_core.behavior import (
    DRAKON_TEXT_FORMAT_VERSION,
    BehaviorCommand,
    BehaviorCommandError,
    BehaviorComparison,
    BehaviorComparisonItem,
    BehaviorComparisonSummary,
    BehaviorDraft,
    BehaviorModel,
    BehaviorStep,
    CommandApplicationResult,
    DecisionStep,
    LoopStep,
    SourceRef,
    apply_behavior_commands,
    canonicalize_behavior_draft,
    compute_comparison_content_sha,
    create_behavior_comparison_item,
)
from speccircuit_core.models import OperationContext, PRDiff
from speccircuit_verification.provenance import (
    BehaviorChangeProvenance,
    build_behavior_change_provenance,
)

from .behavior_analysis import (
    BehaviorAnalysisInput,
    BehaviorAnalyzer,
    BehaviorBudgetExhaustedError,
    BehaviorImpactAnalysis,
    BehaviorImpactCandidate,
    BehaviorPromptBudgetError,
    BehaviorProviderUnavailableError,
    BehaviorSeed,
    BehaviorTurnTruncatedError,
    HeadMutationProposal,
    SeedingBehaviorAnalyzer,
)

_MAX_CANDIDATES = 64
_MAX_COVERAGE_NOTES = 100
_COMMAND_EVIDENCE_NOTE = (
    "Command-level evidence is represented by validated head model sourceRefs; "
    "richer command-to-diff provenance is deferred."
)


# Grounding failures raised by this module carry fixed, code-authored text with no
# interpolated repository data, so they are safe to repeat back to a reviewer.
_SAFE_FAILURE_MESSAGES = frozenset(
    {
        "added behavior evidence must reference only the head revision",
        "behavior candidate must have evidence",
        "behavior step evidence references the wrong comparison side",
        "evidence line range is outside the revision snapshot",
        "evidence path is absent from its revision snapshot",
        "evidence revision is outside the comparison",
        "every material behavior step must have a sourceRef",
        "head mutation proposal has the wrong base revision",
        "modified behavior evidence must reference base and head revisions",
        "removed behavior evidence must reference only the base revision",
    }
)


# A rejected command transaction reports which phase refused it. The phases are a
# fixed vocabulary, unlike the exception message, which interpolates the cause.
_COMMAND_REJECTION_REASONS: dict[str, str] = {
    "base_model": "the behavior the mutation builds on was not a valid model",
    "commands": "the proposed mutation commands did not satisfy the command schema",
    "precondition": "the proposed mutation targeted a different base revision",
    "apply": "a proposed mutation command did not apply to the base behavior",
    "canonicalize": "the mutated behavior was not a valid model",
}
_UNKNOWN_COMMAND_REJECTION = "the proposed behavior mutation was rejected"


# Five different mistakes reach the apply phase under one label, so a run that fails
# every attempt cannot say whether the analyzer invented a step ID, patched the wrong
# step type, or counted past the end of a sequence. These reasons are a fixed
# vocabulary raised by code, holding no interpolated model content.
_COMMAND_REJECTION_DETAILS: dict[str, str] = {
    "unknown_step": "a proposed mutation command targeted a step the base behavior does not have",
    "unknown_decision": (
        "a proposed mutation command targeted a decision the base behavior does not have"
    ),
    "unknown_loop": "a proposed mutation command targeted a loop the base behavior does not have",
    "index_out_of_range": "a proposed mutation command placed a step outside its target sequence",
    "step_type_mismatch": "a proposed mutation command patched a step as the wrong step type",
}


def _failure_reason(error: Exception) -> str:
    """Name why a stage failed without repeating anything derived from the input.

    Discarding the exception entirely left every failure indistinguishable: a
    prompt rejected for size read exactly like a provider outage. The cause is
    reported as a curated label, never as raw exception text, because an arbitrary
    message may quote the diff, a source file, or a prompt.
    """

    if isinstance(error, BehaviorPromptBudgetError):
        return "the analysis prompt exceeded the configured character budget"
    if isinstance(error, BehaviorBudgetExhaustedError):
        return "the analyzer request or output-token budget was exhausted"
    if isinstance(error, BehaviorProviderUnavailableError):
        return "the analyzer could not reach the model provider, after retrying"
    if isinstance(error, BehaviorTurnTruncatedError):
        return "the analyzer response stopped at its output token ceiling"
    # Checked before ValidationError and the ValueError message lookup below: this is
    # a ValueError whose text interpolates the cause, so neither of those would name it.
    if isinstance(error, BehaviorCommandError):
        detail = _COMMAND_REJECTION_DETAILS.get(getattr(error, "reason", ""))
        if detail is not None:
            return detail
        return _COMMAND_REJECTION_REASONS.get(
            getattr(error, "phase", ""), _UNKNOWN_COMMAND_REJECTION
        )
    if isinstance(error, ValidationError):
        return "the analyzer response did not satisfy the behavior schema"
    message = str(error)
    if message in _SAFE_FAILURE_MESSAGES:
        return message
    return "the analyzer call did not complete"


def _stable_id(prefix: str, value: object) -> str:
    canonical = json.dumps(
        value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"{prefix}_{digest[:24]}"


def _comparison_id_for(repository: str, base_sha: str, head_sha: str) -> str:
    return _stable_id(
        "comparison",
        {"repository": repository, "baseSha": base_sha, "headSha": head_sha},
    )


def _comparison_id(input: BehaviorAnalysisInput) -> str:
    return _comparison_id_for(input.repository, input.base_sha, input.head_sha)


def _item_id(comparison_id: str, candidate: BehaviorImpactCandidate) -> str:
    return _stable_id(
        "impact",
        {
            "comparisonId": comparison_id,
            "candidateKey": candidate.key,
            "classification": candidate.classification,
        },
    )


def _summary(items: tuple[BehaviorComparisonItem, ...]) -> BehaviorComparisonSummary:
    return BehaviorComparisonSummary(
        modified_behaviors=sum(item.classification == "behavior_modified" for item in items),
        added_behaviors=sum(item.classification == "behavior_added" for item in items),
        removed_behaviors=sum(item.classification == "behavior_removed" for item in items),
        uncertain_behaviors=sum(item.classification == "possibly_behavioral" for item in items),
    )


def _bounded_notes(notes: list[str]) -> tuple[str, ...]:
    if len(notes) <= _MAX_COVERAGE_NOTES:
        return tuple(notes)
    omitted = len(notes) - (_MAX_COVERAGE_NOTES - 1)
    return tuple(notes[: _MAX_COVERAGE_NOTES - 1] + [f"{omitted} coverage notes omitted."])


def _aggregate(
    input: BehaviorAnalysisInput,
    comparison_id: str,
    *,
    status: str,
    items: tuple[BehaviorComparisonItem, ...] = (),
    non_behavioral_summary: tuple[str, ...] = (),
    coverage_notes: tuple[str, ...] = (),
) -> BehaviorComparison:
    return BehaviorComparison(
        id=comparison_id,
        repository=input.repository,
        base_sha=input.base_sha,
        head_sha=input.head_sha,
        status=status,
        summary=_summary(items),
        behaviors=items,
        non_behavioral_summary=non_behavioral_summary,
        coverage_notes=coverage_notes,
    )


def _model_steps(model: BehaviorModel) -> tuple[BehaviorStep, ...]:
    steps: list[BehaviorStep] = []

    def visit(current_steps: tuple[BehaviorStep, ...]) -> None:
        for step in current_steps:
            steps.append(step)
            if isinstance(step, DecisionStep):
                visit(step.yes)
                visit(step.no)
            elif isinstance(step, LoopStep):
                visit(step.body)

    visit(model.body)
    return tuple(steps)


def _validate_source_refs(
    input: BehaviorAnalysisInput, references: tuple[SourceRef, ...]
) -> None:
    source_by_revision = {
        input.base_sha: input.base_sources,
        input.head_sha: input.head_sources,
    }
    for reference in references:
        sources = source_by_revision.get(reference.revision)
        if sources is None:
            raise ValueError("evidence revision is outside the comparison")
        source = sources.get(reference.repo_relative_path)
        if source is None:
            raise ValueError("evidence path is absent from its revision snapshot")
        if reference.start_line is not None:
            line_count = len(source.splitlines())
            if reference.start_line > line_count or (
                reference.end_line is not None and reference.end_line > line_count
            ):
                raise ValueError("evidence line range is outside the revision snapshot")


def _validate_candidate_grounding(
    input: BehaviorAnalysisInput, candidate: BehaviorImpactCandidate
) -> None:
    references = candidate.evidence
    if not references:
        raise ValueError("behavior candidate must have evidence")
    revisions = {reference.revision for reference in references}
    if candidate.classification == "behavior_added":
        if revisions != {input.head_sha}:
            raise ValueError("added behavior evidence must reference only the head revision")
    elif candidate.classification == "behavior_removed":
        if revisions != {input.base_sha}:
            raise ValueError("removed behavior evidence must reference only the base revision")
    elif not {input.base_sha, input.head_sha}.issubset(revisions):
        raise ValueError("modified behavior evidence must reference base and head revisions")
    _validate_source_refs(input, references)


def _validate_model_grounding(
    input: BehaviorAnalysisInput, model: BehaviorModel | None, revision: str
) -> None:
    if model is None:
        return
    references: list[SourceRef] = []
    for step in _model_steps(model):
        step_references = step.source_refs
        if not step_references:
            raise ValueError("every material behavior step must have a sourceRef")
        if any(reference.revision != revision for reference in step_references):
            raise ValueError("behavior step evidence references the wrong comparison side")
        references.extend(step_references)
    _validate_source_refs(input, tuple(references))


def _validate_item(
    input: BehaviorAnalysisInput,
    comparison_id: str,
    item: BehaviorComparisonItem,
) -> BehaviorComparisonItem:
    _validate_model_grounding(input, item.before, input.base_sha)
    _validate_model_grounding(input, item.after, input.head_sha)
    validated = _aggregate(
        input,
        comparison_id,
        status="complete",
        items=(item,),
    )
    return validated.behaviors[0]


@dataclass(frozen=True, slots=True)
class _AppliedCommands:
    """The command transaction an item was built from; discarded by the v1 comparison."""

    commands: tuple[BehaviorCommand, ...]
    result: CommandApplicationResult


@dataclass(frozen=True, slots=True)
class BehaviorComparisonResult:
    """A comparison plus the separate per-item change provenance it was derived from.

    ``comparison`` is byte-identical to what ``build_behavior_comparison`` returns; the
    provenance is an additional artifact and never enters comparison hashing.
    """

    comparison: BehaviorComparison
    provenance: tuple[BehaviorChangeProvenance, ...]
    # Identity seeding per item (``seeded | unseeded | seeding_failed``); empty when the
    # run had no promoted behaviors to seed from.
    seeding: Mapping[str, str] = field(default_factory=dict)


def _build_item(
    analyzer: BehaviorAnalyzer,
    candidate: BehaviorImpactCandidate,
    input: BehaviorAnalysisInput,
    context: OperationContext,
    comparison_id: str,
) -> BehaviorComparisonItem:
    return _build_item_with_commands(analyzer, candidate, input, context, comparison_id)[0]


def _seeded_base(
    analyzer: BehaviorAnalyzer,
    candidate: BehaviorImpactCandidate,
    seed: BehaviorModel,
    input: BehaviorAnalysisInput,
    context: OperationContext,
) -> BehaviorModel:
    if not isinstance(analyzer, SeedingBehaviorAnalyzer):
        raise ValueError("analyzer cannot express the base against a promoted seed")
    proposal = HeadMutationProposal.model_validate(
        analyzer.propose_seeded_base(candidate, seed, input, context)
    )
    if proposal.base_behavior_revision != seed.revision:
        raise ValueError("seeded base proposal has the wrong base revision")
    return apply_behavior_commands(
        seed, proposal.commands, expected_revision=seed.revision
    ).model


def _build_item_with_commands(
    analyzer: BehaviorAnalyzer,
    candidate: BehaviorImpactCandidate,
    input: BehaviorAnalysisInput,
    context: OperationContext,
    comparison_id: str,
    seed: BehaviorModel | None = None,
) -> tuple[BehaviorComparisonItem, _AppliedCommands | None]:
    _validate_candidate_grounding(input, candidate)
    applied_commands: _AppliedCommands | None = None
    before: BehaviorModel | None
    after: BehaviorModel | None
    summary = candidate.rationale
    assumptions: tuple[str, ...]
    unresolved_questions: tuple[str, ...]
    confidence = candidate.confidence

    if candidate.classification == "behavior_added":
        draft = analyzer.build_behavior(candidate, input, "head", context)
        after = canonicalize_behavior_draft(BehaviorDraft.model_validate(draft))
        before = None
        assumptions = after.assumptions
        unresolved_questions = after.unresolved_questions
    elif candidate.classification == "behavior_removed":
        if seed is not None:
            before = _seeded_base(analyzer, candidate, seed, input, context)
        else:
            draft = analyzer.build_behavior(candidate, input, "base", context)
            before = canonicalize_behavior_draft(BehaviorDraft.model_validate(draft))
        after = None
        assumptions = before.assumptions
        unresolved_questions = before.unresolved_questions
    else:
        if seed is not None:
            before = _seeded_base(analyzer, candidate, seed, input, context)
        else:
            draft = analyzer.build_behavior(candidate, input, "base", context)
            before = canonicalize_behavior_draft(BehaviorDraft.model_validate(draft))
        proposal = HeadMutationProposal.model_validate(
            analyzer.propose_head_mutation(candidate, before, input, context)
        )
        if proposal.base_behavior_revision != before.revision:
            raise ValueError("head mutation proposal has the wrong base revision")
        applied = apply_behavior_commands(
            before,
            proposal.commands,
            expected_revision=proposal.base_behavior_revision,
        )
        after = applied.model
        applied_commands = _AppliedCommands(commands=proposal.commands, result=applied)
        summary = proposal.summary
        assumptions = proposal.assumptions
        unresolved_questions = proposal.unresolved_questions
        confidence = proposal.confidence

    coverage_notes = candidate.coverage_notes
    if candidate.classification in {"behavior_modified", "possibly_behavioral"}:
        coverage_notes = (*coverage_notes, _COMMAND_EVIDENCE_NOTE)
    item = create_behavior_comparison_item(
        id=_item_id(comparison_id, candidate),
        title=candidate.title,
        classification=candidate.classification,
        confidence=confidence,
        before=before,
        after=after,
        summary=summary,
        assumptions=assumptions,
        unresolved_questions=unresolved_questions,
        coverage_notes=coverage_notes,
    )
    return _validate_item(input, comparison_id, item), applied_commands


def build_failed_behavior_comparison(
    repository: str,
    base_sha: str,
    head_sha: str,
    coverage_note: str,
) -> BehaviorComparison:
    """Return a stable visible failure when bounded analysis input cannot be built."""

    return BehaviorComparison(
        id=_comparison_id_for(repository, base_sha, head_sha),
        repository=repository,
        base_sha=base_sha,
        head_sha=head_sha,
        status="failed",
        summary=_summary(()),
        behaviors=(),
        coverage_notes=(coverage_note,),
    )


def comparison_output(comparison: BehaviorComparison) -> dict[str, JsonValue]:
    """Return the event-safe, content-addressed summary shared by review flows."""

    return {
        "comparison_id": comparison.id,
        "content_sha": compute_comparison_content_sha(comparison),
        "base_sha": comparison.base_sha,
        "head_sha": comparison.head_sha,
        "status": comparison.status,
        "item_count": len(comparison.behaviors),
        "counts": comparison.summary.model_dump(mode="json"),
        "schema_version": comparison.schema_version,
        "format": DRAKON_TEXT_FORMAT_VERSION,
    }


def build_behavior_comparison_from_snapshots(
    analyzer: BehaviorAnalyzer,
    *,
    repository: str,
    base_sha: str,
    head_sha: str,
    diff: PRDiff,
    base_sources: Mapping[str, str],
    head_sources: Mapping[str, str],
    context: OperationContext,
    max_candidates: int,
) -> BehaviorComparison:
    """Validate immutable snapshots and run the shared staged behavior pipeline."""

    return build_behavior_comparison_from_snapshots_with_provenance(
        analyzer,
        repository=repository,
        base_sha=base_sha,
        head_sha=head_sha,
        diff=diff,
        base_sources=base_sources,
        head_sources=head_sources,
        context=context,
        max_candidates=max_candidates,
    ).comparison


def build_behavior_comparison_from_snapshots_with_provenance(
    analyzer: BehaviorAnalyzer,
    *,
    repository: str,
    base_sha: str,
    head_sha: str,
    diff: PRDiff,
    base_sources: Mapping[str, str],
    head_sources: Mapping[str, str],
    context: OperationContext,
    max_candidates: int,
    seeds: tuple[BehaviorSeed, ...] = (),
) -> BehaviorComparisonResult:
    """Snapshot variant of ``build_behavior_comparison_with_provenance``."""

    try:
        analysis_input = BehaviorAnalysisInput(
            repository=repository,
            base_sha=base_sha,
            head_sha=head_sha,
            diff=diff,
            base_sources=dict(base_sources),
            head_sources=dict(head_sources),
        )
    except ValueError:
        return BehaviorComparisonResult(
            comparison=build_failed_behavior_comparison(
                repository,
                base_sha,
                head_sha,
                "Behavior analysis input exceeded supported limits.",
            ),
            provenance=(),
        )
    return build_behavior_comparison_with_provenance(
        analyzer, analysis_input, context, max_candidates, seeds=seeds
    )


def build_behavior_comparison(
    analyzer: BehaviorAnalyzer,
    input: BehaviorAnalysisInput,
    context: OperationContext,
    max_candidates: int,
) -> BehaviorComparison:
    """Run bounded stages and return one validated comparison without persisting sub-results."""

    return build_behavior_comparison_with_provenance(
        analyzer, input, context, max_candidates
    ).comparison


def _provenance_for(
    comparison: BehaviorComparison,
    applied: Mapping[str, _AppliedCommands | None],
) -> tuple[BehaviorChangeProvenance, ...]:
    content_sha = compute_comparison_content_sha(comparison)
    records: list[BehaviorChangeProvenance] = []
    for item in comparison.behaviors:
        commands = applied.get(item.id)
        records.append(
            build_behavior_change_provenance(
                item,
                comparison_id=comparison.id,
                comparison_content_sha=content_sha,
                commands=() if commands is None else commands.commands,
                result=None if commands is None else commands.result,
            )
        )
    return tuple(records)


_WORD = re.compile(r"[a-z0-9]+")


def _title_tokens(title: str) -> frozenset[str]:
    return frozenset(_WORD.findall(unicodedata.normalize("NFKD", title).casefold()))


def _seed_paths(model: BehaviorModel) -> frozenset[str]:
    return frozenset(
        reference.repo_relative_path
        for step in _model_steps(model)
        for reference in step.source_refs
    )


def match_seed(
    candidate: BehaviorImpactCandidate, seeds: tuple[BehaviorSeed, ...]
) -> BehaviorSeed | None:
    """Deterministically pick the one promoted seed a candidate describes, if unambiguous.

    A seed qualifies when the titles share most words, or when the candidate's evidence
    paths overlap the seed's and the titles share any word. Ties choose nothing: an
    unseeded analysis followed by reconciliation is always safe, a wrong seed is not.
    """

    if candidate.classification == "behavior_added":
        return None
    title = _title_tokens(candidate.title)
    paths = frozenset(reference.repo_relative_path for reference in candidate.evidence)
    scored: list[tuple[float, str, BehaviorSeed]] = []
    for seed in seeds:
        seed_title = _title_tokens(seed.model.title)
        union = title | seed_title
        title_score = len(title & seed_title) / len(union) if union else 0.0
        seed_paths = _seed_paths(seed.model)
        path_union = paths | seed_paths
        path_score = len(paths & seed_paths) / len(path_union) if path_union else 0.0
        if title_score >= 0.5 or (path_score > 0 and title_score > 0):
            scored.append((title_score + path_score, seed.project_behavior_id, seed))
    if not scored:
        return None
    scored.sort(key=lambda entry: (-entry[0], entry[1]))
    if len(scored) > 1 and scored[0][0] == scored[1][0]:
        return None
    return scored[0][2]


def build_behavior_comparison_with_provenance(
    analyzer: BehaviorAnalyzer,
    input: BehaviorAnalysisInput,
    context: OperationContext,
    max_candidates: int,
    *,
    seeds: tuple[BehaviorSeed, ...] = (),
) -> BehaviorComparisonResult:
    """Run the pipeline and also return separate per-item change provenance.

    The comparison is exactly what ``build_behavior_comparison`` returns. The provenance
    preserves the command IDs, command evidence, conservatively grounded semantic targets,
    and ``replacement_used`` that the v1 comparison artifact deliberately omits.
    """

    if not 1 <= max_candidates <= _MAX_CANDIDATES:
        raise ValueError(f"max_candidates must be between 1 and {_MAX_CANDIDATES}")
    comparison_id = _comparison_id(input)
    if not input.diff.files:
        comparison = _aggregate(
            input,
            comparison_id,
            status="complete",
            non_behavioral_summary=("No reviewable source changes were detected.",),
        )
        return BehaviorComparisonResult(comparison=comparison, provenance=())
    try:
        analysis = BehaviorImpactAnalysis.model_validate(
            analyzer.identify_candidates(input, context)
        )
    except Exception as error:
        comparison = _aggregate(
            input,
            comparison_id,
            status="failed",
            coverage_notes=(
                f"Behavior candidate identification failed: {_failure_reason(error)}.",
            ),
        )
        return BehaviorComparisonResult(comparison=comparison, provenance=())

    ordered = tuple(
        sorted(
            analysis.candidates,
            key=lambda candidate: (candidate.key, candidate.classification, candidate.title),
        )
    )
    selected = ordered[:max_candidates]
    coverage_notes = list(analysis.coverage_notes)
    capped = len(selected) < len(ordered)
    if capped:
        coverage_notes.append(
            f"Candidate limit applied: analyzed {len(selected)} of {len(ordered)} candidates."
        )

    if not ordered:
        comparison = _aggregate(
            input,
            comparison_id,
            status="complete",
            non_behavioral_summary=analysis.non_behavioral_summary,
            coverage_notes=_bounded_notes(coverage_notes),
        )
        return BehaviorComparisonResult(comparison=comparison, provenance=())

    items: list[BehaviorComparisonItem] = []
    applied: dict[str, _AppliedCommands | None] = {}
    seeding: dict[str, str] = {}
    used_seeds: set[str] = set()
    failures = 0
    for candidate in selected:
        try:
            seed = None if not seeds else match_seed(
                candidate,
                tuple(s for s in seeds if s.project_behavior_id not in used_seeds),
            )
            status = "unseeded"
            item_and_commands = None
            if seed is not None:
                used_seeds.add(seed.project_behavior_id)
                try:
                    item_and_commands = _build_item_with_commands(
                        analyzer, candidate, input, context, comparison_id, seed.model
                    )
                    status = "seeded"
                except Exception:
                    # Seeding failure falls back to fresh analysis plus reconciliation,
                    # never to silent replacement of the promoted behavior.
                    status = "seeding_failed"
            if item_and_commands is None:
                item_and_commands = _build_item_with_commands(
                    analyzer, candidate, input, context, comparison_id
                )
            item, commands = item_and_commands
            items.append(item)
            applied[item.id] = commands
            if seeds:
                seeding[item.id] = status
        except Exception as error:
            failures += 1
            coverage_notes.append(
                f"Candidate {candidate.key!r} failed during behavior reconstruction: "
                f"{_failure_reason(error)}."
            )

    stable_items = tuple(items)
    if not stable_items:
        status = "failed"
    elif failures or capped:
        status = "partial"
    else:
        status = "complete"
    comparison = _aggregate(
        input,
        comparison_id,
        status=status,
        items=stable_items,
        non_behavioral_summary=analysis.non_behavioral_summary,
        coverage_notes=_bounded_notes(coverage_notes),
    )
    return BehaviorComparisonResult(
        comparison=comparison,
        provenance=_provenance_for(comparison, applied),
        seeding=dict(sorted(seeding.items())),
    )


__all__ = [
    "BehaviorComparisonResult",
    "match_seed",
    "build_behavior_comparison",
    "build_behavior_comparison_from_snapshots",
    "build_behavior_comparison_from_snapshots_with_provenance",
    "build_behavior_comparison_with_provenance",
    "build_failed_behavior_comparison",
    "comparison_output",
]
