"""Behavior-impact analysis contracts and bounded LLM implementation."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Annotated, Literal, Protocol, runtime_checkable

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel

from speccircuit_core.behavior import (
    BehaviorClassification,
    BehaviorCommand,
    BehaviorDraft,
    BehaviorModel,
    Confidence,
    SourceRef,
)
from speccircuit_core.cost_meter import CostMeter
from speccircuit_core.events import EventType, Recorder
from speccircuit_core.models import (
    LLMContent,
    LLMMessage,
    LLMRequest,
    LLMTurn,
    OperationContext,
    PRDiff,
)
from speccircuit_core.ports import LlmProvider, TransientProviderError

from .config import PrReviewConfig

_MAX_ANALYSIS_CANDIDATES = 64
_MAX_SOURCE_FILES = 500
_MAX_SOURCE_CHARS = 500_000
_MAX_SOURCE_MAP_CHARS = 5_000_000
_JSON_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.IGNORECASE | re.DOTALL)
_MAX_VALIDATION_ERRORS = 12
_MAX_VALIDATION_MESSAGE_CHARS = 200
_MAX_ANALYSIS_NOTES = 100
# Re-fitting is iterative because JSON escaping inflates raw evidence by an amount
# that cannot be predicted before the material is serialized.
_MATERIAL_FIT_ATTEMPTS = 4
_MATERIAL_FIT_SLACK = 512
_TRUNCATION_MARKER = "\n[... truncated to fit the behavior analysis prompt budget ...]\n"

Identifier = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"),
]
Label = Annotated[str, StringConstraints(min_length=1, max_length=500)]
Text = Annotated[str, StringConstraints(min_length=1, max_length=4_000)]
GitObjectId = Annotated[
    str,
    StringConstraints(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$"),
]


class BehaviorPromptBudgetError(ValueError):
    """Stage material could not be reduced to the configured prompt budget.

    Named separately so a coordinator can report *why* a comparison failed without
    reading -- and thereby risking the leak of -- the underlying message.
    """


class BehaviorBudgetExhaustedError(RuntimeError):
    """The analyzer spent its request or output-token allowance for the run."""


class BehaviorProviderUnavailableError(RuntimeError):
    """Every retry of one stage request met a transient provider failure."""


class BehaviorTurnTruncatedError(RuntimeError):
    """A stage response stopped at its token ceiling before completing a body.

    Distinct from an exhausted budget: the allowance was spent, but on one turn the
    provider could not finish within, so the text is a fragment or empty rather than
    a rejected request.
    """


class StrictModel(BaseModel):
    """Frozen, extra-forbidding model with camelCase wire aliases."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        allow_inf_nan=False,
        extra="forbid",
        frozen=True,
        populate_by_name=True,
        revalidate_instances="always",
    )


class BehaviorImpactCandidate(StrictModel):
    """One bounded candidate for product-owned behavior reconstruction."""

    key: Identifier
    title: Label
    classification: BehaviorClassification
    rationale: Text
    confidence: Confidence
    evidence: tuple[SourceRef, ...] = Field(default_factory=tuple, max_length=100)
    relevant_symbols: tuple[Label, ...] = Field(default_factory=tuple, max_length=100)
    coverage_notes: tuple[Text, ...] = Field(default_factory=tuple, max_length=100)


class BehaviorImpactAnalysis(StrictModel):
    """Candidate-identification result for one immutable revision comparison."""

    candidates: tuple[BehaviorImpactCandidate, ...] = Field(
        default_factory=tuple, max_length=_MAX_ANALYSIS_CANDIDATES
    )
    non_behavioral_summary: tuple[Text, ...] = Field(default_factory=tuple, max_length=100)
    coverage_notes: tuple[Text, ...] = Field(default_factory=tuple, max_length=100)

    @model_validator(mode="after")
    def validate_candidate_keys(self) -> BehaviorImpactAnalysis:
        keys = [candidate.key for candidate in self.candidates]
        if len(keys) != len(set(keys)):
            raise ValueError("candidate keys must be unique")
        return self


class HeadMutationProposal(StrictModel):
    """Analyzer-authored transaction proposal against an exact base behavior revision."""

    base_behavior_revision: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    commands: tuple[BehaviorCommand, ...]
    summary: Text
    assumptions: tuple[Text, ...] = Field(default_factory=tuple, max_length=100)
    unresolved_questions: tuple[Text, ...] = Field(default_factory=tuple, max_length=100)
    confidence: Confidence


def _normalized_source_map(value: object) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise ValueError("source map must be an object")
    if len(value) > _MAX_SOURCE_FILES:
        raise ValueError(f"source map cannot contain more than {_MAX_SOURCE_FILES} files")
    result: dict[str, str] = {}
    total_chars = 0
    for raw_path, source in value.items():
        if not isinstance(raw_path, str) or not isinstance(source, str):
            raise ValueError("source map paths and contents must be strings")
        if "\\" in raw_path or raw_path.startswith("/") or re.match(r"^[A-Za-z]:", raw_path):
            raise ValueError("source path must be repository-relative POSIX")
        path = PurePosixPath(raw_path)
        if raw_path in {"", ".", ".."} or any(
            part in {"", ".", ".."} for part in path.parts
        ):
            raise ValueError("source path must not contain empty, dot, or parent segments")
        normalized = str(path)
        if normalized != raw_path:
            raise ValueError("source path must already be normalized")
        if len(source) > _MAX_SOURCE_CHARS:
            raise ValueError("individual source exceeds the character limit")
        total_chars += len(source)
        if total_chars > _MAX_SOURCE_MAP_CHARS:
            raise ValueError("source map exceeds the aggregate character limit")
        result[normalized] = source
    return dict(sorted(result.items()))


class BehaviorAnalysisInput(StrictModel):
    """Immutable, bounded snapshots supplied to every behavior-analysis stage."""

    repository: Label
    base_sha: GitObjectId
    head_sha: GitObjectId
    diff: PRDiff
    base_sources: dict[str, str]
    head_sources: dict[str, str]

    @field_validator("base_sources", "head_sources", mode="before")
    @classmethod
    def validate_source_map(cls, value: object) -> dict[str, str]:
        return _normalized_source_map(value)

    @model_validator(mode="after")
    def validate_revisions(self) -> BehaviorAnalysisInput:
        if self.base_sha == self.head_sha:
            raise ValueError("baseSha and headSha must be distinct")
        return self


@runtime_checkable
class BehaviorAnalyzer(Protocol):
    """Analyzer capability; canonical state remains owned by the coordinator and core."""

    def identify_candidates(
        self, input: BehaviorAnalysisInput, context: OperationContext
    ) -> BehaviorImpactAnalysis: ...

    def build_behavior(
        self,
        candidate: BehaviorImpactCandidate,
        input: BehaviorAnalysisInput,
        side: Literal["base", "head"],
        context: OperationContext,
    ) -> BehaviorDraft: ...

    def propose_head_mutation(
        self,
        candidate: BehaviorImpactCandidate,
        base_model: BehaviorModel,
        input: BehaviorAnalysisInput,
        context: OperationContext,
    ) -> HeadMutationProposal: ...


@dataclass(frozen=True, slots=True)
class BehaviorSeed:
    """A promoted ``current`` revision offered as the base for identity-seeded analysis."""

    project_behavior_id: str
    model: BehaviorModel


@runtime_checkable
class SeedingBehaviorAnalyzer(Protocol):
    """Optional capability: express the reviewed base as commands against a promoted seed.

    The proposal transforms the seed into the base-side behavior, so persistent step IDs
    survive; unchanged semantics yield the seed's own revision. Analyzers without this
    capability fall back to fresh analysis, recorded as ``seeding_failed``.
    """

    def propose_seeded_base(
        self,
        candidate: BehaviorImpactCandidate,
        seed: BehaviorModel,
        input: BehaviorAnalysisInput,
        context: OperationContext,
    ) -> HeadMutationProposal: ...


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _json_candidates(text: str) -> tuple[str, ...]:
    values = [text.strip(), *[match.strip() for match in _JSON_FENCE.findall(text)]]
    return tuple(value for value in values if value)


def _parse_model[ModelT: BaseModel](text: str, model_type: type[ModelT]) -> ModelT:
    decoder = json.JSONDecoder()
    last_error: Exception | None = None
    last_validation_error: ValidationError | None = None
    for candidate in _json_candidates(text):
        try:
            return model_type.model_validate(json.loads(candidate))
        except (TypeError, ValueError) as error:
            last_error = error
            if isinstance(error, ValidationError) and last_validation_error is None:
                last_validation_error = error
        for index, character in enumerate(candidate):
            if character != "{":
                continue
            try:
                value, _end = decoder.raw_decode(candidate[index:])
                return model_type.model_validate(value)
            except (TypeError, ValueError) as error:
                last_error = error
                if isinstance(error, ValidationError) and last_validation_error is None:
                    last_validation_error = error
    raise ValueError("response did not contain a valid structured object") from (
        last_validation_error or last_error
    )


def _schema_field_names(model_type: type[BaseModel]) -> frozenset[str]:
    names: set[str] = set()

    def visit(value: object) -> None:
        if isinstance(value, dict):
            properties = value.get("properties")
            if isinstance(properties, dict):
                names.update(str(name) for name in properties)
            for nested in value.values():
                visit(nested)
        elif isinstance(value, list):
            for nested in value:
                visit(nested)

    visit(model_type.model_json_schema(by_alias=True))
    return frozenset(names)


def _safe_error_location(
    location: tuple[object, ...], allowed_fields: frozenset[str]
) -> str:
    parts: list[str] = []
    for part in location:
        if isinstance(part, int):
            parts.append(str(part))
        elif isinstance(part, str) and part in allowed_fields:
            parts.append(part)
        else:
            parts.append(f"field-{_sha256(str(part))[:8]}")
    return ".".join(parts) or "$"


def _validation_error_summary(
    error: ValueError, model_type: type[BaseModel]
) -> str:
    current: BaseException | None = error
    validation_error: ValidationError | None = None
    while current is not None:
        if isinstance(current, ValidationError):
            validation_error = current
            break
        current = current.__cause__
    if validation_error is None:
        diagnostics = [
            {
                "location": "$",
                "type": "invalid_response",
                "message": "Response did not match the required schema.",
            }
        ]
    else:
        diagnostics = []
        allowed_fields = _schema_field_names(model_type)
        for detail in validation_error.errors(
            include_url=False, include_context=False, include_input=False
        )[:_MAX_VALIDATION_ERRORS]:
            message = re.sub(r"\s+", " ", str(detail["msg"])).strip()
            diagnostics.append(
                {
                    "location": _safe_error_location(
                        tuple(detail["loc"]), allowed_fields
                    ),
                    "type": str(detail["type"]),
                    "message": message[:_MAX_VALIDATION_MESSAGE_CHARS],
                }
            )
    return json.dumps(diagnostics, sort_keys=True, ensure_ascii=False)


def _turn_text(content: tuple[LLMContent, ...]) -> str:
    return "\n".join(
        block.text for block in content if block.type == "text" and block.text is not None
    )


def _truncate_middle(text: str, allowance: int) -> str:
    """Keep the head and tail of ``text`` within ``allowance`` characters.

    Evidence is most informative at its edges -- a diff opens with its headers and
    a source file ends with the code the diff touched -- so the middle is dropped.
    """

    if len(text) <= allowance:
        return text
    if allowance <= len(_TRUNCATION_MARKER):
        return text[:allowance]
    remaining = allowance - len(_TRUNCATION_MARKER)
    head = (remaining * 2) // 3
    tail = remaining - head
    return text[:head] + _TRUNCATION_MARKER + (text[-tail:] if tail else "")


def _fair_share(sizes: Sequence[int], budget: int) -> list[int]:
    """Divide ``budget`` so small documents stay whole and only large ones are cut.

    Allocating an equal share to every document would truncate a 40-line module as
    hard as a 4000-line one. Filling the smallest first and redistributing whatever
    they leave behind spends the budget where the material actually is.
    """

    allowances = [0] * len(sizes)
    remaining = budget
    order = sorted(range(len(sizes)), key=lambda index: sizes[index])
    for position, index in enumerate(order):
        allowance = min(sizes[index], remaining // (len(order) - position))
        allowances[index] = allowance
        remaining -= allowance
    return allowances


def _truncatable_slots(material: dict[str, object]) -> list[tuple[dict, str]]:
    """Locate every evidence string in stage material that may be shortened.

    Only diff text and revision sources qualify. Identifiers, revisions, candidate
    records, and a canonical base behavior are left whole: shortening those would
    corrupt the contract rather than merely reduce the evidence.
    """

    slots: list[tuple[dict, str]] = []

    def add_sources(container: object) -> None:
        if not isinstance(container, dict):
            return
        for path in sorted(container):
            if isinstance(container[path], str):
                slots.append((container, path))

    snapshot = material.get("snapshot")
    if isinstance(snapshot, dict):
        diff = snapshot.get("diff")
        if isinstance(diff, dict) and isinstance(diff.get("text"), str):
            slots.append((diff, "text"))
        for side in ("baseSources", "headSources"):
            add_sources(snapshot.get(side))
    for side in ("baseSources", "headSources"):
        add_sources(material.get(side))
    return slots


def _bound_material(
    material: Mapping[str, object], budget: int
) -> tuple[dict[str, object], tuple[str, ...]]:
    """Return ``material`` with its evidence shortened to ``budget`` characters."""

    bounded = copy.deepcopy(dict(material))
    slots = _truncatable_slots(bounded)
    if not slots:
        return bounded, ()
    sizes = [len(container[key]) for container, key in slots]
    total = sum(sizes)
    if total <= budget:
        return bounded, ()
    allowances = _fair_share(sizes, max(budget, 0))
    shortened = 0
    for (container, key), size, allowance in zip(slots, sizes, allowances, strict=True):
        if allowance < size:
            container[key] = _truncate_middle(container[key], allowance)
            shortened += 1
    note = (
        f"Evidence truncated to fit the prompt budget: {shortened} of {len(slots)} "
        f"documents shortened, {total} characters reduced to {sum(allowances)}."
    )
    return bounded, (note,)


def _merge_coverage_notes(
    existing: tuple[str, ...], added: tuple[str, ...]
) -> tuple[str, ...]:
    return (*existing, *added)[:_MAX_ANALYSIS_NOTES]


def _snapshot(input: BehaviorAnalysisInput) -> dict[str, object]:
    return {
        "repository": input.repository,
        "baseSha": input.base_sha,
        "headSha": input.head_sha,
        "diff": {
            "text": input.diff.text,
            "files": [
                {
                    "path": changed.path,
                    "status": changed.status,
                    **({"oldPath": changed.old_path} if changed.old_path is not None else {}),
                }
                for changed in input.diff.files
            ],
        },
        "baseSources": input.base_sources,
        "headSources": input.head_sources,
    }


class LlmBehaviorAnalyzer:
    """Production one-turn-per-stage structured analyzer with one repair attempt."""

    def __init__(
        self,
        provider: LlmProvider,
        recorder: Recorder,
        config: PrReviewConfig | None = None,
        cost_meter: CostMeter | None = None,
    ) -> None:
        self.provider = provider
        self.recorder = recorder
        self.config = config or PrReviewConfig()
        self.cost_meter = cost_meter or CostMeter(recorder, rate_card=self.config.rate_card)
        self.requests_used = 0
        self.output_tokens_used = 0

    def identify_candidates(
        self, input: BehaviorAnalysisInput, context: OperationContext
    ) -> BehaviorImpactAnalysis:
        prompt, notes = self._stage_prompt(
            "Identify externally observable behavior impacts in this revision comparison. "
            f"Return at most {self.config.max_behavior_candidates} candidates. Do not invent "
            "an after behavior for modified or possibly behavioral candidates.\n"
            # These mirror _validate_candidate_grounding, which silently discards any
            # candidate that breaks them; leaving them unstated cost whole comparisons.
            "Every candidate must carry evidence. Cite base evidence with revision "
            f"{input.base_sha} and head evidence with revision {input.head_sha}, using only "
            "paths present in the supplied sources for that revision. A behavior_added "
            "candidate must cite head evidence only, a behavior_removed candidate must cite "
            "base evidence only, and a behavior_modified or possibly_behavioral candidate "
            "must cite both revisions. Citing the head side records where the change is "
            "visible; it is not an after behavior. Any candidate whose evidence breaks these "
            "rules is discarded.",
            BehaviorImpactAnalysis,
            {"snapshot": _snapshot(input)},
        )
        self._record_truncation("identify_candidates", notes)
        analysis = self._complete_json(
            "identify_candidates", prompt, BehaviorImpactAnalysis, context
        )
        if not notes:
            return analysis
        return analysis.model_copy(
            update={
                "coverage_notes": _merge_coverage_notes(analysis.coverage_notes, notes)
            }
        )

    def build_behavior(
        self,
        candidate: BehaviorImpactCandidate,
        input: BehaviorAnalysisInput,
        side: Literal["base", "head"],
        context: OperationContext,
    ) -> BehaviorDraft:
        if side == "head" and candidate.classification in {
            "behavior_modified",
            "possibly_behavioral",
        }:
            raise ValueError("modified behavior after-state must be proposed as commands")
        sources = input.base_sources if side == "base" else input.head_sources
        revision = input.base_sha if side == "base" else input.head_sha
        prompt, notes = self._stage_prompt(
            f"Build only the {side} behavior draft for this candidate. Every sourceRef must "
            f"use revision {revision} and a path present in the supplied {side}Sources.",
            BehaviorDraft,
            {
                "candidate": candidate.model_dump(mode="json", by_alias=True),
                "repository": input.repository,
                "revision": revision,
                f"{side}Sources": sources,
            },
        )
        self._record_truncation(f"build_behavior_{side}", notes)
        return self._complete_json(f"build_behavior_{side}", prompt, BehaviorDraft, context)

    def propose_head_mutation(
        self,
        candidate: BehaviorImpactCandidate,
        base_model: BehaviorModel,
        input: BehaviorAnalysisInput,
        context: OperationContext,
    ) -> HeadMutationProposal:
        prompt, notes = self._stage_prompt(
            "Propose typed commands that atomically transform the supplied canonical base "
            "behavior into the head behavior. Preserve existing IDs by using targeted commands. "
            "Only IDs already present in baseBehavior are addressable: every stepId, "
            "decisionId, and loopId must name a step of that exact kind in baseBehavior. "
            "An inserted step's ID is derived from its content when the command applies, so "
            "you cannot predict it and no later command in the same proposal can reference "
            "it. To wrap existing steps in a new decision, either replace an existing "
            "decision branch with the new decision nested inside it, or insert the new "
            "decision with its yes and no branches already populated -- never insert a "
            "decision and then target its branches. "
            f"baseBehaviorRevision must be exactly {base_model.revision}.",
            HeadMutationProposal,
            {
                "candidate": candidate.model_dump(mode="json", by_alias=True),
                "baseBehavior": base_model.model_dump(mode="json", by_alias=True),
                "snapshot": _snapshot(input),
            },
        )
        self._record_truncation("propose_head_mutation", notes)
        return self._complete_json(
            "propose_head_mutation", prompt, HeadMutationProposal, context
        )

    def propose_seeded_base(
        self,
        candidate: BehaviorImpactCandidate,
        seed: BehaviorModel,
        input: BehaviorAnalysisInput,
        context: OperationContext,
    ) -> HeadMutationProposal:
        prompt, notes = self._stage_prompt(
            "The supplied seedBehavior is an earlier, human-promoted revision of this "
            "behavior. Propose typed commands that atomically transform seedBehavior into the "
            f"behavior as implemented at the base revision {input.base_sha}. Preserve existing "
            "IDs by using targeted commands; only IDs already present in seedBehavior are "
            "addressable. Every step of the result must carry sourceRefs at revision "
            f"{input.base_sha} with paths present in the supplied base sources: refresh the "
            "sourceRefs of steps whose meaning is unchanged with update_step patches that "
            "change nothing else. If the base implementation still matches seedBehavior, "
            "change only sourceRefs. "
            f"baseBehaviorRevision must be exactly {seed.revision}.",
            HeadMutationProposal,
            {
                "candidate": candidate.model_dump(mode="json", by_alias=True),
                "seedBehavior": seed.model_dump(mode="json", by_alias=True),
                "snapshot": _snapshot(input),
            },
        )
        self._record_truncation("propose_seeded_base", notes)
        return self._complete_json(
            "propose_seeded_base", prompt, HeadMutationProposal, context
        )

    def _stage_prompt(
        self,
        instruction: str,
        model_type: type[BaseModel],
        material: Mapping[str, object],
    ) -> tuple[str, tuple[str, ...]]:
        """Build one stage prompt that fits the budget, shortening evidence as needed.

        Rejecting an oversized prompt outright loses the whole comparison over a
        payload the caller cannot influence -- a PR carrying generated fixtures
        exceeds the limit on evidence volume alone. Truncating the evidence and
        reporting what was cut degrades the result instead of discarding it.
        """

        schema = model_type.model_json_schema(by_alias=True)
        header = (
            f"{instruction}\n\nReturn only one JSON object matching this exact schema. "
            "Use camelCase field names and no additional fields.\n"
            f"SCHEMA:\n{json.dumps(schema, sort_keys=True, ensure_ascii=False)}\n\n"
            "INPUT:\n"
        )
        limit = self.config.max_behavior_prompt_chars
        budget = limit - len(header)
        for _ in range(_MATERIAL_FIT_ATTEMPTS):
            if budget <= 0:
                break
            bounded, notes = _bound_material(material, budget)
            prompt = header + json.dumps(bounded, sort_keys=True, ensure_ascii=False)
            if len(prompt) <= limit:
                return prompt, notes
            budget -= (len(prompt) - limit) + _MATERIAL_FIT_SLACK
        raise BehaviorPromptBudgetError(
            "behavior analysis prompt exceeds configured character limit"
        )

    def _record_truncation(self, stage: str, notes: tuple[str, ...]) -> None:
        if not notes:
            return
        self.recorder.record(
            EventType.AGENT_TURN,
            {
                "component": "behavior_analyzer",
                "outcome": "material_truncated",
                "max_behavior_prompt_chars": self.config.max_behavior_prompt_chars,
                "notes": list(notes),
                "stage": stage,
            },
        )

    def _bounded_prompt(self, prompt: str) -> str:
        if len(prompt) > self.config.max_behavior_prompt_chars:
            raise BehaviorPromptBudgetError(
                "behavior analysis prompt exceeds configured character limit"
            )
        return prompt

    def _request(
        self, prompt: str, stage: str, turn: int, max_tokens: int
    ) -> LLMRequest:
        return LLMRequest(
            system=(
                "You are a behavior analysis component. Return strict JSON only. "
                "Do not request or claim use of tools."
            ),
            messages=(
                LLMMessage(role="user", content=(LLMContent(type="text", text=prompt),)),
            ),
            tools=(),
            model=self.config.model,
            max_tokens=max_tokens,
            thinking=self.config.thinking,
            temperature=self.config.temperature,
            tool_call_budget=0,
            prompt_cache=self.config.response_cache_enabled,
            metadata={"stage": stage, "turn": turn},
        )

    def _repair_prompt(
        self,
        original_prompt: str,
        invalid_output: str,
        error: ValueError,
        model_type: type[BaseModel],
    ) -> str:
        diagnostics = _validation_error_summary(error, model_type)
        required = (
            "The previous response was invalid. Repair it and return only one JSON object. "
            "Do not explain the repair. Preserve the original instruction, schema, and input "
            "below.\n\nORIGINAL REQUEST:\n"
            f"{original_prompt}\n\nSANITIZED VALIDATION ERRORS:\n{diagnostics}"
        )
        if len(required) > self.config.max_behavior_prompt_chars:
            raise BehaviorPromptBudgetError(
                "behavior repair prompt cannot preserve the complete original request"
            )
        invalid_prefix = "\n\nINVALID RESPONSE (TRUNCATED):\n"
        available = self.config.max_behavior_prompt_chars - len(required)
        if invalid_output and available > len(invalid_prefix):
            required += invalid_prefix + invalid_output[: available - len(invalid_prefix)]
        return self._bounded_prompt(required)

    def _record_budget_exhaustion(
        self, prompt: str, stage: str, turn: int, reason: str
    ) -> None:
        self.recorder.record(
            EventType.AGENT_TURN,
            {
                "component": "behavior_analyzer",
                "outcome": "budget_exhausted",
                "budget_reason": reason,
                "max_behavior_requests": self.config.max_behavior_requests,
                "max_behavior_output_tokens": self.config.max_behavior_output_tokens,
                "requests_used": self.requests_used,
                "output_tokens_used": self.output_tokens_used,
                "prompt_chars": len(prompt),
                "prompt_sha256": _sha256(prompt),
                "stage": stage,
                "turn": turn,
            },
        )

    def _complete_with_retry(
        self,
        request: LLMRequest,
        prompt: str,
        stage: str,
        turn_number: int,
        context: OperationContext,
    ) -> LLMTurn:
        """Re-issue one request while the provider fails transiently.

        A stage is one call out of several a candidate needs, and a candidate that
        loses any of them is discarded from the comparison entirely. Letting a
        single dropped connection do that costs the reviewer a behavior for a
        reason that has nothing to do with the revision. Each attempt is charged
        against the request budget, so this cannot outrun the ceiling.
        """

        last_error: TransientProviderError | None = None
        for attempt in range(1, self.config.max_behavior_transient_retries + 2):
            if self.requests_used >= self.config.max_behavior_requests:
                self._record_budget_exhaustion(prompt, stage, turn_number, "request_limit")
                raise BehaviorBudgetExhaustedError(
                    "behavior analysis request budget exhausted"
                )
            self.requests_used += 1
            try:
                return self.provider.complete(request, context)
            except TransientProviderError as error:
                last_error = error
                self.recorder.record(
                    EventType.AGENT_TURN,
                    {
                        "component": "behavior_analyzer",
                        "outcome": "provider_transient_failure",
                        "attempt": attempt,
                        "max_attempts": self.config.max_behavior_transient_retries + 1,
                        "requests_used": self.requests_used,
                        "stage": stage,
                        "turn": turn_number,
                    },
                )
        raise BehaviorProviderUnavailableError(
            f"behavior analysis stage {stage!r} exhausted its transient-failure retries"
        ) from last_error

    def _complete_json[ModelT: BaseModel](
        self,
        stage: str,
        prompt: str,
        model_type: type[ModelT],
        context: OperationContext,
    ) -> ModelT:
        active_prompt = prompt
        for turn_number in (1, 2):
            remaining_output_tokens = (
                self.config.max_behavior_output_tokens - self.output_tokens_used
            )
            if self.requests_used >= self.config.max_behavior_requests:
                self._record_budget_exhaustion(
                    active_prompt, stage, turn_number, "request_limit"
                )
                raise BehaviorBudgetExhaustedError(
                    "behavior analysis request budget exhausted"
                )
            if remaining_output_tokens < self.config.min_behavior_turn_tokens:
                # Issuing this turn would fund reasoning but not an answer, and the
                # empty body that comes back reads as a failed call rather than a
                # spent budget. Refuse it while the cause is still legible.
                self._record_budget_exhaustion(
                    active_prompt, stage, turn_number, "output_token_limit"
                )
                raise BehaviorBudgetExhaustedError(
                    "behavior analysis output token budget exhausted"
                )
            request = self._request(
                active_prompt,
                stage,
                turn_number,
                min(self.config.max_tokens, remaining_output_tokens),
            )
            turn = self._complete_with_retry(
                request, active_prompt, stage, turn_number, context
            )
            self.output_tokens_used += turn.usage.tokens_out
            self.cost_meter.record(
                turn.usage,
                step=context.step,
                skill=context.skill or "behavior-analysis",
                model=turn.model or self.config.model,
                metadata={"stage": stage, "turn": turn_number},
            )
            output = _turn_text(turn.content)
            output_budget_exceeded = turn.usage.tokens_out > remaining_output_tokens
            # A turn that hit its own ceiling yields a fragment, and one whose reasoning
            # consumed the whole allowance yields nothing at all. Both parse as invalid
            # JSON, which named the provider as unreachable when it had in fact answered.
            turn_truncated = turn.stop_reason == "max_tokens" or not output.strip()
            self.recorder.record(
                EventType.AGENT_TURN,
                {
                    "component": "behavior_analyzer",
                    "content_blocks": len(turn.content),
                    "outcome": (
                        "output_budget_exceeded"
                        if output_budget_exceeded
                        else "turn_truncated"
                        if turn_truncated
                        else "completed"
                    ),
                    "output_chars": len(output),
                    "output_sha256": _sha256(output),
                    "output_tokens_used": self.output_tokens_used,
                    "prompt_chars": len(active_prompt),
                    "prompt_sha256": _sha256(active_prompt),
                    "request_max_tokens": request.max_tokens,
                    "requests_used": self.requests_used,
                    "stage": stage,
                    "stop_reason": turn.stop_reason,
                    "turn": turn_number,
                },
            )
            if output_budget_exceeded:
                raise RuntimeError(
                    "behavior analysis provider exceeded the remaining output token budget"
                )
            if turn_truncated:
                raise BehaviorTurnTruncatedError(
                    f"behavior analysis stage {stage!r} stopped at its token ceiling"
                )
            try:
                result = _parse_model(output, model_type)
                if (
                    isinstance(result, BehaviorImpactAnalysis)
                    and len(result.candidates) > self.config.max_behavior_candidates
                ):
                    raise ValueError("response exceeds configured candidate limit")
                return result
            except ValueError as error:
                if turn_number == 1:
                    active_prompt = self._repair_prompt(
                        prompt, output, error, model_type
                    )
        raise RuntimeError(
            f"behavior analysis stage {stage!r} failed after one repair"
        ) from None


__all__ = [
    "BehaviorAnalysisInput",
    "BehaviorAnalyzer",
    "BehaviorImpactAnalysis",
    "BehaviorImpactCandidate",
    "BehaviorTurnTruncatedError",
    "HeadMutationProposal",
    "LlmBehaviorAnalyzer",
]
