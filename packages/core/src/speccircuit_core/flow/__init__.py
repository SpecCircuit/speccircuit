"""Durable synchronous flow definitions and execution."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from speccircuit_core.events import Event, EventStore, EventType, Recorder
from speccircuit_core.policy import AttentionPolicy, PauseFlow

# Generic bound on persisted flow manifests; not tied to any one product phase.
MAX_FLOW_STEPS = 12


class StepOutcome(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    status: Literal["completed", "skipped"] = "completed"
    output: dict[str, JsonValue] = Field(default_factory=dict)
    reason: str | None = None

    @classmethod
    def skipped(cls, reason: str) -> StepOutcome:
        return cls(status="skipped", reason=reason)


@dataclass(slots=True)
class FlowContext:
    run_id: str
    inputs: dict[str, JsonValue]
    recorder: Recorder
    policy: AttentionPolicy
    step: int = 0
    step_name: str = ""
    outputs: dict[str, dict[str, JsonValue]] = field(default_factory=dict)
    adjustments: dict[str, JsonValue] = field(default_factory=dict)


type StepCallable = Callable[[FlowContext], StepOutcome | Mapping[str, JsonValue] | None]


@dataclass(frozen=True, slots=True)
class FlowStep:
    name: str
    run: StepCallable | None = None
    skipped_reason: str | None = None

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("step name must not be empty")
        if self.run is None and self.skipped_reason is None:
            raise ValueError("a flow step needs a callable or skipped_reason")


@dataclass(frozen=True, slots=True)
class FlowDefinition:
    name: str
    steps: tuple[FlowStep, ...]

    def __post_init__(self) -> None:
        if not self.name or not self.steps:
            raise ValueError("flow definition needs a name and at least one step")
        if len(self.steps) > MAX_FLOW_STEPS:
            raise ValueError(f"flows support at most {MAX_FLOW_STEPS} steps")


@dataclass(frozen=True, slots=True)
class FlowResult:
    run_id: str
    status: Literal["completed", "failed", "paused", "aborted"]
    request_id: str | None = None
    failed_step: int | None = None


def _step_failure(number: int, name: str, error: Exception) -> dict[str, JsonValue]:
    """Describe a failed step without recording the exception message.

    A message can carry provider or model text. Only an exception's own sanitized
    ``category`` label and location-only ``issues`` are copied.
    """
    payload: dict[str, JsonValue] = {
        "step": number,
        "name": name,
        "error_type": type(error).__name__,
    }
    category = getattr(error, "category", None)
    if isinstance(category, str):
        payload["category"] = category
    issues = getattr(error, "issues", None)
    if isinstance(issues, tuple) and all(isinstance(issue, str) for issue in issues):
        payload["issues"] = list(issues)
    return payload


class FlowEngine:
    """Executes steps and reconstructs progress from the event stream on resume."""

    def __init__(self, event_store: EventStore, policy: AttentionPolicy | None = None) -> None:
        self.event_store = event_store
        self.policy = policy or AttentionPolicy()

    def start(
        self,
        definition: FlowDefinition,
        inputs: Mapping[str, JsonValue] | None = None,
        *,
        run_id: str | None = None,
    ) -> FlowResult:
        selected_run_id = run_id or str(uuid4())
        if self.event_store.read(selected_run_id):
            raise ValueError(f"run already exists: {selected_run_id}")
        self._record_started(definition, selected_run_id, dict(inputs or {}))
        return self._execute(definition, selected_run_id)

    def start_admitted(
        self,
        definition: FlowDefinition,
        inputs: Mapping[str, JsonValue],
        *,
        run_id: str,
    ) -> FlowResult:
        """Start one durably admitted run without recording admission twice."""

        selected_inputs = dict(inputs)
        events = list(self.event_store.read(run_id))
        admissions = [
            event for event in events if str(event.type) == EventType.RUN_ADMITTED
        ]
        if len(admissions) != 1 or any(
            str(event.type) == EventType.RUN_STARTED for event in events
        ):
            raise ValueError("run is not an unstarted admission")
        admitted = admissions[0]
        if admitted.payload.get("flow_name") != definition.name or dict(
            admitted.payload.get("inputs", {})
        ) != selected_inputs:
            raise ValueError("admitted run inputs do not match the requested execution")
        self._record_started(definition, run_id, selected_inputs)
        return self._execute(definition, run_id)

    def begin_recovery(
        self,
        run_id: str,
        *,
        definition: FlowDefinition | None = None,
    ) -> Literal["admitted", "running"]:
        """Record recovery after validating a started run's persisted manifest."""

        events = list(self.event_store.read(run_id))
        if not events:
            raise ValueError(f"unknown run: {run_id}")
        if self._terminal_result(run_id, events) is not None:
            raise ValueError("terminal runs cannot be recovered")
        if self._open_request(events) is not None:
            raise ValueError("paused runs must use the attention workflow")
        if any(str(event.type) == EventType.RUN_STARTED for event in events):
            if definition is None:
                raise ValueError("flow definition is required to recover a started run")
            self._validate_definition(definition, events)
            Recorder(self.event_store, run_id, "flow").record(
                EventType.FLOW_RESUMED,
                {"decision": "restart_recovery"},
            )
            return "running"
        if str(events[0].type) == EventType.RUN_ADMITTED:
            return "admitted"
        raise ValueError(f"run is not durably admitted: {run_id}")

    def begin_retry(
        self,
        run_id: str,
        *,
        definition: FlowDefinition | None = None,
    ) -> int | None:
        """Mark a failed run as retrying and return its failed step.

        Records ``FLOW_RESUMED`` so the run projection flips back to ``running``
        immediately, before any step re-executes. Validates that the run exists and
        is ``failed``; completed, aborted, and paused runs are rejected. Callers that
        will execute a started run should supply its definition so compatibility is
        checked before the status mutation.
        """

        events = list(self.event_store.read(run_id))
        if not events:
            raise ValueError(f"unknown run: {run_id}")
        terminal = self._terminal_result(run_id, events)
        if terminal is None:
            raise ValueError("only a terminal run can be retried")
        if terminal.status != "failed":
            raise ValueError(f"cannot retry a {terminal.status} run")
        if definition is not None and any(
            str(event.type) == EventType.RUN_STARTED for event in events
        ):
            self._validate_definition(definition, events)
        recorder = Recorder(self.event_store, run_id, "flow")
        recorder.record(
            EventType.FLOW_RESUMED,
            {"decision": "retry", "failed_step": terminal.failed_step},
        )
        return terminal.failed_step

    def begin_step_rerun(
        self,
        run_id: str,
        *,
        steps: Sequence[int],
        definition: FlowDefinition | None = None,
        adjustments: Mapping[str, JsonValue] | None = None,
    ) -> tuple[int, ...]:
        """Flip a terminal run back to running so specific steps re-execute.

        Unlike ``begin_retry`` this accepts a ``completed`` run: a step whose callable
        returned normally records ``STEP_COMPLETED`` even when the artifact it produced
        reports its own failure, so the run reads as clean while one step needs redoing.
        Aborted runs and runs with an open attention request are still rejected.

        Any ``adjustments`` are recorded as a ``HUMAN_DECISION`` so ``_latest_adjustments``
        surfaces them to the re-executed step.
        """

        selected = tuple(dict.fromkeys(steps))
        if not selected:
            raise ValueError("at least one step must be selected for re-run")
        events = list(self.event_store.read(run_id))
        if not events:
            raise ValueError(f"unknown run: {run_id}")
        terminal = self._terminal_result(run_id, events)
        if terminal is None:
            raise ValueError("only a terminal run can re-run a step")
        if terminal.status not in {"completed", "failed"}:
            raise ValueError(f"cannot re-run a step of a {terminal.status} run")
        if self._open_request(events) is not None:
            raise ValueError("paused runs must use the attention workflow")
        if definition is not None:
            self._validate_definition(definition, events)
            if any(number < 1 or number > len(definition.steps) for number in selected):
                raise ValueError("step is outside the flow definition")
        recorder = Recorder(self.event_store, run_id, "flow")
        if adjustments:
            recorder.record(
                EventType.HUMAN_DECISION,
                {"decision": "step_rerun", "adjustments": dict(adjustments)},
            )
        recorder.record(
            EventType.FLOW_RESUMED,
            {"decision": "step_rerun", "steps": list(selected)},
        )
        return selected

    def continue_run(
        self,
        definition: FlowDefinition,
        run_id: str,
        *,
        rerun_steps: Sequence[int] | None = None,
    ) -> FlowResult:
        """Resume execution of a run already marked running by ``begin_retry``.

        Skips completed/skipped steps and replays their persisted outputs, so only the
        failed step onward re-executes. Records no ``FLOW_RESUMED`` of its own. Steps in
        ``rerun_steps`` re-execute even though they already completed.
        """

        return self._execute(definition, run_id, rerun_steps=rerun_steps)

    def retry(self, definition: FlowDefinition, run_id: str) -> FlowResult:
        """Re-run a failed run from its failed step, reusing completed-step artifacts.

        Steps that recorded ``STEP_COMPLETED``/``STEP_SKIPPED`` are skipped and their
        persisted outputs replayed, so only the failed step onward re-executes. Only a
        ``failed`` run may be retried; completed, aborted, and paused runs are rejected.
        """

        self.begin_retry(run_id, definition=definition)
        return self.continue_run(definition, run_id)

    def resume(
        self,
        definition: FlowDefinition,
        run_id: str,
        *,
        decision: Literal["resume", "adjust", "abort"] | None = None,
        adjustments: Mapping[str, JsonValue] | None = None,
        request_id: str | None = None,
        rerun_steps: Sequence[int] = (),
    ) -> FlowResult:
        """Resolve the open attention request and continue the run.

        ``rerun_steps`` re-executes steps that already completed, for a caller whose
        inputs to them changed while the run was paused. They are recorded on
        ``FLOW_RESUMED``, so an interrupted re-run still repeats them on recovery.
        """

        events = list(self.event_store.read(run_id))
        if not events:
            raise ValueError(f"unknown run: {run_id}")
        terminal = self._terminal_result(run_id, events)
        if terminal is not None:
            return terminal
        self._validate_definition(definition, events)
        selected = tuple(dict.fromkeys(rerun_steps))
        if any(number < 1 or number > len(definition.steps) for number in selected):
            raise ValueError("step is outside the flow definition")
        recorder = Recorder(self.event_store, run_id, "attention_policy")
        open_request = self._open_request(events)
        if open_request is not None:
            if decision is None:
                return FlowResult(run_id, "paused", request_id=open_request)
            if request_id is not None and request_id != open_request:
                raise ValueError("request_id does not match the open attention request")
            resolved = self.policy.decide(
                recorder,
                open_request,
                decision,
                adjustments=adjustments,
            )
            if resolved.decision == "abort":
                recorder.record(EventType.RUN_FAILED, {"error": "aborted_by_human"})
                return FlowResult(run_id, "aborted")
            resumed: dict[str, JsonValue] = {
                "request_id": resolved.request_id,
                "decision": resolved.decision,
            }
            if selected:
                resumed["rerun_steps"] = list(selected)
            recorder.record(EventType.FLOW_RESUMED, resumed)
        elif decision is not None:
            raise ValueError("run has no open attention request")
        elif selected:
            raise ValueError("steps can only be re-run when resolving an attention request")
        return self._execute(definition, run_id)

    def _record_started(
        self,
        definition: FlowDefinition,
        run_id: str,
        inputs: dict[str, JsonValue],
    ) -> None:
        Recorder(self.event_store, run_id, "flow").record(
            EventType.RUN_STARTED,
            {
                "flow_name": definition.name,
                "inputs": inputs,
                "step_names": [step.name for step in definition.steps],
            },
        )

    def _execute(
        self,
        definition: FlowDefinition,
        run_id: str,
        *,
        rerun_steps: Sequence[int] | None = None,
    ) -> FlowResult:
        events = list(self.event_store.read(run_id))
        started = self._validate_definition(definition, events)
        completed: set[int] = set()
        for event in events:
            event_type = str(event.type)
            if event_type in {EventType.STEP_COMPLETED, EventType.STEP_SKIPPED}:
                completed.add(int(event.payload["step"]))
            elif event_type == EventType.FLOW_RESUMED:
                completed.difference_update(
                    int(step) for step in event.payload.get("rerun_steps", ())
                )
        completed -= frozenset(rerun_steps or ())
        outputs = {
            str(event.payload["name"]): dict(event.payload.get("output", {}))
            for event in events
            if str(event.type) == EventType.STEP_COMPLETED
        }
        adjustments = self._latest_adjustments(events)
        recorder = Recorder(self.event_store, run_id, "flow")
        context = FlowContext(
            run_id=run_id,
            inputs=dict(started.payload.get("inputs", {})),
            recorder=recorder,
            policy=self.policy,
            outputs=outputs,
            adjustments=adjustments,
        )
        for number, step in enumerate(definition.steps, start=1):
            if number in completed:
                continue
            context.step = number
            context.step_name = step.name
            recorder.record(EventType.STEP_STARTED, {"step": number, "name": step.name})
            try:
                if step.skipped_reason is not None:
                    outcome = StepOutcome.skipped(step.skipped_reason)
                else:
                    raw = step.run(context)  # type: ignore[misc]
                    if raw is None:
                        outcome = StepOutcome()
                    elif isinstance(raw, StepOutcome):
                        outcome = raw
                    else:
                        outcome = StepOutcome(output=dict(raw))
            except PauseFlow as pause:
                recorder.record(
                    EventType.FLOW_PAUSED,
                    {
                        "request_id": pause.request_id,
                        "reason": pause.reason,
                        "step": number,
                    },
                )
                return FlowResult(run_id, "paused", request_id=pause.request_id)
            except Exception as error:
                recorder.record(EventType.STEP_FAILED, _step_failure(number, step.name, error))
                recorder.record(
                    EventType.RUN_FAILED,
                    {"error": "step_failed", "failed_step": number},
                )
                return FlowResult(run_id, "failed", failed_step=number)
            if outcome.status == "skipped":
                recorder.record(
                    EventType.STEP_SKIPPED,
                    {"step": number, "name": step.name, "reason": outcome.reason or "skipped"},
                )
            else:
                recorder.record(
                    EventType.STEP_COMPLETED,
                    {"step": number, "name": step.name, "output": outcome.output},
                )
                context.outputs[step.name] = outcome.output
        recorder.record(EventType.RUN_COMPLETED, {"flow_name": definition.name})
        return FlowResult(run_id, "completed")

    def open_request(self, run_id: str) -> str | None:
        """The run's unresolved attention request, if it is paused on one."""

        return self._open_request(list(self.event_store.read(run_id)))

    @staticmethod
    def _validate_definition(definition: FlowDefinition, events: list[Event]) -> Event:
        started = next(
            (event for event in events if str(event.type) == EventType.RUN_STARTED),
            None,
        )
        expected_steps = [step.name for step in definition.steps]
        if (
            started is None
            or started.payload.get("flow_name") != definition.name
            or started.payload.get("step_names") != expected_steps
        ):
            raise ValueError("flow definition does not match persisted run manifest")
        return started

    @staticmethod
    def _open_request(events: list[Event]) -> str | None:
        requested = [
            str(event.payload["request_id"])
            for event in events
            if str(event.type) == EventType.ATTENTION_REQUESTED
        ]
        resolved = {
            str(event.payload["request_id"])
            for event in events
            if str(event.type) == EventType.ATTENTION_RESOLVED
        }
        return next((item for item in reversed(requested) if item not in resolved), None)

    @staticmethod
    def _latest_adjustments(events: list[Event]) -> dict[str, JsonValue]:
        for event in reversed(events):
            if str(event.type) == EventType.HUMAN_DECISION:
                return dict(event.payload.get("adjustments", {}))
        return {}

    @staticmethod
    def _terminal_result(run_id: str, events: list[Event]) -> FlowResult | None:
        for event in reversed(events):
            event_type = str(event.type)
            if event_type == EventType.RUN_COMPLETED:
                return FlowResult(run_id, "completed")
            if event_type == EventType.RUN_FAILED:
                status = "aborted" if event.payload.get("error") == "aborted_by_human" else "failed"
                return FlowResult(
                    run_id,
                    status,
                    failed_step=event.payload.get("failed_step"),
                )
            if event_type == EventType.FLOW_RESUMED:
                return None
        return None


__all__ = [
    "MAX_FLOW_STEPS",
    "FlowContext",
    "FlowDefinition",
    "FlowEngine",
    "FlowResult",
    "FlowStep",
    "PauseFlow",
    "StepOutcome",
]
