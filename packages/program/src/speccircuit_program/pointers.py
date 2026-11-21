"""Explicit human pointer moves: undo by moving to an earlier revision.

A pointer may move only to a revision already in the behavior's history, by
compare-and-swap on the expected revision and version. Nothing is deleted or rewritten;
the move appends pointer history and a project event.
"""

from __future__ import annotations

from speccircuit_core.program import ActorRef, BehaviorPointer, PointerKind, PointerMove

from .access import require_visible_behavior
from .errors import ProgramRefusal, WritesDisabledError
from .locks import PROGRAM_WRITE_LOCK
from .ports import PointerConflictError, ProgramStore


class PointerService:
    def __init__(self, store: ProgramStore, *, writes_enabled: bool = True) -> None:
        self._store = store
        self._writes_enabled = writes_enabled

    def move(
        self,
        project_id: str,
        behavior_id: str,
        kind: PointerKind,
        *,
        revision: str,
        expected_revision: str | None,
        expected_version: int,
        actor: ActorRef,
    ) -> BehaviorPointer:
        if not self._writes_enabled:
            raise WritesDisabledError()
        require_visible_behavior(self._store, project_id, behavior_id)
        if self._store.get_revision(project_id, behavior_id, revision) is None:
            raise ProgramRefusal("unknown_revision", "revision is not in this behavior's history")
        move = PointerMove(
            project_id=project_id,
            project_behavior_id=behavior_id,
            kind=kind,
            expected_revision=expected_revision,
            expected_version=expected_version,
            revision=revision,
            reason="explicit",
            actor=actor,
        )
        with PROGRAM_WRITE_LOCK:
            try:
                with self._store.transaction():
                    pointer = self._store.move_pointer(move)
                    self._store.append_event(
                        project_id,
                        "pointer_moved",
                        {
                            "behaviorId": behavior_id,
                            "pointer": kind,
                            "revision": revision,
                            "version": pointer.version,
                            "reason": "explicit",
                            "operatorId": actor.operator_id,
                            "surface": actor.surface,
                        },
                    )
            except PointerConflictError as error:
                raise ProgramRefusal(
                    "pointer_conflict", "pointer moved since it was read"
                ) from error
        return pointer


__all__ = ["PointerService"]
