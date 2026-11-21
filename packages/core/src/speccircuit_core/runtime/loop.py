"""Synchronous, evented review-agent loop over normalized LLM models."""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections.abc import Callable
from typing import Any, Literal

from pydantic import JsonValue, ValidationError

from speccircuit_core.cost_meter import CostMeter
from speccircuit_core.events import Event, EventType, Recorder
from speccircuit_core.models import LLMContent, LLMMessage, LLMRequest, LLMTurn, OperationContext
from speccircuit_core.ports import LlmProvider
from speccircuit_core.pricing import RateCard

from .budget import ToolBudget
from .cache import SQLiteRequestCache
from .schemas import ReviewResult
from .tools import RuntimeTools

_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.IGNORECASE | re.DOTALL)
_SENSITIVE_KEYS = {
    "api_key",
    "access_token",
    "api_token",
    "authorization",
    "bearer",
    "client_secret",
    "cookie",
    "cookies",
    "credential",
    "credentials",
    "headers",
    "password",
    "private_key",
    "refresh_token",
    "secret",
    "session",
    "token",
}
_FINAL_INSTRUCTION = (
    "The tool budget is exhausted. Do not request tools. Return only one JSON object with "
    "findings, summary, and confidence matching the requested review schema."
)
_DRAFT_INSTRUCTION = (
    "The exploration budget is spent. Do not request tools. Return your review now as one "
    "JSON object with findings, summary, and confidence; a refutation pass with its own "
    "reserved tool budget follows."
)
_RETRY_INSTRUCTION = (
    "Return the final review now as one JSON object with findings, summary, and confidence."
)
_REPAIR_INSTRUCTION = (
    "That answer could not be read as the review result: {issues}. Do not request tools. "
    "Return only the corrected JSON object with findings, summary, and confidence, keeping "
    "your findings and fixing only what is listed."
)
_MAX_REPAIR_ISSUES = 10
_GATE_INSTRUCTION = (
    "Do not finalize yet. Gather evidence first: call list_changed_files to learn which "
    "paths this pull request actually changes, read those changed lines with get_diff_hunk, "
    "and inspect the affected files and their dependents with get_file and get_neighbors. "
    "Weigh correctness, architecture, performance, security, and missing tests, then return "
    "the review."
)
_COVERAGE_INSTRUCTION = (
    "Do not finalize yet. Your review must give an explicit file_verdicts entry "
    "(clean or findings) for every file in your scope, after reading it. These files "
    "have no verdict yet: {missing}. Open each with get_diff_hunk and get_file, review "
    "it, then return the complete revised ReviewResult JSON including file_verdicts for "
    "every scoped file. Use not_reviewed only for a file you genuinely could not read."
)
_EVIDENCE_TOOLS = frozenset(
    {
        "get_node",
        "get_neighbors",
        "search_symbol",
        "get_file",
        "get_diff_hunk",
        "list_changed_files",
        "grep_repo",
    }
)
_CODE_READ_TOOLS = frozenset({"get_file", "get_diff_hunk"})
_TARGET_KEYS = ("path", "path_glob", "node_id")


def _repeat_advice(name: str) -> str:
    if name == "get_file":
        return "Look for the evidence elsewhere, or record the claim as unverified."
    return "Read the exact text with get_file, or record the claim as unverified."


class _RepeatGuard:
    """Notice tool calls that keep returning a result the agent already has.

    A model that cannot find what it expects tends to retry the same tool on the same
    files with new spellings (escaped quotes, other patterns), and each retry spends a
    call on a byte-identical answer. Results are grouped by tool and target (the path,
    glob, or node the call names); the second identical result is annotated, and at
    ``limit`` identical results that tool is refused for that target.
    """

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self._counts: dict[tuple[str, str, str], int] = {}
        self._blocked: set[tuple[str, str]] = set()

    @staticmethod
    def target(arguments: Any) -> str:
        if isinstance(arguments, dict):
            for key in _TARGET_KEYS:
                value = arguments.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return "*"

    def blocked(self, name: str, arguments: Any) -> bool:
        return self.limit > 0 and (name, self.target(arguments)) in self._blocked

    def observe(self, name: str, arguments: Any, output: str) -> int:
        """Count this result among identical ones for the same tool and target."""

        if self.limit <= 0:
            return 1
        target = self.target(arguments)
        key = (name, target, _hash_text(output))
        count = self._counts.get(key, 0) + 1
        self._counts[key] = count
        if count >= self.limit:
            self._blocked.add((name, target))
        return count

    def annotate(self, name: str, arguments: Any, output: str, count: int) -> str:
        if count < 2:
            return output
        try:
            value = json.loads(output)
        except json.JSONDecodeError:
            return output
        if not isinstance(value, dict):
            return output
        target = self.target(arguments)
        value["repeated_result"] = {
            "times": count,
            "note": (
                f"{name} has now returned this same result {count} times for {target}. "
                "Other arguments to the same tool will not add evidence: what you are "
                f"looking for may not be there, or this tool cannot express it. "
                f"{_repeat_advice(name)}"
                + (
                    f" {name} is now refused for {target}."
                    if count >= self.limit
                    else ""
                )
            ),
        }
        return json.dumps(value, separators=(",", ":"), sort_keys=True)


def _hash_text(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _safe_json(value: Any) -> JsonValue:
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, list | tuple):
        return [_safe_json(item) for item in value]
    if isinstance(value, dict):
        result: dict[str, JsonValue] = {}
        for raw_key, item in value.items():
            key = str(raw_key)
            if key.casefold() in _SENSITIVE_KEYS:
                serialized = json.dumps(item, sort_keys=True, default=str, ensure_ascii=False)
                result[f"{key}_redacted"] = {
                    "sha256": _hash_text(serialized),
                    "length": len(serialized),
                }
            else:
                result[key] = _safe_json(item)
        return result
    return str(value)


def _json_candidates(text: str) -> list[str]:
    candidates = [text.strip()]
    candidates.extend(match.strip() for match in _FENCE.findall(text))
    return [candidate for candidate in candidates if candidate]


class ReviewParseError(ValueError):
    """No review result could be read from a response.

    ``issues`` names what was wrong by field location and validator message only,
    never the offending input, so it is safe to record and to show the model.
    """

    def __init__(self, issues: tuple[str, ...]) -> None:
        super().__init__("LLM response did not contain a valid review result")
        self.issues = issues


class ReviewFailedError(RuntimeError):
    """A review ended without a usable result.

    ``category`` is a fixed label and ``issues`` lists parse problems by location only,
    so both, and the message, are safe to record where the raw response is not.
    """

    def __init__(self, message: str, *, category: str, issues: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.category = category
        self.issues = issues


def _validation_issues(error: ValidationError) -> tuple[str, ...]:
    issues = []
    for detail in error.errors(include_input=False, include_url=False):
        location = ".".join(str(part) for part in detail["loc"])
        issues.append(f"{location}: {detail['msg']}" if location else detail["msg"])
    return tuple(issues[:_MAX_REPAIR_ISSUES])


def parse_review_result(text: str) -> ReviewResult:
    """Parse a review object from plain, fenced, or prose-surrounded JSON text."""
    decoder = json.JSONDecoder()
    # Every embedded object is tried, so the last failure is often a nested finding;
    # the candidate with the fewest errors is the one the model meant as the review.
    closest: ValidationError | None = None
    last_error: Exception | None = None

    def note(exc: Exception) -> None:
        nonlocal closest, last_error
        last_error = exc
        if isinstance(exc, ValidationError) and (
            closest is None or exc.error_count() < closest.error_count()
        ):
            closest = exc

    for candidate in _json_candidates(text):
        try:
            return ReviewResult.model_validate(json.loads(candidate))
        except (json.JSONDecodeError, ValidationError, TypeError) as exc:
            note(exc)
        for index, character in enumerate(candidate):
            if character != "{":
                continue
            try:
                value, _end = decoder.raw_decode(candidate[index:])
                return ReviewResult.model_validate(value)
            except (json.JSONDecodeError, ValidationError, TypeError) as exc:
                note(exc)
    if closest is not None:
        raise ReviewParseError(_validation_issues(closest)) from closest
    raise ReviewParseError(("no JSON object was found",)) from last_error


def _parse_turn(turn: LLMTurn) -> tuple[ReviewResult | None, tuple[str, ...]]:
    texts = [block.text for block in turn.content if block.type == "text" and block.text]
    issues: tuple[str, ...] = ("the response contained no text",)
    for text in (*texts, "\n".join(texts)):
        if not text:
            continue
        try:
            return parse_review_result(text), ()
        except ReviewParseError as exc:
            issues = exc.issues
    return None, issues


def _turn_result(turn: LLMTurn) -> ReviewResult | None:
    return _parse_turn(turn)[0]


def _tally_evidence(turn: LLMTurn, tool_results: list[LLMContent]) -> tuple[int, bool]:
    """Count successful evidence tool calls in one turn and note any code read.

    Results are paired positionally with the turn's tool-use blocks in the same
    order ``_handle_tools`` emits them. Errored calls (not-found, budget, not
    executed) do not count as evidence.
    """
    names = [
        (block.tool_use.name if block.tool_use is not None else "")
        for block in turn.content
        if block.type == "tool_use"
    ]
    evidence = 0
    code_read = False
    for name, result in zip(names, tool_results, strict=True):
        if result.is_error:
            continue
        if name in _EVIDENCE_TOOLS:
            evidence += 1
        if name in _CODE_READ_TOOLS:
            code_read = True
    return evidence, code_read


def _read_paths(turn: LLMTurn, tool_results: list[LLMContent]) -> set[str]:
    """Paths the agent successfully opened with get_file or get_diff_hunk this turn."""

    uses = [block.tool_use for block in turn.content if block.type == "tool_use"]
    paths: set[str] = set()
    for use, result in zip(uses, tool_results, strict=True):
        if use is None or result.is_error or use.name not in _CODE_READ_TOOLS:
            continue
        path = use.input.get("path") if isinstance(use.input, dict) else None
        if isinstance(path, str) and path.strip():
            paths.add(path.strip().removeprefix("./"))
    return paths


def _turn_metadata(turn: LLMTurn) -> dict[str, JsonValue]:
    content: list[JsonValue] = []
    for block in turn.content:
        item: dict[str, JsonValue] = {"type": block.type}
        value = block.text if block.text is not None else block.content
        if value is not None:
            item.update({"length": len(value), "sha256": _hash_text(value)})
        if block.tool_use is not None:
            item["tool_name"] = block.tool_use.name
        content.append(item)
    return {"content": content, "content_blocks": len(turn.content)}


class AgentRuntime:
    """Run one bounded synchronous review conversation."""

    def __init__(
        self,
        provider: LlmProvider,
        recorder: Recorder,
        cost_meter: CostMeter | None = None,
        *,
        model: str | None = None,
        max_turns: int = 8,
        max_tokens: int = 4096,
        thinking: Literal["adaptive", "disabled"] | None = None,
        temperature: float = 0.0,
        tool_budget: int = 12,
        min_evidence_calls: int = 0,
        max_gate_retries: int = 3,
        step: int | None = None,
        skill: str | None = "review",
        cache: SQLiteRequestCache | None = None,
        use_cache: bool = True,
        rate_card: RateCard | None = None,
        challenge: str | Callable[[frozenset[str]], str] | None = None,
        challenge_rounds: int = 0,
        challenge_reserve_fraction: float = 0.0,
        challenge_reserve_min: int = 0,
        repeated_result_limit: int = 0,
        label: str | None = None,
        result_event: str = EventType.REVIEW_RESULT,
        finalize: Callable[[ReviewResult], ReviewResult] | None = None,
    ) -> None:
        """``label`` names this run in its events when one review is split into parts.

        ``challenge`` may be a function of the paths the agent has opened so far, so the
        refutation turn can name the scoped code it has not read yet.

        ``challenge_reserve_fraction`` and ``challenge_reserve_min`` hold back part of the
        tool budget for the refutation turn: the larger of the two, never more than half
        the budget. Without a reserve the refutation inherits whatever exploration left,
        often nothing. When exploration spends its share first, the agent is asked for an
        answer-only draft and the refutation runs on the reserve.

        ``repeated_result_limit`` refuses a tool for a path, glob, or node once it has
        returned the same result that many times in one review; zero turns it off.

        ``result_event`` is the event type the accepted result is recorded under; a
        partial review records a distinct type so only the merged result counts as the
        run's ``review_result``.

        ``finalize`` post-processes the accepted result with product code before it is
        recorded, for checks the model cannot be trusted to do itself.
        """
        if max_turns < 1:
            raise ValueError("max_turns must be positive")
        if max_tokens < 1:
            raise ValueError("max_tokens must be positive")
        if not 0 <= temperature <= 2:
            raise ValueError("temperature must be between 0 and 2")
        if min_evidence_calls < 0:
            raise ValueError("min_evidence_calls must be non-negative")
        if max_gate_retries < 0:
            raise ValueError("max_gate_retries must be non-negative")
        if challenge_rounds < 0:
            raise ValueError("challenge_rounds must be non-negative")
        if challenge_rounds and not (
            callable(challenge) or (isinstance(challenge, str) and challenge.strip())
        ):
            raise ValueError("challenge_rounds requires challenge text")
        if not math.isfinite(challenge_reserve_fraction) or not (
            0 <= challenge_reserve_fraction <= 0.5
        ):
            raise ValueError("challenge_reserve_fraction must be between 0 and 0.5")
        if challenge_reserve_min < 0:
            raise ValueError("challenge_reserve_min must be non-negative")
        if repeated_result_limit < 0 or repeated_result_limit == 1:
            raise ValueError("repeated_result_limit must be zero or at least 2")
        ToolBudget(tool_budget)
        self.provider = provider
        self.recorder = recorder
        self.cost_meter = cost_meter or CostMeter(recorder, rate_card=rate_card)
        self.model = model
        self.max_turns = max_turns
        self.max_tokens = max_tokens
        self.thinking = thinking
        self.temperature = temperature
        self.default_tool_budget = tool_budget
        self.min_evidence_calls = min_evidence_calls
        self.max_gate_retries = max_gate_retries
        self.step = step
        self.skill = skill
        self.cache = cache
        self.use_cache = use_cache
        self.challenge = challenge
        self.challenge_rounds = challenge_rounds
        self.challenge_reserve_fraction = challenge_reserve_fraction
        self.challenge_reserve_min = challenge_reserve_min
        self.repeated_result_limit = repeated_result_limit
        # Whether the last review's refutation ran out of tools or turns before it ended.
        self.challenge_truncated = False
        self.label = label
        self.result_event = result_event
        self.finalize = finalize

    def review(
        self,
        system: str,
        prompt: str,
        context: OperationContext,
        tools: RuntimeTools | None,
        budget: ToolBudget | int | None = None,
        *,
        required_files: tuple[str, ...] = (),
    ) -> ReviewResult:
        """Run until valid structured JSON, forced-final exhaustion, or max turns.

        ``required_files`` must each receive a clean/findings ``file_verdicts`` entry
        before a result is accepted; a result that leaves some out is pushed back, at
        most ``max_gate_retries`` times.
        """
        self.challenge_truncated = False
        active_budget = self._budget(budget)
        reserve = active_budget.hold(self._challenge_reserve(active_budget))
        guard = _RepeatGuard(self.repeated_result_limit)
        started_payload: dict[str, JsonValue] = {
            "budget_remaining": active_budget.remaining,
            "max_turns": self.max_turns,
            "model": self.model,
            "skill": context.skill or self.skill,
            "step": context.step or self.step,
        }
        if self.label is not None:
            started_payload["label"] = self.label
        if required_files:
            started_payload["required_file_count"] = len(required_files)
        if reserve:
            started_payload["challenge_reserve"] = reserve
        started = self.recorder.record(EventType.REVIEW_STARTED, started_payload)
        messages = [
            LLMMessage(role="user", content=(LLMContent(type="text", text=prompt),))
        ]
        forced_final = active_budget.exhausted
        turns_exhausted = False
        evidence_calls = 0
        code_read_seen = False
        opened: set[str] = set()
        gate_retries = 0
        coverage_retries = 0
        challenges = 0
        # The last valid result the agent offered; a challenge that ends without a
        # parseable revision must not discard it.
        draft: ReviewResult | None = None
        try:
            turn_numbers = () if forced_final else range(1, self.max_turns + 1)
            for turn_number in turn_numbers:
                turn, turn_event = self._complete(
                    system,
                    messages,
                    context,
                    tools,
                    active_budget,
                    started,
                    turn_number,
                    forced_final=False,
                )
                result = _turn_result(turn)
                gated = (
                    result is not None
                    and gate_retries < self.max_gate_retries
                    and self._gate_unmet(evidence_calls, code_read_seen)
                )
                missing = (
                    ()
                    if result is None or gated
                    else tuple(
                        path
                        for path in required_files
                        if path not in result.verdict_paths()
                    )
                )
                uncovered = bool(missing) and coverage_retries < self.max_gate_retries
                challenged = (
                    result is not None
                    and not gated
                    and not uncovered
                    and challenges < self.challenge_rounds
                )
                accept = (
                    result is not None and not gated and not uncovered and not challenged
                )
                tool_results = self._handle_tools(
                    turn,
                    tools,
                    active_budget,
                    turn_event,
                    execute=not accept and not challenged and not uncovered,
                    guard=guard,
                )
                calls, code_read = _tally_evidence(turn, tool_results)
                opened |= _read_paths(turn, tool_results)
                evidence_calls += calls
                code_read_seen = code_read_seen or code_read
                if accept:
                    return self._finish(result, started)
                messages.append(LLMMessage(role="assistant", content=turn.content))
                user_content: list[LLMContent] = list(tool_results)
                if challenged:
                    challenges += 1
                    draft = result
                    self._record_challenge(
                        started, challenges, result, turn_number, active_budget.release()
                    )
                    user_content.append(
                        LLMContent(type="text", text=self._challenge_text(opened))
                    )
                elif uncovered:
                    coverage_retries += 1
                    draft = result
                    self.recorder.record(
                        "review_coverage_pushback",
                        {
                            "coverage_retries": coverage_retries,
                            "missing_file_count": len(missing),
                            "turn": turn_number,
                        },
                        parent_id=started.id,
                    )
                    user_content.append(
                        LLMContent(
                            type="text",
                            text=_COVERAGE_INSTRUCTION.format(missing=", ".join(missing)),
                        )
                    )
                elif gated:
                    gate_retries += 1
                    self.recorder.record(
                        "review_gate_pushback",
                        {
                            "code_read_seen": code_read_seen,
                            "evidence_calls": evidence_calls,
                            "gate_retries": gate_retries,
                            "turn": turn_number,
                        },
                        parent_id=started.id,
                    )
                    user_content.append(LLMContent(type="text", text=_GATE_INSTRUCTION))
                elif not user_content:
                    user_content.append(LLMContent(type="text", text=_RETRY_INSTRUCTION))
                spent = active_budget.exhausted and bool(tool_results)
                if spent and active_budget.held and challenges < self.challenge_rounds:
                    user_content.append(LLMContent(type="text", text=_DRAFT_INSTRUCTION))
                    messages.append(LLMMessage(role="user", content=tuple(user_content)))
                    turn, turn_event = self._complete(
                        system,
                        messages,
                        context,
                        tools,
                        active_budget,
                        started,
                        turn_number,
                        forced_final=True,
                    )
                    early = _turn_result(turn)
                    if early is None:
                        forced_final = True
                        break
                    refused = self._handle_tools(
                        turn, tools, active_budget, turn_event, execute=False
                    )
                    messages.append(LLMMessage(role="assistant", content=turn.content))
                    challenges += 1
                    draft = early
                    self._record_challenge(
                        started,
                        challenges,
                        early,
                        turn_number,
                        active_budget.release(),
                        after_exhaustion=True,
                    )
                    messages.append(
                        LLMMessage(
                            role="user",
                            content=(
                                *refused,
                                LLMContent(type="text", text=self._challenge_text(opened)),
                            ),
                        )
                    )
                    continue
                messages.append(LLMMessage(role="user", content=tuple(user_content)))
                if spent:
                    forced_final = True
                    break
            else:
                # The turn loop ran out without a result: give the agent the same
                # answer-only final turn that budget exhaustion gets, rather than
                # failing hard and discarding all the exploration it already did.
                if not forced_final:
                    forced_final = True
                    turns_exhausted = True

            messages.append(
                LLMMessage(
                    role="user",
                    content=(LLMContent(type="text", text=_FINAL_INSTRUCTION),),
                )
            )
            final_turn_number = min(self.max_turns + 1, len(messages))
            turn, turn_event = self._complete(
                system,
                messages,
                context,
                None,
                active_budget,
                started,
                final_turn_number,
                forced_final=True,
            )
            parsed, issues = _parse_turn(turn)
            result = parsed or draft
            refused = self._handle_tools(turn, tools, active_budget, turn_event, execute=False)
            if result is None:
                # One answer-only repair turn: a review is usually one field away from
                # valid, and failing here discards everything the agent explored.
                self.recorder.record(
                    "review_repair_requested",
                    {"issue_count": len(issues), "turn": final_turn_number + 1},
                    parent_id=started.id,
                )
                messages.append(LLMMessage(role="assistant", content=turn.content))
                messages.append(
                    LLMMessage(
                        role="user",
                        content=(
                            *refused,
                            LLMContent(
                                type="text",
                                text=_REPAIR_INSTRUCTION.format(issues="; ".join(issues)),
                            ),
                        ),
                    )
                )
                turn, turn_event = self._complete(
                    system,
                    messages,
                    context,
                    None,
                    active_budget,
                    started,
                    final_turn_number + 1,
                    forced_final=True,
                )
                result, issues = _parse_turn(turn)
                self._handle_tools(turn, tools, active_budget, turn_event, execute=False)
            if result is not None:
                self.challenge_truncated = challenges > 0
                return self._finish(result, started)
            if turns_exhausted:
                raise ReviewFailedError(
                    f"review exceeded maximum of {self.max_turns} turns",
                    category="turns_exhausted",
                    issues=issues,
                )
            raise ReviewFailedError(
                "forced final LLM response was not valid review JSON",
                category="invalid_final_response",
                issues=issues,
            )
        except Exception as exc:
            self._record_failure(started, exc)
            if isinstance(exc, RuntimeError):
                raise
            raise RuntimeError(f"review failed: {type(exc).__name__}") from exc

    def _budget(self, budget: ToolBudget | int | None) -> ToolBudget:
        if isinstance(budget, ToolBudget):
            return budget
        return ToolBudget(self.default_tool_budget if budget is None else budget)

    def _challenge_reserve(self, budget: ToolBudget) -> int:
        if not self.challenge_rounds:
            return 0
        wanted = max(
            self.challenge_reserve_min,
            math.ceil(budget.remaining * self.challenge_reserve_fraction),
        )
        return min(wanted, budget.remaining // 2)

    def _challenge_text(self, opened: set[str]) -> str:
        if callable(self.challenge):
            return self.challenge(frozenset(opened))
        return str(self.challenge)

    def _record_challenge(
        self,
        started: Event,
        challenge: int,
        draft: ReviewResult,
        turn_number: int,
        released: int,
        *,
        after_exhaustion: bool = False,
    ) -> None:
        payload: dict[str, JsonValue] = {
            "challenge": challenge,
            "draft_finding_count": len(draft.findings),
            "turn": turn_number,
        }
        if released:
            payload["reserve_released"] = released
        if after_exhaustion:
            payload["after_exhaustion"] = True
        self.recorder.record("review_challenge", payload, parent_id=started.id)

    def _gate_unmet(self, evidence_calls: int, code_read_seen: bool) -> bool:
        """Report whether the exploration floor still blocks finalization.

        Disabled entirely when ``min_evidence_calls`` is zero. Otherwise the
        agent must have made enough successful evidence calls and read the
        changed code at least once before its review is accepted.
        """
        if self.min_evidence_calls <= 0:
            return False
        return evidence_calls < self.min_evidence_calls or not code_read_seen

    def _complete(
        self,
        system: str,
        messages: list[LLMMessage],
        context: OperationContext,
        tools: RuntimeTools | None,
        budget: ToolBudget,
        started: Event,
        turn_number: int,
        *,
        forced_final: bool,
    ) -> tuple[LLMTurn, Event]:
        definitions = () if tools is None or forced_final else tools.definitions
        request = LLMRequest(
            system=system,
            messages=tuple(messages),
            tools=definitions,
            model=self.model,
            max_tokens=self.max_tokens,
            thinking=self.thinking,
            temperature=self.temperature,
            tool_call_budget=budget.remaining,
            metadata={
                "forced_final": forced_final,
                "run_id": context.run_id,
                "skill": context.skill or self.skill,
                "step": context.step or self.step,
            },
        )
        cache_identity = request.model_dump(mode="json")
        metadata = dict(cache_identity.get("metadata", {}))
        metadata.pop("run_id", None)
        cache_identity["metadata"] = metadata
        before = time.perf_counter()
        turn: LLMTurn | None = None
        if self.cache is not None and self.use_cache:
            try:
                cached = self.cache.get(cache_identity)
                if cached is not None:
                    turn = LLMTurn.model_validate(cached)
            except (TypeError, ValueError, ValidationError):
                self.recorder.record(
                    "cache_invalid",
                    {"cache_key": self.cache.key_for(cache_identity)},
                    parent_id=started.id,
                )
        if turn is None:
            turn = self.provider.complete(request, context)
            self.cost_meter.record(
                turn.usage,
                step=context.step or self.step,
                skill=context.skill or self.skill,
                model=turn.model or self.model,
                metadata={"forced_final": forced_final, "turn": turn_number},
            )
            if self.cache is not None and self.use_cache:
                try:
                    self.cache.put(cache_identity, turn)
                except (TypeError, ValueError):
                    self.recorder.record(
                        "cache_invalid",
                        {"cache_key": self.cache.key_for(cache_identity)},
                        parent_id=started.id,
                    )
        latency_ms = round((time.perf_counter() - before) * 1000, 3)
        payload = {
            **_turn_metadata(turn),
            "budget_remaining": budget.remaining,
            "forced_final": forced_final,
            "latency_ms": latency_ms,
            "stop_reason": turn.stop_reason,
            "turn": turn_number,
        }
        event = self.recorder.record(EventType.AGENT_TURN, payload, parent_id=started.id)
        return turn, event

    def _handle_tools(
        self,
        turn: LLMTurn,
        tools: RuntimeTools | None,
        budget: ToolBudget,
        turn_event: Event,
        *,
        execute: bool,
        guard: _RepeatGuard | None = None,
    ) -> list[LLMContent]:
        results: list[LLMContent] = []
        for index, block in enumerate(turn.content):
            if block.type != "tool_use":
                continue
            tool_use = block.tool_use
            name = tool_use.name if tool_use is not None else "<invalid>"
            tool_id = tool_use.id if tool_use is not None else f"invalid-{turn_event.seq}-{index}"
            arguments = tool_use.input if tool_use is not None else {}
            # A refused repeat costs no budget: the point is to keep calls for new evidence.
            repeated = execute and guard is not None and guard.blocked(name, arguments)
            permitted = not repeated and budget.consume()
            use_payload: dict[str, JsonValue] = {
                "budget_remaining": budget.remaining,
                "input": _safe_json(arguments),
                "permitted": permitted and execute and tools is not None,
                "requested_index": index,
                "tool_name": name,
            }
            if repeated:
                use_payload["refused"] = "repeated_result"
            use_event = self.recorder.record(
                EventType.TOOL_USE, use_payload, parent_id=turn_event.id
            )
            before = time.perf_counter()
            repeat_count = 1
            if repeated:
                output = json.dumps(
                    {
                        "error": {
                            "code": "repeated_result",
                            "message": (
                                f"{name} is refused for {_RepeatGuard.target(arguments)}: it "
                                f"kept returning the same result. {_repeat_advice(name)}"
                            ),
                        }
                    },
                    separators=(",", ":"),
                    sort_keys=True,
                )
            elif not permitted:
                output = json.dumps(
                    {"error": {"code": "budget_exhausted", "message": "tool budget exhausted"}},
                    separators=(",", ":"),
                    sort_keys=True,
                )
            elif not execute:
                output = json.dumps(
                    {"error": {"code": "not_executed", "message": "final result already present"}},
                    separators=(",", ":"),
                    sort_keys=True,
                )
            elif tools is None:
                output = json.dumps(
                    {"error": {"code": "tools_disabled", "message": "tools are disabled"}},
                    separators=(",", ":"),
                    sort_keys=True,
                )
            else:
                output = tools.execute(name, arguments)
                if guard is not None:
                    repeat_count = guard.observe(name, arguments, output)
                    output = guard.annotate(name, arguments, output, repeat_count)
            latency_ms = round((time.perf_counter() - before) * 1000, 3)
            is_error = self._is_error(output)
            result_payload: dict[str, JsonValue] = {
                "budget_remaining": budget.remaining,
                "is_error": is_error,
                "latency_ms": latency_ms,
                "output_length": len(output),
                "output_sha256": _hash_text(output),
                "tool_name": name,
            }
            if repeat_count > 1:
                result_payload["repeat_count"] = repeat_count
            result_event = self.recorder.record(
                EventType.TOOL_RESULT, result_payload, parent_id=use_event.id
            )
            if (
                tools is not None
                and tools.is_graph_read(name)
                and permitted
                and execute
            ):
                self.recorder.record(
                    EventType.GRAPH_NODE_READ,
                    {
                        "is_error": is_error,
                        "output_length": len(output),
                        "output_sha256": _hash_text(output),
                        "tool_name": name,
                    },
                    parent_id=result_event.id,
                )
            results.append(
                LLMContent(
                    type="tool_result",
                    tool_use_id=tool_id,
                    content=output,
                    is_error=is_error,
                )
            )
        return results

    @staticmethod
    def _is_error(output: str) -> bool:
        try:
            value = json.loads(output)
        except json.JSONDecodeError:
            return True
        return isinstance(value, dict) and "error" in value

    def _finish(self, result: ReviewResult, started: Event) -> ReviewResult:
        if self.finalize is not None:
            result = self.finalize(result)
        payload = result.model_dump(mode="json")
        if self.label is not None:
            payload["label"] = self.label
        result_event = self.recorder.record(
            self.result_event, payload, parent_id=started.id
        )
        completed: dict[str, JsonValue] = {
            "confidence": result.confidence,
            "finding_count": len(result.findings),
            "status": "completed",
        }
        if self.label is not None:
            completed["label"] = self.label
        if self.challenge_truncated:
            completed["challenge_truncated"] = True
        self.recorder.record(EventType.REVIEW_COMPLETED, completed, parent_id=result_event.id)
        return result

    def _record_failure(self, started: Event, exc: Exception) -> None:
        payload: dict[str, JsonValue] = {
            "error_type": type(exc).__name__,
            "reason": "runtime_error",
            "status": "failed",
        }
        if isinstance(exc, ReviewFailedError):
            payload.update(
                {"reason": exc.category, "message": str(exc), "issues": list(exc.issues)}
            )
        failed = self.recorder.record("review_failed", payload, parent_id=started.id)
        self.recorder.record(
            EventType.REVIEW_COMPLETED,
            {"error_type": type(exc).__name__, "status": "failed"},
            parent_id=failed.id,
        )
