"""FastAPI application exposing runs, events, attention, and costs."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import (
    BackgroundTasks,
    FastAPI,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator
from pydantic.alias_generators import to_camel

import speccircuit_adapters
import speccircuit_core
import speccircuit_pr_review
from speccircuit_core.behavior import BehaviorComparison, compute_comparison_content_sha
from speccircuit_core.events import Event, EventType, Recorder

from .bootstrap import AppContainer, build_container
from .config import get_settings
from .program_routes import install_program_routes
from .validation import validate_pr_url
from .verification_view import (
    build_verification_view,
    find_evidence,
    read_evidence_stream,
)

_IDENTIFIER_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"

_TERMINAL_EVENTS = {EventType.RUN_COMPLETED, EventType.RUN_FAILED}
_PENDING_RUN_STATUSES = {"queued", "running", "paused", "interrupted"}
_BEHAVIOR_COMPARISON_SUMMARY_KEYS = (
    "comparison_id",
    "content_sha",
    "base_sha",
    "head_sha",
    "status",
    "item_count",
    "counts",
    "schema_version",
    "format",
)
_SENSITIVE_KEYS = {
    "api_key",
    "access_token",
    "api_token",
    "authorization",
    "client_secret",
    "cookie",
    "credentials",
    "headers",
    "password",
    "private_key",
    "refresh_token",
    "secret",
    "session",
    "token",
}


def _validate_safe_object(value: JsonValue) -> JsonValue:
    if isinstance(value, dict):
        for key, item in value.items():
            if key.casefold() in _SENSITIVE_KEYS:
                raise ValueError("adjustments contain a sensitive field")
            _validate_safe_object(item)
    elif isinstance(value, list):
        for item in value:
            _validate_safe_object(item)
    return value


class RunSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pr_url: str = Field(min_length=1, max_length=2_048)
    force: bool = False
    # A profile to review with instead of the one the repository matches.
    review_profile: str | None = Field(
        default=None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$"
    )

    @field_validator("pr_url")
    @classmethod
    def validate_pr_url(cls, value: str) -> str:
        return validate_pr_url(value)


class LocalReviewSubmission(BaseModel):
    """Typed request for one approved, read-only local revision comparison."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        extra="forbid",
        populate_by_name=True,
        strict=True,
        str_strip_whitespace=True,
    )

    repository_path: str = Field(min_length=1, max_length=4_096)
    base_ref: str = Field(min_length=1, max_length=256)
    head_ref: str = Field(min_length=1, max_length=256)
    use_merge_base: bool = True
    force: bool = False

    @field_validator("repository_path", "base_ref", "head_ref")
    @classmethod
    def reject_control_values(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("local review values cannot contain NUL")
        return value


class LocalReviewStage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step: int
    name: str
    status: str


class LocalReviewRun(BaseModel):
    """Typed progress/result identity for an exact local review run."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        extra="forbid",
        populate_by_name=True,
    )

    schema_version: Literal[1] = 1
    run_id: str
    review_kind: Literal["local"] = "local"
    status: str
    repository_path: str
    base_ref: str
    head_ref: str
    use_merge_base: bool
    requested_base_sha: str | None = None
    base_sha: str | None = None
    head_sha: str | None = None
    stages: tuple[LocalReviewStage, ...]
    behavior_comparison: dict[str, JsonValue] | None = None
    comparison_url: str


class StepRerunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Both bounds are re-checked by PrReviewConfig.__post_init__; the ranges here match
    # so an out-of-range request is a 422 rather than a background-task crash.
    max_behavior_prompt_chars: int | None = Field(default=None, ge=1, le=1_000_000)
    max_behavior_candidates: int | None = Field(default=None, ge=1, le=64)
    # Code review only: re-review these units with this many extra tool calls each.
    boost_units: tuple[Annotated[str, Field(min_length=1, max_length=500)], ...] | None = Field(
        default=None, min_length=1, max_length=32
    )
    boost_tool_calls: int | None = Field(default=None, ge=1, le=100)

    def review_boost(self) -> dict[str, JsonValue] | None:
        if not self.boost_units or self.boost_tool_calls is None:
            return None
        return {
            "units": list(dict.fromkeys(self.boost_units)),
            "extra_tool_calls": self.boost_tool_calls,
        }

    def overrides(self) -> dict[str, int]:
        return {
            key: value
            for key, value in (
                ("max_behavior_prompt_chars", self.max_behavior_prompt_chars),
                ("max_behavior_candidates", self.max_behavior_candidates),
            )
            if value is not None
        }


class ReviewFeedbackSubmission(BaseModel):
    """Strict optimistic-concurrency payload for one comparison result."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        extra="forbid",
        populate_by_name=True,
        strict=True,
        str_strip_whitespace=True,
    )

    schema_version: Literal[1]
    comparison_id: str = Field(
        min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"
    )
    comparison_content_sha: str = Field(pattern=r"^[0-9a-f]{64}$")
    base_sha: str = Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    head_sha: str = Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    behavior_review_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$",
    )
    verdict: speccircuit_pr_review.ReviewFeedbackVerdict
    correction: str | None = Field(default=None, min_length=1, max_length=4_000)
    comment: str | None = Field(default=None, min_length=1, max_length=4_000)


class AttentionDecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["resume", "adjust", "abort"]
    adjustments: dict[str, JsonValue] | None = None
    adjustment: str | None = Field(default=None, max_length=2_000)

    @field_validator("adjustments")
    @classmethod
    def validate_adjustments(
        cls, value: dict[str, JsonValue] | None
    ) -> dict[str, JsonValue] | None:
        if value is not None:
            _validate_safe_object(value)
        return value

    @field_validator("adjustment")
    @classmethod
    def normalize_adjustment(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        return normalized or None

    def normalized_adjustments(self) -> dict[str, JsonValue]:
        if self.adjustments is not None and self.adjustment is not None:
            raise ValueError("provide adjustments or adjustment, not both")
        if self.adjustments is not None:
            return self.adjustments
        return {"note": self.adjustment} if self.adjustment is not None else {}


def _review_feedback_envelope(
    run_id: str,
    comparison: BehaviorComparison,
    feedback: Sequence[speccircuit_pr_review.ReviewFeedback],
) -> dict[str, object]:
    return {
        "schemaVersion": speccircuit_pr_review.REVIEW_FEEDBACK_SCHEMA_VERSION,
        "runId": run_id,
        "comparisonId": comparison.id,
        "comparisonContentSha": compute_comparison_content_sha(comparison),
        "baseSha": comparison.base_sha,
        "headSha": comparison.head_sha,
        "feedback": [item.model_dump(mode="json", by_alias=True) for item in feedback],
    }


def _has_active_terminal(events: Sequence[Event]) -> bool:
    """Return whether the latest execution epoch has reached a terminal event."""

    for event in reversed(events):
        event_type = str(event.type)
        if event_type in _TERMINAL_EVENTS:
            return True
        if event_type == EventType.FLOW_RESUMED:
            return False
    return False


def _behavior_step_running(container: AppContainer, run_id: str) -> bool:
    """Return whether the behavior step is executing right now."""

    return any(
        step.get("name") == speccircuit_pr_review.BEHAVIOR_STEP_NAME
        and step.get("status") == "running"
        for step in container.projections.list_steps(run_id)
    )


def _safe_failure(container: AppContainer, run_id: str, error: str) -> None:
    """Record one sanitized terminal event for the latest execution epoch."""

    events = list(container.event_store.read(run_id))
    if not _has_active_terminal(events):
        Recorder(container.event_store, run_id, "api").record(
            EventType.RUN_FAILED,
            {"error": error},
        )


def _profile_listing(container: AppContainer) -> dict[str, object]:
    """Profile names and what they match; a broken directory reports its error."""

    try:
        documents = speccircuit_pr_review.load_profiles(container.settings.review_profiles_dir)
    except speccircuit_pr_review.ReviewProfileError as error:
        return {"profiles": [], "error": str(error)}
    return {
        "profiles": [
            {
                "name": name,
                "description": document.data.get("description"),
                "match": list(document.data.get("match", [])),
                "extends": document.data.get("extends"),
                "depth": document.data.get("depth"),
            }
            for name, document in sorted(documents.items())
        ],
        "error": None,
    }


def _input_profile(inputs: Mapping[str, object]) -> str | None:
    value = inputs.get("review_profile")
    return value if isinstance(value, str) and value else None


def _pinned_head(container: AppContainer, run_id: str) -> str | None:
    step = container.projections.get_step(run_id, 1)
    payload = step.get("payload") if step is not None else None
    output = payload.get("output") if isinstance(payload, dict) else None
    head = output.get("source_revision") if isinstance(output, dict) else None
    return head if isinstance(head, str) and head else None


def _reusable_run(
    container: AppContainer, submission: RunSubmission
) -> dict[str, object] | None:
    """The earlier run a submission returns instead of starting a new one, if any.

    A non-failed run of the same pull request and profile is reused only while the pull
    request's head is the one it reviewed, so a push starts a new run (with the response
    cache on) and ``force`` keeps meaning "this head again, from scratch". A run that has
    not pinned a head yet is still collecting the newest one. When the head cannot be
    read, the newest candidate is reused rather than starting a review blind.
    """

    candidates = [
        row
        for row in container.projections.list_runs()
        if row.get("status") != "failed"
        and isinstance(row.get("inputs"), dict)
        and row["inputs"].get("pr_url") == submission.pr_url
        and _input_profile(row["inputs"]) == submission.review_profile
    ]
    if not candidates:
        return None
    current = container.pull_request_head(submission.pr_url)
    if current is None:
        return candidates[0]
    return next(
        (
            row
            for row in candidates
            if _pinned_head(container, str(row["run_id"])) in {None, current}
        ),
        None,
    )


def _start_review(
    container: AppContainer,
    run_id: str,
    pr_url: str,
    *,
    use_result_cache: bool = True,
    review_profile: str | None = None,
) -> None:
    with container.operation_lock(run_id):
        try:
            with container.managed_orchestrator(run_id) as orchestrator:
                orchestrator.start_admitted(
                    pr_url,
                    run_id=run_id,
                    use_result_cache=use_result_cache,
                    review_profile=review_profile,
                )
        except Exception:
            _safe_failure(container, run_id, "orchestrator_setup_failed")
        finally:
            container.catch_up()


def _start_local_review(
    container: AppContainer,
    run_id: str,
    repository_path: str,
    base_ref: str,
    head_ref: str,
    *,
    use_merge_base: bool,
) -> None:
    with container.operation_lock(run_id):
        try:
            with container.managed_local_orchestrator(
                run_id, repository_path
            ) as orchestrator:
                orchestrator.start_admitted(
                    repository_path,
                    base_ref,
                    head_ref,
                    use_merge_base=use_merge_base,
                    run_id=run_id,
                )
        except Exception:
            _safe_failure(container, run_id, "local_orchestrator_setup_failed")
        finally:
            container.catch_up()


def _resume_review(
    container: AppContainer,
    run_id: str,
    request_id: str,
    decision: Literal["resume", "adjust", "abort"],
    adjustments: dict[str, JsonValue],
) -> None:
    with container.operation_lock(run_id):
        try:
            with container.managed_orchestrator(run_id) as orchestrator:
                orchestrator.resume(
                    run_id,
                    decision=decision,
                    adjustments=adjustments,
                    request_id=request_id,
                )
        except Exception:
            _safe_failure(container, run_id, "orchestrator_resume_failed")
        finally:
            container.catch_up()


def _retry_review(
    container: AppContainer,
    run_id: str,
    pr_url: str,
    *,
    use_result_cache: bool,
    review_profile: str | None = None,
) -> None:
    with container.operation_lock(run_id):
        try:
            with container.managed_orchestrator(run_id) as orchestrator:
                events = list(container.event_store.read(run_id))
                if any(str(event.type) == EventType.RUN_STARTED for event in events):
                    orchestrator.continue_run(run_id)
                else:
                    orchestrator.start_admitted(
                        pr_url,
                        run_id=run_id,
                        use_result_cache=use_result_cache,
                        review_profile=review_profile,
                    )
        except Exception:
            _safe_failure(container, run_id, "orchestrator_retry_failed")
        finally:
            container.catch_up()


def _retry_local_review(
    container: AppContainer,
    run_id: str,
    repository_path: str,
    base_ref: str,
    head_ref: str,
    *,
    use_merge_base: bool,
) -> None:
    with container.operation_lock(run_id):
        try:
            with container.managed_local_orchestrator(
                run_id, repository_path
            ) as orchestrator:
                events = list(container.event_store.read(run_id))
                if any(str(event.type) == EventType.RUN_STARTED for event in events):
                    orchestrator.continue_run(run_id)
                else:
                    orchestrator.start_admitted(
                        repository_path,
                        base_ref,
                        head_ref,
                        use_merge_base=use_merge_base,
                        run_id=run_id,
                    )
        except Exception:
            _safe_failure(container, run_id, "local_orchestrator_retry_failed")
        finally:
            container.catch_up()


def _rerun_step_review(
    container: AppContainer,
    run_id: str,
    steps: Sequence[int],
    *,
    config_overrides: dict[str, int],
) -> None:
    with container.operation_lock(run_id):
        try:
            with container.managed_orchestrator(
                run_id, config_overrides=config_overrides
            ) as orchestrator:
                orchestrator.continue_run(run_id, rerun_steps=steps)
        except Exception:
            _safe_failure(container, run_id, "orchestrator_step_rerun_failed")
        finally:
            container.catch_up()


def _rerun_step_local_review(
    container: AppContainer,
    run_id: str,
    repository_path: str,
    steps: Sequence[int],
    *,
    config_overrides: dict[str, int],
) -> None:
    with container.operation_lock(run_id):
        try:
            with container.managed_local_orchestrator(
                run_id,
                repository_path,
                config_overrides=config_overrides,
            ) as orchestrator:
                orchestrator.continue_run(run_id, rerun_steps=tuple(steps))
        except Exception:
            _safe_failure(container, run_id, "local_orchestrator_step_rerun_failed")
        finally:
            container.catch_up()


def _recover_review(
    container: AppContainer,
    run_id: str,
    mode: str,
    pr_url: str,
    *,
    use_result_cache: bool,
    review_profile: str | None = None,
) -> None:
    with container.operation_lock(run_id):
        try:
            with container.managed_orchestrator(run_id) as orchestrator:
                if mode == "admitted":
                    orchestrator.start_admitted(
                        pr_url,
                        run_id=run_id,
                        use_result_cache=use_result_cache,
                        review_profile=review_profile,
                    )
                else:
                    orchestrator.continue_run(run_id)
        except Exception:
            _safe_failure(container, run_id, "orchestrator_recovery_failed")
        finally:
            container.catch_up()


def _recover_local_review(
    container: AppContainer,
    run_id: str,
    mode: str,
    repository_path: str,
    base_ref: str,
    head_ref: str,
    *,
    use_merge_base: bool,
) -> None:
    with container.operation_lock(run_id):
        try:
            with container.managed_local_orchestrator(
                run_id, repository_path
            ) as orchestrator:
                if mode == "admitted":
                    orchestrator.start_admitted(
                        repository_path,
                        base_ref,
                        head_ref,
                        use_merge_base=use_merge_base,
                        run_id=run_id,
                    )
                else:
                    orchestrator.continue_run(run_id)
        except Exception:
            _safe_failure(container, run_id, "local_orchestrator_recovery_failed")
        finally:
            container.catch_up()


def _finding_row(row: dict[str, object]) -> dict[str, object]:
    data = row.get("data")
    normalized = dict(data) if isinstance(data, dict) else {}
    body = row.get("body") or normalized.get("explanation") or normalized.get("description")
    normalized.update(
        {
            "run_id": row.get("run_id"),
            "category": row.get("category"),
            "severity": row.get("severity"),
            "file": row.get("file"),
            "lines": row.get("lines"),
            "confidence": row.get("confidence"),
            "description": body,
            "explanation": body,
            "source_event_id": row.get("source_event_id"),
            "finding_index": row.get("finding_index"),
            "data": data if isinstance(data, dict) else {},
        }
    )
    return normalized


def _run_object(container: AppContainer, row: dict[str, object]) -> dict[str, object]:
    run_id = str(row["run_id"])
    inputs = row.get("inputs")
    decoded_inputs = inputs if isinstance(inputs, dict) else {}
    steps = container.projections.list_steps(run_id)
    findings = [_finding_row(item) for item in container.projections.list_findings(run_id)]
    created_at = row.get("started_at")
    updated_at = row.get("completed_at") or next(
        (
            step.get("ended_at") or step.get("started_at")
            for step in reversed(steps)
            if step.get("ended_at") or step.get("started_at")
        ),
        created_at,
    )
    step_one = next((step for step in steps if step.get("step") == 1), {})
    step_payload = step_one.get("payload")
    step_output = step_payload.get("output") if isinstance(step_payload, dict) else None
    metadata = (
        step_output
        if decoded_inputs.get("pr_url") and isinstance(step_output, dict)
        else None
    )
    behavior_step = next(
        (
            step
            for step in steps
            if step.get("name") == speccircuit_pr_review.BEHAVIOR_STEP_NAME
            and step.get("status") == "completed"
        ),
        {},
    )
    comparison_payload = behavior_step.get("payload")
    comparison_output = (
        comparison_payload.get("output")
        if isinstance(comparison_payload, dict)
        else None
    )
    behavior_comparison = (
        {key: comparison_output[key] for key in _BEHAVIOR_COMPARISON_SUMMARY_KEYS}
        if isinstance(comparison_output, dict)
        and all(key in comparison_output for key in _BEHAVIOR_COMPARISON_SUMMARY_KEYS)
        else None
    )
    return {
        "id": run_id,
        "pr_url": decoded_inputs.get("pr_url"),
        "metadata": metadata,
        "behavior_comparison": behavior_comparison,
        "status": row.get("status"),
        "recoverable": container.is_recovery_candidate(run_id),
        "created_at": created_at,
        "updated_at": updated_at,
        "tokens_in": row.get("tokens_in", 0),
        "tokens_out": row.get("tokens_out", 0),
        "cache_read_tokens": row.get("cache_read_tokens", 0),
        "cache_write_tokens": row.get("cache_write_tokens", 0),
        "cost": row.get("cost", 0.0),
        "cost_source": row.get("cost_source"),
        "steps": steps,
        "findings": findings,
    }


def _local_run_object(
    container: AppContainer, row: dict[str, object]
) -> LocalReviewRun:
    inputs = row.get("inputs")
    decoded = inputs if isinstance(inputs, dict) else {}
    if decoded.get("review_kind") != "local":
        raise ValueError("run is not a local review")
    run_id = str(row["run_id"])
    steps = container.projections.list_steps(run_id)
    resolved_step = next(
        (step for step in steps if step.get("name") == speccircuit_pr_review.RESOLVE_STEP_NAME),
        {},
    )
    payload = resolved_step.get("payload")
    output = payload.get("output") if isinstance(payload, dict) else None
    resolved = output if isinstance(output, dict) else {}
    behavior = _run_object(container, row).get("behavior_comparison")
    return LocalReviewRun(
        run_id=run_id,
        status=str(row.get("status") or "unknown"),
        repository_path=str(decoded.get("repository_path") or ""),
        base_ref=str(decoded.get("base_ref") or ""),
        head_ref=str(decoded.get("head_ref") or ""),
        use_merge_base=bool(decoded.get("use_merge_base", True)),
        requested_base_sha=(
            str(resolved["requested_base_sha"])
            if resolved.get("requested_base_sha") is not None
            else None
        ),
        base_sha=str(resolved["base_sha"]) if resolved.get("base_sha") is not None else None,
        head_sha=str(resolved["head_sha"]) if resolved.get("head_sha") is not None else None,
        stages=tuple(
            LocalReviewStage(
                step=int(step["step"]),
                name=str(step["name"]),
                status=str(step["status"]),
            )
            for step in steps
        ),
        behavior_comparison=behavior if isinstance(behavior, dict) else None,
        comparison_url=f"/api/runs/{run_id}/behavior-comparison",
    )


def _cost_rows(container: AppContainer, run_id: str | None = None) -> list[dict[str, object]]:
    run_ids = [run_id] if run_id is not None else [
        str(row["run_id"]) for row in container.projections.list_runs()
    ]
    rows: list[dict[str, object]] = []
    for selected in run_ids:
        for row in container.projections.list_costs(selected):
            input_tokens = int(row.get("tokens_in") or 0)
            output_tokens = int(row.get("tokens_out") or 0)
            cache_read = int(row.get("cache_read_tokens") or 0)
            cache_write = int(row.get("cache_write_tokens") or 0)
            rows.append(
                {
                    "run_id": selected,
                    "step": row.get("step"),
                    "skill": row.get("skill"),
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "cache_read_tokens": cache_read,
                    "cache_write_tokens": cache_write,
                    "total_tokens": input_tokens + output_tokens + cache_read + cache_write,
                    "cost_usd": float(row.get("cost") or 0.0),
                    "cost_source": row.get("cost_source"),
                }
            )
    return rows


def create_app(container: AppContainer | None = None) -> FastAPI:
    """Create an API application around an injected or settings-built container."""

    selected = container or build_container(get_settings())

    @asynccontextmanager
    async def lifespan(_application: FastAPI) -> AsyncIterator[None]:
        try:
            selected.catch_up()
            selected.identify_recovery_candidates()
            selected.reconcile_verification()
            yield
        finally:
            selected.close()

    application = FastAPI(title="speccircuit", version="0.0.1", lifespan=lifespan)
    application.state.container = selected

    @application.exception_handler(RequestValidationError)
    async def safe_validation_error(
        _request: Request, _error: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={"detail": "Request validation failed."},
        )

    install_program_routes(application, selected)

    @application.exception_handler(speccircuit_pr_review.LegacyManifestError)
    async def retired_manifest(
        _request: Request, _error: speccircuit_pr_review.LegacyManifestError
    ) -> JSONResponse:
        # Runs started under a retired manifest stay readable; retry, re-run, and recovery
        # are supported only under the active manifest.
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"detail": "Run uses a retired flow manifest and cannot be continued."},
        )

    def health() -> dict[str, object]:
        settings = selected.settings
        return {
            "status": "ok",
            "packages": {
                "core": speccircuit_core.__version__,
                "adapters": speccircuit_adapters.__version__,
                "pr_review": speccircuit_pr_review.__version__,
            },
            "config": {
                "llm_model": settings.default_model,
                "llm_model_review": settings.review_model,
                "tool_call_budget": settings.tool_call_budget,
                "max_turns": settings.max_turns,
                "temperature": settings.temperature,
                "min_evidence_calls": settings.min_evidence_calls,
                "max_gate_retries": settings.max_gate_retries,
                "review_refutation_rounds": settings.review_refutation_rounds,
                "review_challenge_reserve_fraction": (
                    settings.review_challenge_reserve_fraction
                ),
                "review_challenge_reserve_min": settings.review_challenge_reserve_min,
                "review_repeated_result_limit": settings.review_repeated_result_limit,
                "max_blast_radius": settings.max_blast_radius,
                "max_source_files": settings.max_source_files,
                "max_dependency_depth": settings.max_dependency_depth,
                "max_behavior_candidates": settings.max_behavior_candidates,
                "max_behavior_prompt_chars": settings.max_behavior_prompt_chars,
                "priced_models": list(settings.rate_card().models),
            },
            "review_ready": selected.review_ready,
            "local_review_ready": selected.local_review_ready,
            "demo_mode": selected.demo_mode,
            "unavailability_reason": selected.unavailability_reason,
            "local_unavailability_reason": selected.local_unavailability_reason,
            "pr_host_allowlist": {
                "source": settings.pr_host_allowlist_source,
                "hosts": list(settings.effective_allowed_pr_hosts),
            },
            "verification": {
                "mode": selected.verification_mode,
                "sandbox_ready": selected.verification_ready,
                "unavailability_reason": selected.verification_unavailability_reason,
                "blocking_repositories": list(settings.verification_blocking_repositories),
                "profile": (
                    None
                    if selected.verification is None
                    else {
                        "id": selected.verification.profile.profile_id,
                        "version": selected.verification.profile.version,
                        "digest": selected.verification.profile.digest(),
                    }
                ),
                "policy": (
                    None
                    if selected.verification is None
                    else {
                        "id": selected.verification.policy.policy_id,
                        "version": selected.verification.policy.version,
                        "digest": selected.verification.policy.digest(),
                    }
                ),
                "image_digest": (
                    None
                    if selected.verification is None
                    else selected.verification.environment.image_digest
                ),
                "graphical_drakon_enabled": settings.graphical_drakon_enabled,
                "authority": "evidence_only",
            },
        }

    application.add_api_route("/health", health, methods=["GET"])
    application.add_api_route("/api/health", health, methods=["GET"])

    @application.get("/api/runs")
    def list_runs() -> list[dict[str, object]]:
        selected.catch_up()
        return [_run_object(selected, row) for row in selected.projections.list_runs()]

    @application.post(
        "/api/local-reviews",
        status_code=status.HTTP_202_ACCEPTED,
        response_model=LocalReviewRun,
    )
    def submit_local_review(
        submission: LocalReviewSubmission,
        background_tasks: BackgroundTasks,
    ) -> LocalReviewRun:
        try:
            repository = selected.local_repository(submission.repository_path)
        except (speccircuit_adapters.LocalGitError, ValueError) as error:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Local repository path is not allowed.",
            ) from error
        repository_path = str(repository.root)
        try:
            base_sha = repository.resolve_ref(submission.base_ref)
            head_sha = repository.resolve_ref(submission.head_ref)
        except speccircuit_adapters.LocalGitError as error:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Local review refs could not be resolved.",
            ) from error
        if not selected.local_review_ready:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    selected.local_unavailability_reason
                    or "Local review service unavailable."
                ),
            )
        inputs = {
            "review_kind": "local",
            "repository_path": repository_path,
            "base_ref": base_sha,
            "head_ref": head_sha,
            "use_merge_base": submission.use_merge_base,
        }
        with selected.admission_lock():
            selected.catch_up()
            if not submission.force:
                for existing in selected.projections.list_runs():
                    if existing.get("status") == "failed":
                        continue
                    if existing.get("inputs") == inputs:
                        return _local_run_object(selected, existing)
            run_id = str(uuid4())
            Recorder(selected.event_store, run_id, "api").record(
                EventType.RUN_ADMITTED,
                {"flow_name": speccircuit_pr_review.LOCAL_FLOW_NAME, "inputs": inputs},
            )
            selected.catch_up()
            background_tasks.add_task(
                _start_local_review,
                selected,
                run_id,
                repository_path,
                base_sha,
                head_sha,
                use_merge_base=submission.use_merge_base,
            )
            row = selected.projections.get_run(run_id)
            if row is None:
                raise RuntimeError("durable local run admission did not project")
            return _local_run_object(selected, row)

    @application.get(
        "/api/local-reviews/{run_id}", response_model=LocalReviewRun
    )
    def get_local_review(run_id: str) -> LocalReviewRun:
        selected.catch_up()
        row = selected.projections.get_run(run_id)
        inputs = row.get("inputs") if row is not None else None
        if row is None or not isinstance(inputs, dict) or inputs.get("review_kind") != "local":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Local review not found.",
            )
        return _local_run_object(selected, row)

    @application.post("/api/runs", status_code=status.HTTP_202_ACCEPTED)
    def submit_run(
        submission: RunSubmission,
        background_tasks: BackgroundTasks,
    ) -> dict[str, object]:
        try:
            validate_pr_url(
                submission.pr_url,
                allowed_hosts=selected.settings.effective_allowed_pr_hosts,
            )
        except ValueError as error:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Pull request URL is not allowed.",
            ) from error
        with selected.admission_lock():
            selected.catch_up()
            if not submission.force:
                reusable = _reusable_run(selected, submission)
                if reusable is not None:
                    return _run_object(selected, reusable)
            if not selected.review_ready:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=selected.unavailability_reason or "Review service unavailable.",
                )
            if submission.review_profile and submission.review_profile not in {
                profile["name"] for profile in _profile_listing(selected)["profiles"]
            }:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Review profile {submission.review_profile} does not exist.",
                )
            run_id = str(uuid4())
            use_result_cache = not submission.force
            Recorder(selected.event_store, run_id, "api").record(
                EventType.RUN_ADMITTED,
                {
                    "flow_name": speccircuit_pr_review.PR_REVIEW_FLOW_NAME,
                    "inputs": {
                        "pr_url": submission.pr_url,
                        "use_result_cache": use_result_cache,
                        **(
                            {"review_profile": submission.review_profile}
                            if submission.review_profile
                            else {}
                        ),
                    },
                },
            )
            selected.catch_up()
            background_tasks.add_task(
                _start_review,
                selected,
                run_id,
                submission.pr_url,
                use_result_cache=use_result_cache,
                review_profile=submission.review_profile,
            )
            row = selected.projections.get_run(run_id)
            if row is None:
                raise RuntimeError("durable run admission did not project")
            return _run_object(selected, row)

    @application.post("/api/runs/{run_id}/retry", status_code=status.HTTP_202_ACCEPTED)
    def retry_run(
        run_id: str,
        background_tasks: BackgroundTasks,
    ) -> dict[str, object]:
        selected.catch_up()
        row = selected.projections.get_run(run_id)
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found.")
        if row.get("status") != "failed" or row.get("error") == "aborted_by_human":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Only a failed run can be retried.",
            )
        inputs = row.get("inputs")
        decoded_inputs = inputs if isinstance(inputs, dict) else {}
        is_local = decoded_inputs.get("review_kind") == "local"
        ready = selected.local_review_ready if is_local else selected.review_ready
        unavailable = (
            selected.local_unavailability_reason
            if is_local
            else selected.unavailability_reason
        )
        if not ready:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=unavailable or "Review service unavailable.",
            )
        repository_path = str(decoded_inputs.get("repository_path") or "")
        with selected.operation_lock(run_id):
            manager = (
                selected.managed_local_orchestrator(run_id, repository_path)
                if is_local
                else selected.managed_orchestrator(run_id)
            )
            with manager as orchestrator:
                orchestrator.begin_retry(run_id)
            selected.catch_up()
        if is_local:
            background_tasks.add_task(
                _retry_local_review,
                selected,
                run_id,
                repository_path,
                str(decoded_inputs.get("base_ref") or ""),
                str(decoded_inputs.get("head_ref") or ""),
                use_merge_base=bool(decoded_inputs.get("use_merge_base", True)),
            )
        else:
            background_tasks.add_task(
                _retry_review,
                selected,
                run_id,
                str(decoded_inputs.get("pr_url") or ""),
                use_result_cache=bool(decoded_inputs.get("use_result_cache", True)),
                review_profile=_input_profile(decoded_inputs),
            )
        updated = selected.projections.get_run(run_id) or row
        return (
            _local_run_object(selected, updated).model_dump(mode="json", by_alias=True)
            if is_local
            else _run_object(selected, updated)
        )

    @application.post(
        "/api/runs/{run_id}/steps/{step_name}/rerun",
        status_code=status.HTTP_202_ACCEPTED,
    )
    def rerun_step(
        run_id: str,
        step_name: str,
        body: StepRerunBody,
        background_tasks: BackgroundTasks,
    ) -> dict[str, object]:
        """Re-execute one already-completed step: the behavior comparison when its artifact
        reported a failure, or the code review for named units with extra tool calls."""

        selected.catch_up()
        row = selected.projections.get_run(run_id)
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found.")
        review = step_name == speccircuit_pr_review.CODE_REVIEW_STEP_NAME
        if step_name != speccircuit_pr_review.BEHAVIOR_STEP_NAME and not review:
            # Steps 1-3 feed later steps their artifacts.
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Only the behavior comparison and code review steps can be re-run.",
            )
        boost = body.review_boost()
        if review and (boost is None or body.overrides()):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="A code review re-run takes boost_units and boost_tool_calls only.",
            )
        if not review and (body.boost_units or body.boost_tool_calls is not None):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="boost_units and boost_tool_calls apply to the code review step only.",
            )
        if row.get("status") not in {"completed", "failed"}:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Only a terminal run can re-run a step.",
            )
        if row.get("error") == "aborted_by_human":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An aborted run cannot re-run a step.",
            )
        inputs = row.get("inputs")
        decoded_inputs = inputs if isinstance(inputs, dict) else {}
        is_local = decoded_inputs.get("review_kind") == "local"
        ready = selected.local_review_ready if is_local else selected.review_ready
        unavailable = (
            selected.local_unavailability_reason
            if is_local
            else selected.unavailability_reason
        )
        if not ready:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=unavailable or "Review service unavailable.",
            )
        if review and is_local:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A local review has no code review step to re-run.",
            )
        overrides = body.overrides()
        # The Complete step summarizes the comparison and the findings, so leaving it
        # behind would keep quoting what this re-run replaced. Verification checks claims
        # against one review result, so a new review needs it again.
        rerun_names = (
            (
                step_name,
                speccircuit_pr_review.VERIFICATION_STEP_NAME,
                speccircuit_pr_review.COMPLETE_STEP_NAME,
            )
            if review
            else (step_name, speccircuit_pr_review.COMPLETE_STEP_NAME)
        )
        adjustments: dict[str, JsonValue] = (
            {speccircuit_pr_review.REVIEW_BOOST_KEY: boost}
            if review and boost is not None
            else {speccircuit_pr_review.BEHAVIOR_RERUN_KEY: True, **overrides}
        )
        repository_path = str(decoded_inputs.get("repository_path") or "")
        with selected.operation_lock(run_id):
            manager = (
                selected.managed_local_orchestrator(
                    run_id, repository_path, config_overrides=overrides
                )
                if is_local
                else selected.managed_orchestrator(
                    run_id, config_overrides=overrides
                )
            )
            with manager as orchestrator:
                steps = orchestrator.begin_step_rerun(
                    run_id, steps=rerun_names, adjustments=adjustments
                )
            selected.catch_up()
        if is_local:
            background_tasks.add_task(
                _rerun_step_local_review,
                selected,
                run_id,
                repository_path,
                steps,
                config_overrides=overrides,
            )
        else:
            background_tasks.add_task(
                _rerun_step_review,
                selected,
                run_id,
                steps,
                config_overrides=overrides,
            )
        updated = selected.projections.get_run(run_id) or row
        return (
            _local_run_object(selected, updated).model_dump(mode="json", by_alias=True)
            if is_local
            else _run_object(selected, updated)
        )

    @application.post("/api/runs/{run_id}/recover", status_code=status.HTTP_202_ACCEPTED)
    def recover_run(
        run_id: str,
        background_tasks: BackgroundTasks,
    ) -> dict[str, object]:
        selected.catch_up()
        row = selected.projections.get_run(run_id)
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found.")
        if not selected.is_recovery_candidate(run_id):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Run is not recoverable by this process.",
            )
        inputs = row.get("inputs")
        decoded_inputs = inputs if isinstance(inputs, dict) else {}
        is_local = decoded_inputs.get("review_kind") == "local"
        ready = selected.local_review_ready if is_local else selected.review_ready
        unavailable = (
            selected.local_unavailability_reason
            if is_local
            else selected.unavailability_reason
        )
        if not ready:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=unavailable or "Review service unavailable.",
            )
        repository_path = str(decoded_inputs.get("repository_path") or "")
        with selected.operation_lock(run_id):
            if not selected.claim_recovery(run_id):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Run recovery has already been claimed.",
                )
            try:
                manager = (
                    selected.managed_local_orchestrator(run_id, repository_path)
                    if is_local
                    else selected.managed_orchestrator(run_id)
                )
                with manager as orchestrator:
                    mode = orchestrator.begin_recovery(run_id)
                selected.catch_up()
            except Exception:
                selected.restore_recovery_candidate(run_id)
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Run cannot be recovered safely.",
                ) from None
        if is_local:
            background_tasks.add_task(
                _recover_local_review,
                selected,
                run_id,
                mode,
                repository_path,
                str(decoded_inputs.get("base_ref") or ""),
                str(decoded_inputs.get("head_ref") or ""),
                use_merge_base=bool(decoded_inputs.get("use_merge_base", True)),
            )
        else:
            background_tasks.add_task(
                _recover_review,
                selected,
                run_id,
                mode,
                str(decoded_inputs.get("pr_url") or ""),
                use_result_cache=bool(decoded_inputs.get("use_result_cache", True)),
                review_profile=_input_profile(decoded_inputs),
            )
        updated = selected.projections.get_run(run_id) or row
        return (
            _local_run_object(selected, updated).model_dump(mode="json", by_alias=True)
            if is_local
            else _run_object(selected, updated)
        )

    @application.get("/api/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, object]:
        selected.catch_up()
        row = selected.projections.get_run(run_id)
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found.")
        return _run_object(selected, row)

    @application.get("/api/runs/{run_id}/behavior-comparison")
    def get_behavior_comparison(run_id: str) -> dict[str, object]:
        selected.catch_up()
        row = selected.projections.get_run(run_id)
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found.")
        try:
            with speccircuit_pr_review.PrReviewArtifactStore(
                selected.database_path
            ) as artifacts:
                comparison = artifacts.load_behavior_comparison(run_id)
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Behavior comparison artifact is invalid.",
            ) from None

        # A re-run deletes the artifact and writes the replacement at the very end of the
        # step, so mid-flight the store still holds the previous epoch's comparison.
        # Serving it would present a superseded failure as the current result.
        if _behavior_step_running(selected, run_id):
            return {"state": "pending", "runId": run_id, "comparison": None}

        if comparison is None:
            state = (
                "pending"
                if row.get("status") in _PENDING_RUN_STATUSES
                else "not_analyzed"
            )
            return {"state": state, "runId": run_id, "comparison": None}

        state = "failed" if comparison.status == "failed" else "available"
        return {
            "state": state,
            "runId": run_id,
            "comparison": comparison.model_dump(mode="json", by_alias=True),
        }

    def _verification_view(run_id: str) -> dict[str, object]:
        selected.catch_up()
        row = selected.projections.get_run(run_id)
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found.")
        comparison = None
        try:
            with speccircuit_pr_review.PrReviewArtifactStore(selected.database_path) as artifacts:
                comparison = artifacts.load_behavior_comparison(run_id)
        except Exception:
            comparison = None
        store = selected.verification_store()
        try:
            return build_verification_view(
                run_id=run_id,
                steps=selected.projections.list_steps(run_id),
                store=store,
                comparison=comparison,
                mode=selected.verification_mode,
                sandbox_ready=selected.verification_ready,
                sandbox_reason=selected.verification_unavailability_reason,
                graphical_drakon_enabled=selected.settings.graphical_drakon_enabled,
            )
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Verification records are invalid.",
            ) from None
        finally:
            store.close()

    @application.get("/api/runs/{run_id}/verification")
    def get_verification(run_id: str) -> dict[str, object]:
        """Exact evidence, claim-support, scoped gate, and provenance records for a run."""

        return _verification_view(run_id)

    @application.get("/api/runs/{run_id}/verification/text")
    def get_verification_text(run_id: str) -> dict[str, object]:
        """Deterministic ``drakon_verification_text_v1`` projections; renderer-free."""

        view = _verification_view(run_id)
        return {
            "runId": run_id,
            "state": view["state"],
            "decisionDigest": view["decisionDigest"],
            "textProjections": view["textProjections"],
            "authority": "evidence_only",
        }

    @application.get("/api/runs/{run_id}/verification/evidence/{evidence_id}/{stream}")
    def get_verification_evidence_stream(
        run_id: str,
        evidence_id: Annotated[str, Field(pattern=_IDENTIFIER_PATTERN)],
        stream: Literal["stdout", "stderr", "report"],
        report_index: Annotated[int, Query(ge=0, le=15)] = 0,
    ) -> dict[str, object]:
        """Bounded, decoded view of one retained raw evidence artifact."""

        selected.catch_up()
        if selected.projections.get_run(run_id) is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found.")
        store = selected.verification_store()
        try:
            evidence = find_evidence(store, run_id, evidence_id)
        finally:
            store.close()
        if evidence is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Evidence not found."
            )
        return read_evidence_stream(
            artifact_root=selected.settings.verification_artifact_root,
            run_id=run_id,
            evidence=evidence,
            stream=stream,
            report_index=report_index,
            max_bytes=selected.settings.verification_evidence_view_max_bytes,
        )

    @application.post(
        "/api/runs/{run_id}/verification/cancel", status_code=status.HTTP_202_ACCEPTED
    )
    def cancel_verification(run_id: str) -> dict[str, object]:
        """Persist cancellation intent for live attempts, then signal the executor."""

        selected.catch_up()
        if selected.projections.get_run(run_id) is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found.")
        with selected.operation_lock(run_id):
            outcome = selected.cancel_verification(run_id)
        selected.catch_up()
        return {"runId": run_id, **outcome}

    @application.get("/api/runs/{run_id}/behavior-comparison/feedback")
    def get_behavior_comparison_feedback(run_id: str) -> dict[str, object]:
        selected.catch_up()
        if selected.projections.get_run(run_id) is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found.")
        with selected.operation_lock(run_id):
            if _behavior_step_running(selected, run_id):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Behavior comparison is being replaced.",
                )
            try:
                with speccircuit_pr_review.PrReviewArtifactStore(
                    selected.database_path
                ) as artifacts:
                    comparison = artifacts.load_behavior_comparison(run_id)
                    if comparison is None:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail="Behavior comparison is not available.",
                        )
                    content_sha = compute_comparison_content_sha(comparison)
                    feedback = artifacts.list_review_feedback(
                        run_id,
                        comparison.id,
                        content_sha,
                        comparison.base_sha,
                        comparison.head_sha,
                    )
            except HTTPException:
                raise
            except Exception:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Behavior feedback artifact is invalid.",
                ) from None
        return _review_feedback_envelope(run_id, comparison, feedback)

    @application.post(
        "/api/runs/{run_id}/behavior-comparison/feedback",
        status_code=status.HTTP_201_CREATED,
    )
    def submit_behavior_comparison_feedback(
        run_id: str, body: ReviewFeedbackSubmission
    ) -> dict[str, object]:
        selected.catch_up()
        if selected.projections.get_run(run_id) is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found.")
        with selected.operation_lock(run_id):
            if _behavior_step_running(selected, run_id):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Behavior comparison is being replaced.",
                )
            try:
                with speccircuit_pr_review.PrReviewArtifactStore(
                    selected.database_path
                ) as artifacts:
                    comparison = artifacts.load_behavior_comparison(run_id)
                    if comparison is None:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail="Behavior comparison is not available.",
                        )
                    content_sha = compute_comparison_content_sha(comparison)
                    requested_identity = (
                        body.comparison_id,
                        body.comparison_content_sha,
                        body.base_sha,
                        body.head_sha,
                    )
                    current_identity = (
                        comparison.id,
                        content_sha,
                        comparison.base_sha,
                        comparison.head_sha,
                    )
                    if requested_identity != current_identity:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail=(
                                "Behavior comparison changed; reload before submitting feedback."
                            ),
                        )
                    behavior_ids = {item.id for item in comparison.behaviors}
                    if (
                        body.behavior_review_id is not None
                        and body.behavior_review_id not in behavior_ids
                    ):
                        raise HTTPException(
                            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="Behavior review does not belong to this comparison.",
                        )
                    submitted = speccircuit_pr_review.create_review_feedback(
                        run_id=run_id,
                        comparison=comparison,
                        behavior_review_id=body.behavior_review_id,
                        verdict=body.verdict,
                        correction=body.correction,
                        comment=body.comment,
                    )
                    artifacts.save_review_feedback(submitted)
                    feedback = artifacts.list_review_feedback(
                        run_id,
                        comparison.id,
                        content_sha,
                        comparison.base_sha,
                        comparison.head_sha,
                    )
            except HTTPException:
                raise
            except Exception:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Behavior feedback could not be persisted.",
                ) from None
        return _review_feedback_envelope(run_id, comparison, feedback)

    @application.get("/api/runs/{run_id}/events")
    def get_events(
        run_id: str,
        after_seq: Annotated[int, Query(ge=0)] = 0,
    ) -> list[dict[str, object]]:
        if not selected.event_store.read(run_id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found.")
        return [
            event.model_dump(mode="json")
            for event in selected.event_store.read(run_id, after_seq=after_seq)
        ]

    @application.websocket("/api/runs/{run_id}/events")
    async def websocket_events(
        websocket: WebSocket,
        run_id: str,
        after_seq: Annotated[int, Query(ge=0)] = 0,
    ) -> None:
        await websocket.accept()
        if not await asyncio.to_thread(selected.event_store.read, run_id):
            await websocket.close(code=4404, reason="Run not found")
            return
        cursor = after_seq
        try:
            while True:
                events = await asyncio.to_thread(selected.event_store.read, run_id, cursor)
                for event in events:
                    await websocket.send_json(event.model_dump(mode="json"))
                    cursor = event.seq
                existing = await asyncio.to_thread(selected.event_store.read, run_id)
                if _has_active_terminal(existing):
                    await websocket.close(code=1000)
                    return
                await asyncio.sleep(0.05)
        except WebSocketDisconnect:
            return

    @application.get("/api/review-profiles")
    def list_review_profiles() -> dict[str, object]:
        """The operator's review profiles, for picking one when submitting a run."""

        return _profile_listing(selected)

    @application.get("/api/attention")
    def list_attention(
        queue_status: Annotated[
            Literal["open", "resolved", "all"], Query(alias="status")
        ] = "open",
    ) -> list[dict[str, object]]:
        selected.catch_up()
        return selected.projections.list_attention(
            status=None if queue_status == "all" else queue_status
        )

    @application.post(
        "/api/attention/{request_id}/decision",
        status_code=status.HTTP_202_ACCEPTED,
    )
    def decide_attention(
        request_id: str,
        body: AttentionDecisionBody,
        background_tasks: BackgroundTasks,
    ) -> dict[str, object]:
        selected.catch_up()
        attention = selected.projections.get_attention(request_id)
        if attention is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Attention request not found.",
            )
        if attention.get("status") != "open":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Attention request is already resolved.",
            )
        if not selected.review_ready:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=selected.unavailability_reason or "Review service unavailable.",
            )
        try:
            adjustments = body.normalized_adjustments()
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(exc),
            ) from None
        run_id = str(attention["run_id"])
        background_tasks.add_task(
            _resume_review,
            selected,
            run_id,
            request_id,
            body.decision,
            adjustments,
        )
        return {
            "status": "accepted",
            "request_id": request_id,
            "run_id": run_id,
            "decision": body.decision,
        }

    @application.get("/api/cost")
    def aggregate_cost() -> dict[str, object]:
        selected.catch_up()
        rows = _cost_rows(selected)
        return {"rows": rows, "total_usd": sum(float(row["cost_usd"]) for row in rows)}

    @application.get("/api/runs/{run_id}/cost")
    def run_cost(run_id: str) -> dict[str, object]:
        selected.catch_up()
        if selected.projections.get_run(run_id) is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found.")
        rows = _cost_rows(selected, run_id)
        return {"rows": rows, "total_usd": sum(float(row["cost_usd"]) for row in rows)}

    return application


app = create_app()
