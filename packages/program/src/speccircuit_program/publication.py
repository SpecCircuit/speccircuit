"""Provider-native, idempotent, honest publication of behavior comparisons.

``preview`` and ``publish`` share one plan, so a dry run and the published payload carry
the same digest. Publication requires: writes enabled, a visible attachment with
publication enabled, a separate publish grant resolved to a provider port (never the read
credential), a destination equal to the review's repository and PR, and an unmoved PR head
(otherwise the record is ``stale``). The behavior comparison report and comment are always
informational. The protected-requirements status is planned only in blocking mode for an
allowlisted repository whose active decision carries publication scope.

Idempotency key: ``(target, semanticComparisonId, behaviorRevision, artifactKind)``. Each
provider call is preceded by a ``pending`` record and an attempt, and providers locate
their own objects by marker / external ID, so a retry after an accepted-but-unrecorded write
updates rather than duplicates. A newer comparison for the same target supersedes older
records locally and in the provider-visible text.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace

from speccircuit_core.program import (
    ArtifactKind,
    ProviderObjectRef,
    PublicationAttempt,
    PublicationPayload,
    PublicationRecord,
    PublicationRefusal,
    PublicationTarget,
    RepositoryAttachment,
    compute_idempotency_key,
    derived_id,
    program_digest,
)

from .access import require_project
from .comparison import ComparisonService, SourceSelection
from .errors import ProgramRefusal
from .ids import IdFactory, RandomIdFactory
from .locks import PROGRAM_WRITE_LOCK
from .ports import (
    EvidenceSource,
    ProgramStore,
    ProtectedGateSource,
    PublicationPort,
    PublicationProviderError,
    PublisherResolver,
    ReviewedComparison,
    ReviewedComparisonSource,
)
from .publication_render import BehaviorSection, PublicationContent, render_payloads
from .reconciliation import ReconciliationService

FaultInjector = Callable[[str], None]


@dataclass(frozen=True, slots=True)
class PublicationRequest:
    project_id: str
    attachment_id: str
    run_id: str
    content_sha: str
    # Optional explicit destination; when given it must equal the derived one exactly.
    target: PublicationTarget | None = None


@dataclass(frozen=True, slots=True)
class PlannedArtifact:
    artifact_kind: ArtifactKind
    idempotency_key: str
    payload: PublicationPayload

    @property
    def payload_digest(self) -> str:
        return self.payload.digest


@dataclass(frozen=True, slots=True)
class PublicationPlan:
    target: PublicationTarget | None
    comparison_set_id: str | None
    behavior_revision_digest: str | None
    artifacts: tuple[PlannedArtifact, ...]
    refusal: PublicationRefusal | None = None

    @property
    def payload_digests(self) -> dict[str, str]:
        return {a.artifact_kind: a.payload_digest for a in self.artifacts}


class PublicationService:
    def __init__(
        self,
        store: ProgramStore,
        reviews: ReviewedComparisonSource,
        *,
        gates: ProtectedGateSource | None = None,
        evidence: EvidenceSource | None = None,
        publishers: PublisherResolver | None = None,
        writes_enabled: bool = True,
        ids: IdFactory | None = None,
        fault_injector: FaultInjector | None = None,
    ) -> None:
        self._store = store
        self._reviews = reviews
        self._gates = gates
        self._publishers = publishers
        self._writes_enabled = writes_enabled
        self._ids = ids or RandomIdFactory()
        self._fault = fault_injector
        self._comparisons = ComparisonService(store, reviews, evidence)
        self._reconciliation = ReconciliationService(store)

    # Planning ------------------------------------------------------------------------
    def preview(self, request: PublicationRequest) -> PublicationPlan:
        """The exact payloads ``publish`` would send; no provider call, nothing persisted."""

        return self._plan(request, persist_comparisons=False)

    def _plan(self, request: PublicationRequest, *, persist_comparisons: bool) -> PublicationPlan:
        require_project(self._store, request.project_id)
        attachment = self._store.get_attachment(request.attachment_id)
        if attachment is None or attachment.project_id != request.project_id:
            raise ProgramRefusal("unknown_attachment", "repository attachment does not exist")
        if not attachment.visible:
            return PublicationPlan(None, None, None, (), refusal="access_lost")
        reviewed = self._reviews.load(request.run_id, request.content_sha)
        if reviewed is None:
            raise ProgramRefusal("unknown_review", "review comparison does not exist")
        target = self._target(attachment, reviewed)
        if target is None or (request.target is not None and request.target != target):
            return PublicationPlan(target, None, None, (), refusal="destination_mismatch")
        content = self._content(request, attachment, reviewed, persist=persist_comparisons)
        gate = None if self._gates is None else self._gates.summary(request.run_id)
        include_protected = (
            gate is not None
            and gate.mode == "blocking"
            and gate.repository_allowlisted
            and gate.publication_scope
            and gate.gate_status is not None
        )
        content = replace(
            content,
            gate=gate,
            supersedes=self._superseded_set(
                request.project_id, target.target_id, content.comparison_set_id
            ),
        )
        artifacts = tuple(
            PlannedArtifact(
                artifact_kind=payload.artifact_kind,
                idempotency_key=compute_idempotency_key(
                    target.target_id,
                    content.comparison_set_id,
                    content.behavior_revision_digest,
                    payload.artifact_kind,
                ),
                payload=payload,
            )
            for payload in render_payloads(
                content, target.repository.provider_kind, include_protected=include_protected
            )
        )
        return PublicationPlan(
            target=target,
            comparison_set_id=content.comparison_set_id,
            behavior_revision_digest=content.behavior_revision_digest,
            artifacts=artifacts,
        )

    @staticmethod
    def _target(
        attachment: RepositoryAttachment, reviewed: ReviewedComparison
    ) -> PublicationTarget | None:
        if reviewed.pull_request is None or reviewed.repository != attachment.repository:
            return None
        return PublicationTarget(
            project_id=attachment.project_id,
            attachment_id=attachment.attachment_id,
            repository=attachment.repository,
            pull_request=reviewed.pull_request,
            head_revision=reviewed.comparison.head_sha,
        )

    def _superseded_set(self, project_id: str, target_id: str, current: str) -> str | None:
        """The most recent earlier comparison set published to this target, if any."""

        earlier = [
            record.semantic_comparison_id
            for record in self._store.list_publications(project_id, target_id)
            if record.semantic_comparison_id != current
            and record.state in {"published", "superseded"}
        ]
        return earlier[-1] if earlier else None

    def _content(
        self,
        request: PublicationRequest,
        attachment: RepositoryAttachment,
        reviewed: ReviewedComparison,
        *,
        persist: bool,
    ) -> PublicationContent:
        sections: list[BehaviorSection] = []
        unreconciled: dict[str, int] = {}
        run = self._reconciliation.latest(
            request.project_id, request.attachment_id, request.content_sha
        )
        ambiguity = (
            0
            if run is None
            else sum(
                c.status == "ambiguous" for c in self._reconciliation.effective_candidates(run)
            )
        )
        for item in sorted(reviewed.comparison.behaviors, key=lambda i: i.id):
            disposition = self._reconciliation.disposition(
                request.project_id, request.attachment_id, request.content_sha, item.id
            )
            if disposition.kind != "matched" or disposition.project_behavior_id is None:
                unreconciled[disposition.kind] = unreconciled.get(disposition.kind, 0) + 1
                continue
            behavior_id = disposition.project_behavior_id
            behavior = self._store.get_behavior(request.project_id, behavior_id)
            source = SourceSelection(request.run_id, request.content_sha, item.id)
            vs_current = self._comparisons.compare(
                request.project_id,
                behavior_id,
                "source_vs_current",
                source=source,
                persist=persist,
            )
            vs_desired = None
            if self._store.get_pointer(request.project_id, behavior_id, "desired") is not None:
                vs_desired = self._comparisons.compare(
                    request.project_id,
                    behavior_id,
                    "source_vs_desired",
                    source=source,
                    persist=persist,
                )
            sections.append(
                BehaviorSection(
                    behavior_id=behavior_id,
                    title=item.title if behavior is None else behavior.title,
                    vs_current=vs_current,
                    vs_desired=vs_desired,
                )
            )
        comparison_ids = sorted(
            comparison.comparison_id
            for section in sections
            for comparison in (section.vs_current, section.vs_desired)
            if comparison is not None
        )
        revisions = sorted(
            (section.behavior_id, section.vs_current.right_revision or "")
            for section in sections
            if section.vs_current is not None
        )
        coverage = reviewed.coverage
        return PublicationContent(
            comparison_set_id=derived_id(
                "cmpset",
                attachment.attachment_id,
                request.content_sha,
                comparison_ids,
                unreconciled,
            ),
            behavior_revision_digest=program_digest(revisions),
            head_revision=reviewed.comparison.head_sha,
            sections=tuple(sections),
            unreconciled=unreconciled,
            ambiguity_count=ambiguity,
            coverage=coverage,
            coverage_digest=None if coverage is None else program_digest(coverage),
        )

    # Publication ---------------------------------------------------------------------
    def unsettled(self, project_id: str) -> tuple[PublicationRecord, ...]:
        """Writes whose outcome is not known to be final: ``pending`` or ``failed``.

        A ``pending`` record is a write intent saved before the provider call that never
        recorded an answer, so the provider may hold the object. Publishing the same
        request again settles it: providers find their objects by marker or external ID,
        so the retry updates what a lost answer left behind instead of adding a second.
        """

        return tuple(
            record
            for record in self._store.list_publications(project_id)
            if record.state in {"pending", "failed"}
        )

    def publish(self, request: PublicationRequest) -> tuple[PublicationRecord, ...]:
        with PROGRAM_WRITE_LOCK:
            plan = self._plan(request, persist_comparisons=True)
            if plan.refusal is not None or plan.target is None:
                return self._refuse_all(request, plan, plan.refusal or "destination_mismatch")
            if not self._writes_enabled:
                return self._refuse_all(request, plan, "writes_disabled")
            attachment = self._store.get_attachment(request.attachment_id)
            assert attachment is not None
            if not attachment.publication_enabled:
                return self._refuse_all(request, plan, "publication_disabled")
            port = None
            if attachment.publish_grant_ref is not None and self._publishers is not None:
                port = self._publishers.for_attachment(attachment)
            if port is None:
                return self._refuse_all(request, plan, "no_publish_grant")
            try:
                head = port.current_head(plan.target)
            except PublicationProviderError:
                head = None
            if head != plan.target.head_revision:
                return self._mark_all(request, plan, "stale")
            records = []
            for artifact in plan.artifacts:
                records.append(self._publish_one(request, plan, artifact, port))
            return tuple(records)

    def _publish_one(
        self,
        request: PublicationRequest,
        plan: PublicationPlan,
        artifact: PlannedArtifact,
        port: PublicationPort,
    ) -> PublicationRecord:
        assert plan.target is not None and plan.comparison_set_id is not None
        assert plan.behavior_revision_digest is not None
        target = plan.target
        previous = self._previous(request.project_id, target.target_id, artifact)
        existing = self._store.get_publication(artifact.idempotency_key)
        pending = PublicationRecord(
            idempotency_key=artifact.idempotency_key,
            project_id=request.project_id,
            target_id=target.target_id,
            target=target,
            semantic_comparison_id=plan.comparison_set_id,
            behavior_revision=plan.behavior_revision_digest,
            artifact_kind=artifact.artifact_kind,
            payload_digest=artifact.payload_digest,
            conclusion=artifact.payload.conclusion,
            state="pending",
            provider_object=None if existing is None else existing.provider_object,
        )
        if existing is None or existing.state != "published":
            self._store.save_publication(pending)
        attempt_id = self._ids.new("pat")
        self._store.record_attempt(
            PublicationAttempt(
                attempt_id=attempt_id,
                idempotency_key=artifact.idempotency_key,
                operation=(
                    "upsert_comment"
                    if artifact.artifact_kind == "comparison_comment"
                    else "upsert_report"
                ),
                status="started",
            )
        )
        payload = artifact.payload
        try:
            if artifact.artifact_kind == "comparison_comment":
                provider_object = port.upsert_comment(
                    target, f"{target.target_id}:{artifact.artifact_kind}", payload
                )
            else:
                provider_object = port.upsert_report(target, artifact.idempotency_key, payload)
        except PublicationProviderError as error:
            failed = pending.model_copy(update={"state": "failed"})
            with self._store.transaction():
                self._store.save_publication(PublicationRecord.model_validate(failed))
                self._attempt(attempt_id, artifact, "failed", error.category)
                self._event(request, artifact, "publication_recorded", "failed")
            return failed
        self._inject("provider_accepted")
        published = PublicationRecord.model_validate(
            pending.model_copy(update={"state": "published", "provider_object": provider_object})
        )
        with self._store.transaction():
            self._store.save_publication(published)
            self._attempt(attempt_id, artifact, "succeeded", None)
            self._event(request, artifact, "publication_recorded", "published")
        for older in previous:
            self._supersede(request, port, target, older, published, provider_object)
        return published

    def _previous(
        self, project_id: str, target_id: str, artifact: PlannedArtifact
    ) -> list[PublicationRecord]:
        return [
            record
            for record in self._store.list_publications(project_id, target_id)
            if record.artifact_kind == artifact.artifact_kind
            and record.idempotency_key != artifact.idempotency_key
            and record.state == "published"
        ]

    def _supersede(
        self,
        request: PublicationRequest,
        port: PublicationPort,
        target: PublicationTarget,
        older: PublicationRecord,
        newer: PublicationRecord,
        newer_object: ProviderObjectRef,
    ) -> None:
        if older.provider_object is not None and older.provider_object != newer_object:
            try:
                port.mark_superseded(target, older.provider_object, newer.idempotency_key)
            except PublicationProviderError:
                return
        superseded = PublicationRecord.model_validate(
            older.model_copy(update={"state": "superseded", "superseded_by": newer.idempotency_key})
        )
        with self._store.transaction():
            self._store.save_publication(superseded)
            self._store.append_event(
                request.project_id,
                "publication_superseded",
                {
                    "idempotencyKey": older.idempotency_key,
                    "supersededBy": newer.idempotency_key,
                    "artifactKind": older.artifact_kind,
                },
            )

    def _refuse_all(
        self, request: PublicationRequest, plan: PublicationPlan, refusal: PublicationRefusal
    ) -> tuple[PublicationRecord, ...]:
        if plan.target is None or plan.comparison_set_id is None or not plan.artifacts:
            with self._store.transaction():
                self._store.append_event(
                    request.project_id,
                    "publication_refused",
                    {"attachmentId": request.attachment_id, "refusal": refusal},
                )
            return ()
        return self._mark_all(request, plan, "refused", refusal=refusal)

    def _mark_all(
        self,
        request: PublicationRequest,
        plan: PublicationPlan,
        state: str,
        *,
        refusal: PublicationRefusal | None = None,
    ) -> tuple[PublicationRecord, ...]:
        assert plan.target is not None and plan.comparison_set_id is not None
        assert plan.behavior_revision_digest is not None
        records = []
        with self._store.transaction():
            for artifact in plan.artifacts:
                existing = self._store.get_publication(artifact.idempotency_key)
                if existing is not None and existing.state == "published":
                    records.append(existing)
                    continue
                record = PublicationRecord(
                    idempotency_key=artifact.idempotency_key,
                    project_id=request.project_id,
                    target_id=plan.target.target_id,
                    target=plan.target,
                    semantic_comparison_id=plan.comparison_set_id,
                    behavior_revision=plan.behavior_revision_digest,
                    artifact_kind=artifact.artifact_kind,
                    payload_digest=artifact.payload_digest,
                    conclusion=artifact.payload.conclusion,
                    state=state,
                    refusal=refusal if state == "refused" else None,
                )
                self._store.save_publication(record)
                records.append(record)
                self._event(
                    request,
                    artifact,
                    "publication_refused" if state == "refused" else "publication_recorded",
                    state if refusal is None else refusal,
                )
        return tuple(records)

    def _attempt(
        self, attempt_id: str, artifact: PlannedArtifact, status: str, category: str | None
    ) -> None:
        self._store.record_attempt(
            PublicationAttempt(
                attempt_id=attempt_id,
                idempotency_key=artifact.idempotency_key,
                operation=(
                    "upsert_comment"
                    if artifact.artifact_kind == "comparison_comment"
                    else "upsert_report"
                ),
                status=status,
                error_category=category,
            )
        )

    def _event(
        self, request: PublicationRequest, artifact: PlannedArtifact, event_type, state: str
    ) -> None:
        self._store.append_event(
            request.project_id,
            event_type,
            {
                "idempotencyKey": artifact.idempotency_key,
                "artifactKind": artifact.artifact_kind,
                "payloadDigest": artifact.payload_digest,
                "conclusion": artifact.payload.conclusion,
                "state": state,
                "attachmentId": request.attachment_id,
            },
        )

    def _inject(self, point: str) -> None:
        if self._fault is not None:
            self._fault(point)


def plan_digest(plan: PublicationPlan) -> str:
    """Digest of every planned payload; identical between preview and publication."""

    return program_digest(
        sorted((a.artifact_kind, a.idempotency_key, a.payload_digest) for a in plan.artifacts)
    )


__all__ = [
    "PlannedArtifact",
    "PublicationPlan",
    "PublicationRequest",
    "PublicationService",
    "plan_digest",
]
