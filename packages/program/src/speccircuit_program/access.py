"""Shared lookups enforcing project boundaries and repository-access loss."""

from __future__ import annotations

from speccircuit_core.program import ProjectBehaviorRef, ProjectRef, RepositoryAttachment

from .errors import AccessLostError, ProgramRefusal, UnknownBehaviorError, UnknownProjectError
from .ports import ProgramStore


def require_project(store: ProgramStore, project_id: str) -> ProjectRef:
    project = store.get_project(project_id)
    if project is None:
        raise UnknownProjectError()
    return project


def require_visible_attachment(
    store: ProgramStore, project_id: str, attachment_id: str
) -> RepositoryAttachment:
    require_project(store, project_id)
    attachment = store.get_attachment(attachment_id)
    if attachment is None or attachment.project_id != project_id:
        # A foreign project's attachment is indistinguishable from a missing one.
        raise ProgramRefusal("unknown_attachment", "repository attachment does not exist")
    if not attachment.visible:
        raise AccessLostError()
    return attachment


def require_visible_behavior(
    store: ProgramStore, project_id: str, behavior_id: str
) -> ProjectBehaviorRef:
    """The behavior inside this project whose attachment still has verified access."""

    require_project(store, project_id)
    behavior = store.get_behavior(project_id, behavior_id)
    if behavior is None:
        raise UnknownBehaviorError()
    attachment = store.get_attachment(behavior.attachment_id)
    if attachment is None or attachment.project_id != project_id:
        raise UnknownBehaviorError()
    if not attachment.visible:
        raise AccessLostError()
    return behavior


def visible_behaviors(store: ProgramStore, project_id: str) -> tuple[ProjectBehaviorRef, ...]:
    require_project(store, project_id)
    visible = {a.attachment_id for a in store.list_attachments(project_id) if a.visible}
    return tuple(b for b in store.list_behaviors(project_id) if b.attachment_id in visible)


__all__ = [
    "require_project",
    "require_visible_attachment",
    "require_visible_behavior",
    "visible_behaviors",
]
