"""Projects and repository attachments, with audited changes."""

from __future__ import annotations

from speccircuit_core.program import (
    AccessStatus,
    ActorRef,
    ProjectRef,
    RepositoryAttachment,
    RepositoryIdentity,
)

from .access import require_project
from .errors import ProgramRefusal, WritesDisabledError
from .ids import IdFactory, RandomIdFactory
from .locks import PROGRAM_WRITE_LOCK
from .ports import InsertConflictError, ProgramStore


class ProjectService:
    def __init__(
        self,
        store: ProgramStore,
        *,
        writes_enabled: bool = True,
        ids: IdFactory | None = None,
    ) -> None:
        self._store = store
        self._writes_enabled = writes_enabled
        self._ids = ids or RandomIdFactory()

    def _require_writes(self) -> None:
        if not self._writes_enabled:
            raise WritesDisabledError()

    def create_project(
        self, name: str, actor: ActorRef, *, project_id: str | None = None
    ) -> ProjectRef:
        self._require_writes()
        project = ProjectRef(project_id=project_id or self._ids.new("prj"), name=name)
        with PROGRAM_WRITE_LOCK, self._store.transaction():
            existing = self._store.get_project(project.project_id)
            if existing is not None:
                if existing == project:
                    return existing
                raise ProgramRefusal("project_exists", "a different project uses this ID")
            self._store.create_project(project)
            self._store.append_event(
                project.project_id,
                "project_created",
                {
                    "projectId": project.project_id,
                    "operatorId": actor.operator_id,
                    "surface": actor.surface,
                },
            )
        return project

    def attach(
        self,
        project_id: str,
        repository: RepositoryIdentity,
        actor: ActorRef,
        *,
        read_grant_ref: str | None = None,
        attachment_id: str | None = None,
    ) -> RepositoryAttachment:
        self._require_writes()
        require_project(self._store, project_id)
        attachment = RepositoryAttachment(
            attachment_id=attachment_id or self._ids.new("att"),
            project_id=project_id,
            repository=repository,
            read_grant_ref=read_grant_ref,
        )
        with PROGRAM_WRITE_LOCK, self._store.transaction():
            try:
                self._store.add_attachment(attachment)
            except InsertConflictError as error:
                raise ProgramRefusal(
                    "attachment_exists", "this repository is already attached"
                ) from error
            self._store.append_event(
                project_id,
                "attachment_added",
                {
                    "attachmentId": attachment.attachment_id,
                    "providerKind": repository.provider_kind,
                    "operatorId": actor.operator_id,
                    "surface": actor.surface,
                },
            )
        return attachment

    def _attachment(self, project_id: str, attachment_id: str) -> RepositoryAttachment:
        require_project(self._store, project_id)
        attachment = self._store.get_attachment(attachment_id)
        if attachment is None or attachment.project_id != project_id:
            raise ProgramRefusal("unknown_attachment", "repository attachment does not exist")
        return attachment

    def set_publication(
        self,
        project_id: str,
        attachment_id: str,
        actor: ActorRef,
        *,
        enabled: bool,
        publish_grant_ref: str | None,
    ) -> RepositoryAttachment:
        self._require_writes()
        self._attachment(project_id, attachment_id)
        if enabled and publish_grant_ref is None:
            raise ProgramRefusal(
                "publish_grant_required", "publication requires a separate publish grant"
            )
        with PROGRAM_WRITE_LOCK, self._store.transaction():
            updated = self._store.set_attachment_publication(
                attachment_id, enabled=enabled, publish_grant_ref=publish_grant_ref
            )
            if updated.read_grant_ref is not None and updated.read_grant_ref == publish_grant_ref:
                raise ProgramRefusal(
                    "publish_grant_is_read_grant", "read and publish grants must be separate"
                )
            self._store.append_event(
                project_id,
                "attachment_publication_changed",
                {
                    "attachmentId": attachment_id,
                    "enabled": enabled,
                    "publishGrantRef": publish_grant_ref,
                    "operatorId": actor.operator_id,
                    "surface": actor.surface,
                },
            )
        return updated

    def set_access(
        self,
        project_id: str,
        attachment_id: str,
        status: AccessStatus,
        actor: ActorRef | None = None,
    ) -> RepositoryAttachment:
        """Record verified or lost access; history is retained either way."""

        self._attachment(project_id, attachment_id)
        with PROGRAM_WRITE_LOCK, self._store.transaction():
            updated = self._store.set_attachment_access(attachment_id, status)
            self._store.append_event(
                project_id,
                "attachment_access_changed",
                {
                    "attachmentId": attachment_id,
                    "status": status,
                    "operatorId": None if actor is None else actor.operator_id,
                },
            )
        return updated


__all__ = ["ProjectService"]
