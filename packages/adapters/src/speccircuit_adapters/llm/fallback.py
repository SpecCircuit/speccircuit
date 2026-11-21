"""Move new reviews to a fallback deployment while the primary keeps failing.

A deployment that answers 429 or keeps dropping connections fails every run started
against it, and each run already retries its own calls. ``ModelFallbackWindow`` is the
process-wide memory of those failures: after ``after_failures`` consecutive transient
failures it opens for ``window_seconds``, and a run that starts while it is open is
served by the fallback deployment for its whole life. A run never changes deployment
midway: its prompt-cache prefix belongs to the deployment it started on, and its
answers stay comparable with one another.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

from speccircuit_core.events import Recorder
from speccircuit_core.models import LLMRequest, LLMTurn, OperationContext
from speccircuit_core.ports import LlmProvider, TransientProviderError

MODEL_FALLBACK_SELECTED = "model_fallback_selected"
MODEL_FALLBACK_OPENED = "model_fallback_opened"


class ModelFallbackWindow:
    """Shared, thread-safe count of consecutive primary failures and the open window."""

    def __init__(
        self,
        *,
        after_failures: int,
        window_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if after_failures < 1:
            raise ValueError("after_failures must be positive")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        self.after_failures = after_failures
        self.window_seconds = window_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._failures = 0
        self._open_until = 0.0

    @property
    def is_open(self) -> bool:
        with self._lock:
            return self._clock() < self._open_until

    def failed(self) -> bool:
        """Count one primary failure; True when this one opened the window."""

        with self._lock:
            self._failures += 1
            if self._failures < self.after_failures or self._clock() < self._open_until:
                return False
            self._open_until = self._clock() + self.window_seconds
            self._failures = 0
            return True

    def succeeded(self) -> None:
        with self._lock:
            self._failures = 0


class FallbackLlmProvider:
    """Serve one run from the primary or, if the window was open when it began, the fallback.

    The choice is made on the run's first call and kept. Turns answered by the fallback
    carry its deployment name, so their cost is priced at its rates.
    """

    def __init__(
        self,
        provider: LlmProvider,
        window: ModelFallbackWindow,
        *,
        fallback_model: str,
        recorder: Recorder,
    ) -> None:
        if not fallback_model.strip():
            raise ValueError("fallback_model must be a non-empty deployment name")
        self._provider = provider
        self._window = window
        self._fallback_model = fallback_model.strip()
        self._recorder = recorder
        self._use_fallback: bool | None = None

    @property
    def using_fallback(self) -> bool:
        return bool(self._use_fallback)

    def complete(self, request: LLMRequest, context: OperationContext) -> LLMTurn:
        if self._use_fallback is None:
            self._use_fallback = self._window.is_open
            if self._use_fallback:
                self._recorder.record(
                    MODEL_FALLBACK_SELECTED,
                    {"model": self._fallback_model, "replaced_model": request.model},
                )
        if self._use_fallback:
            turn = self._provider.complete(
                request.model_copy(update={"model": self._fallback_model}), context
            )
            return turn.model_copy(update={"model": self._fallback_model})
        try:
            turn = self._provider.complete(request, context)
        except TransientProviderError as error:
            if self._window.failed():
                self._recorder.record(
                    MODEL_FALLBACK_OPENED,
                    {
                        "error_type": type(error).__name__,
                        "fallback_model": self._fallback_model,
                        "window_seconds": self._window.window_seconds,
                    },
                )
            raise
        self._window.succeeded()
        return turn


__all__ = [
    "MODEL_FALLBACK_OPENED",
    "MODEL_FALLBACK_SELECTED",
    "FallbackLlmProvider",
    "ModelFallbackWindow",
]
