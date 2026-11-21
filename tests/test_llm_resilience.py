"""Model calls are bounded in time, and a failing deployment hands new runs to a fallback."""

from __future__ import annotations

import json

import pytest

from speccircuit_adapters import FallbackLlmProvider, FoundryProvider, ModelFallbackWindow
from speccircuit_adapters.llm.fallback import MODEL_FALLBACK_OPENED, MODEL_FALLBACK_SELECTED
from speccircuit_api.bootstrap import build_container
from speccircuit_api.config import Settings
from speccircuit_core.events import EventType, Recorder, SQLiteEventStore
from speccircuit_core.models import (
    LLMContent,
    LLMMessage,
    LLMRequest,
    LLMTurn,
    LLMUsage,
    OperationContext,
)
from speccircuit_core.ports import ProviderRateLimitError, TransientProviderError
from speccircuit_core.pricing import RateCard
from speccircuit_core.runtime import AgentRuntime
from support.db import migrated_url

CONTEXT = OperationContext(run_id="run", actor="test")
REQUEST = LLMRequest(
    system="s",
    messages=(LLMMessage(role="user", content=(LLMContent(type="text", text="hi"),)),),
    model="primary",
)


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _Provider:
    def __init__(self, failures: int = 0, error: type[Exception] = ProviderRateLimitError):
        self.failures = failures
        self.error = error
        self.models: list[str | None] = []

    def complete(self, request: LLMRequest, context: OperationContext) -> LLMTurn:
        self.models.append(request.model)
        if self.failures:
            self.failures -= 1
            raise self.error("busy")
        return LLMTurn(
            content=(LLMContent(type="text", text='{"summary":"s","confidence":1}'),),
            usage=LLMUsage(tokens_in=1_000_000, tokens_out=0),
        )


@pytest.fixture
def recorder(tmp_path):
    store = SQLiteEventStore(migrated_url(tmp_path / "events.sqlite"))
    return Recorder(store, "run", "test"), store


def test_the_window_opens_after_consecutive_failures_and_closes_in_time() -> None:
    clock = _Clock()
    window = ModelFallbackWindow(after_failures=2, window_seconds=600, clock=clock)

    assert window.failed() is False
    window.succeeded()
    assert window.failed() is False
    assert window.failed() is True
    assert window.is_open
    clock.now = 599
    assert window.is_open
    clock.now = 600
    assert not window.is_open


def test_a_run_keeps_the_deployment_it_started_on(recorder) -> None:
    record, store = recorder
    clock = _Clock()
    window = ModelFallbackWindow(after_failures=2, window_seconds=600, clock=clock)
    primary_run = FallbackLlmProvider(
        _Provider(failures=2), window, fallback_model="backup", recorder=record
    )

    for _ in range(2):
        with pytest.raises(ProviderRateLimitError):
            primary_run.complete(REQUEST, CONTEXT)
    # The window is open now, but this run started on the primary and stays there.
    assert primary_run.complete(REQUEST, CONTEXT).model is None
    assert primary_run.using_fallback is False

    provider = _Provider()
    next_run = FallbackLlmProvider(provider, window, fallback_model="backup", recorder=record)
    turn = next_run.complete(REQUEST, CONTEXT)

    assert provider.models == ["backup"] and turn.model == "backup"
    types = [str(event.type) for event in store.read("run")]
    assert types.count(MODEL_FALLBACK_OPENED) == 1
    assert types.count(MODEL_FALLBACK_SELECTED) == 1


def test_non_transient_failures_do_not_count(recorder) -> None:
    record, _store = recorder
    window = ModelFallbackWindow(after_failures=1, window_seconds=60)
    run = FallbackLlmProvider(
        _Provider(failures=1, error=ValueError), window, fallback_model="b", recorder=record
    )

    with pytest.raises(ValueError):
        run.complete(REQUEST, CONTEXT)
    assert not window.is_open
    assert issubclass(ProviderRateLimitError, TransientProviderError)


def test_cost_is_priced_at_the_deployment_that_answered(recorder) -> None:
    record, store = recorder
    window = ModelFallbackWindow(after_failures=1, window_seconds=60)
    window.failed()
    llm = FallbackLlmProvider(_Provider(), window, fallback_model="backup", recorder=record)
    rates = RateCard.parse(
        json.dumps(
            {
                "primary": {"input": 100, "cache_write": 0, "cache_read": 0, "output": 100},
                "backup": {"input": 1, "cache_write": 0, "cache_read": 0, "output": 1},
            }
        )
    )
    runtime = AgentRuntime(llm, record, model="primary", max_turns=1, rate_card=rates)

    runtime.review("s", "p", CONTEXT, None)

    usage = next(event for event in store.read("run") if event.type == EventType.TOKENS_USED)
    assert usage.payload["model"] == "backup" and usage.cost == pytest.approx(1.0)


def test_foundry_bounds_each_call(monkeypatch) -> None:
    created: dict[str, object] = {}

    class _Client:
        def __init__(self, **kwargs) -> None:
            created.update(kwargs)
            self.messages = None

    import anthropic

    monkeypatch.setattr(anthropic, "AnthropicFoundry", _Client)
    FoundryProvider(
        base_url="https://foundry.example.test",
        model="m",
        recorder=None,
        api_key="k",
        timeout_seconds=45,
    )

    assert created["timeout"] == 45
    with pytest.raises(ValueError):
        FoundryProvider(
            base_url="https://foundry.example.test",
            model="m",
            recorder=None,
            api_key="k",
            timeout_seconds=0,
        )


def test_container_wraps_the_model_client_only_when_a_fallback_is_set(tmp_path) -> None:
    base = {
        "database_url": migrated_url(tmp_path / "api.sqlite"),
        "knowledge_vault_path": tmp_path / "knowledge",
        "azure_foundry_base_url": "https://foundry.example.test",
        "azure_foundry_api_key": "k",
    }
    plain = build_container(Settings(**base))
    assert plain.model_fallback is None
    llm = plain._llm_provider(Recorder(plain.event_store, "r", "t"), None)
    assert isinstance(llm, FoundryProvider)
    plain.close()

    wrapped = build_container(Settings(**base, llm_fallback_model="backup"))
    llm = wrapped._llm_provider(Recorder(wrapped.event_store, "r", "t"), None)
    assert isinstance(llm, FallbackLlmProvider)
    assert wrapped.model_fallback is not None and wrapped.model_fallback.after_failures == 2
    wrapped.close()
