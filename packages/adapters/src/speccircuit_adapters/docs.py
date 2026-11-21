"""Deferred documentation provider."""

from __future__ import annotations

from speccircuit_core.events import Recorder
from speccircuit_core.models import Documentation, OperationContext

from .observability import AdapterObserver


class StubDocsProvider:
    def __init__(self, *, recorder: Recorder) -> None:
        self._observer = AdapterObserver(recorder, "docs_stub")

    def search(
        self,
        query: str,
        context: OperationContext,
        *,
        limit: int = 10,
    ) -> tuple[Documentation, ...]:
        del query, context, limit
        with self._observer.action("search"):
            return ()


DocsProvider = StubDocsProvider
DeferredDocsProvider = StubDocsProvider

__all__ = ["DeferredDocsProvider", "DocsProvider", "StubDocsProvider"]
