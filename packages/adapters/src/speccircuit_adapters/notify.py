"""Deferred no-op notification sink."""

from __future__ import annotations

from speccircuit_core.events import Recorder
from speccircuit_core.models import Notification, OperationContext

from .observability import AdapterObserver


class StubNotificationSink:
    def __init__(self, *, recorder: Recorder) -> None:
        self._observer = AdapterObserver(recorder, "notification_stub")

    def notify(self, notification: Notification, context: OperationContext) -> None:
        del notification, context
        with self._observer.action("notify"):
            return None


NotificationSink = StubNotificationSink
NoOpNotificationSink = StubNotificationSink

__all__ = ["NoOpNotificationSink", "NotificationSink", "StubNotificationSink"]
