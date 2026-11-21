"""Deferred issue-tracker provider."""

from __future__ import annotations

from speccircuit_core.events import Recorder
from speccircuit_core.models import Issue, OperationContext

from .observability import AdapterObserver


class StubIssueTracker:
    def __init__(self, *, recorder: Recorder) -> None:
        self._observer = AdapterObserver(recorder, "issue_tracker_stub")

    def get_issue(self, key: str, context: OperationContext) -> Issue | None:
        del key, context
        with self._observer.action("get_issue"):
            return None


IssueTracker = StubIssueTracker
DeferredIssueTracker = StubIssueTracker

__all__ = ["DeferredIssueTracker", "IssueTracker", "StubIssueTracker"]
