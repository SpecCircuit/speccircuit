from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from speccircuit_adapters import FoundryProvider
from speccircuit_core.events import Recorder, SQLiteEventStore
from speccircuit_core.models import LLMRequest, OperationContext
from speccircuit_core.runtime import SQLitePromptStore
from support.db import migrated_path, migrated_url

_PROMPT = "private prompt do-not-event"


@pytest.fixture
def recorded(tmp_path: Path):
    store = SQLiteEventStore(migrated_url(tmp_path / 'events.db'))
    recorder = Recorder(store, "run-prompt", "test-adapter")
    try:
        yield store, recorder
    finally:
        store.close()


def _provider(recorder: Recorder, retainer: SQLitePromptStore | None) -> FoundryProvider:
    messages = SimpleNamespace(
        create=lambda **kwargs: SimpleNamespace(content=[], usage={}, stop_reason="end_turn")
    )
    return FoundryProvider(
        base_url="https://foundry.example.test/anthropic/",
        model="claude-test",
        recorder=recorder,
        client=SimpleNamespace(messages=messages),
        prompt_retainer=retainer,
    )


def test_put_and_get_round_trip(tmp_path: Path) -> None:
    with SQLitePromptStore(migrated_path(tmp_path / "prompts.db")) as store:
        store.put("hash-1", "run-a", _PROMPT)
        assert store.get("hash-1", "run-a") == _PROMPT
        assert store.get("hash-1", "other-run") is None
        assert store.get("missing", "run-a") is None


def test_expired_bodies_are_unreadable_and_purged(tmp_path: Path) -> None:
    with SQLitePromptStore(migrated_path(tmp_path / "prompts.db"), ttl_seconds=3600) as store:
        store.put("fresh", "run-a", "keep me")
        store.put("stale", "run-a", _PROMPT, ttl_seconds=0.01)
        time.sleep(0.02)

        assert store.get("stale", "run-a") is None
        assert store.get("fresh", "run-a") == "keep me"
        assert [row["content_hash"] for row in store.list_for_run("run-a")] == ["fresh"]


def test_purge_run_drops_every_body_for_that_run(tmp_path: Path) -> None:
    with SQLitePromptStore(migrated_path(tmp_path / "prompts.db")) as store:
        store.put("a", "run-a", _PROMPT)
        store.put("b", "run-a", _PROMPT)
        store.put("c", "run-b", _PROMPT)

        assert store.purge_run("run-a") == 2
        assert store.list_for_run("run-a") == ()
        assert len(store.list_for_run("run-b")) == 1


def test_rejects_a_non_positive_ttl(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        SQLitePromptStore(migrated_path(tmp_path / "prompts.db"), ttl_seconds=0)
    with (
        SQLitePromptStore(migrated_path(tmp_path / "prompts.db")) as store,
        pytest.raises(ValueError),
    ):
        store.put("a", "run-a", _PROMPT, ttl_seconds=0)


def test_retained_body_is_keyed_by_the_recorded_egress_hash(recorded, tmp_path: Path) -> None:
    store, recorder = recorded
    with SQLitePromptStore(migrated_path(tmp_path / "prompts.db"), recorder=recorder) as prompts:
        provider = _provider(recorder, prompts)
        provider.complete(
            LLMRequest(system=_PROMPT, messages=(), prompt_cache=False),
            OperationContext(run_id="run-prompt", actor="test"),
        )

        egress = next(event for event in store.read("run-prompt") if event.type == "data_egress")
        digest = egress.payload["content_hash"]
        body = prompts.get(str(digest), "run-prompt")
        assert body is not None
        # The stored body is the exact wire payload the hash was taken over.
        assert json.loads(body)["system"] == _PROMPT
        assert egress.payload["byte_count"] == len(body.encode("utf-8"))


def test_prompt_text_stays_out_of_the_event_log_when_retention_is_on(
    recorded, tmp_path: Path
) -> None:
    store, recorder = recorded
    with SQLitePromptStore(migrated_path(tmp_path / "prompts.db"), recorder=recorder) as prompts:
        provider = _provider(recorder, prompts)
        provider.complete(
            LLMRequest(system=_PROMPT, messages=(), prompt_cache=False),
            OperationContext(run_id="run-prompt", actor="test"),
        )

    serialized = json.dumps(
        [event.model_dump(mode="json") for event in store.read("run-prompt")]
    )
    assert _PROMPT not in serialized
    assert "prompt_retained" in serialized


def test_no_body_is_retained_without_a_store(recorded) -> None:
    store, recorder = recorded
    provider = _provider(recorder, None)
    provider.complete(
        LLMRequest(system=_PROMPT, messages=(), prompt_cache=False),
        OperationContext(run_id="run-prompt", actor="test"),
    )

    serialized = json.dumps(
        [event.model_dump(mode="json") for event in store.read("run-prompt")]
    )
    assert _PROMPT not in serialized
    assert "prompt_retained" not in serialized
