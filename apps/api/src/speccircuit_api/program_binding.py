"""Composition of the persistent semantic program for the API, CLI, and review flows.

This module is the only place that joins program services to concrete adapters: the
SQLite program store, the PR-review artifact store (reviewed comparisons), the
verification store (evidence and gate layers), and the provider publication
adapters. Review flows see only ``ProgramIntegration``; API routes and the CLI use
``ProgramServices``. Read credentials are never handed to publication.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import urlsplit

from speccircuit_adapters.program import SQLiteProgramStore
from speccircuit_adapters.vcs.publication import (
    BitbucketPublicationAdapter,
    GitHubPublicationAdapter,
)
from speccircuit_adapters.verification import SQLiteVerificationStore
from speccircuit_core.behavior import BehaviorComparison, compute_comparison_content_sha
from speccircuit_core.events import EventStore, EventType
from speccircuit_core.models import PRMetadata
from speccircuit_core.program import (
    EvidenceReference,
    RepositoryAttachment,
    RepositoryIdentity,
    SnapshotCoverage,
)
from speccircuit_pr_review import BehaviorSeed, PrReviewArtifactStore, StageReport
from speccircuit_program.comparison import ComparisonService
from speccircuit_program.ids import IdFactory, RandomIdFactory
from speccircuit_program.pointers import PointerService
from speccircuit_program.ports import (
    ProtectedGateSummary,
    PublicationPort,
    PublisherResolver,
    ReviewedComparison,
)
from speccircuit_program.projects import ProjectService
from speccircuit_program.promotion import PromotionService
from speccircuit_program.publication import PublicationRequest, PublicationService
from speccircuit_program.reconciliation import ReconciliationService
from speccircuit_program.resolution import ResolutionService
from speccircuit_program.transactions import TransactionService

from .config import Settings

_MAX_EVIDENCE = 256


def provider_kind(settings: Settings) -> str:
    return "github" if settings.vcs_provider == "github" else "bitbucket_dc"


_GITHUB_PR = re.compile(r"^/([^/]+)/([^/]+)/pull/\d+/?$")
_BITBUCKET_PR = re.compile(r"/projects/([^/]+)/repos/([^/]+)/pull-requests/\d+")


def identity_from_pr_url(settings: Settings, url: str) -> RepositoryIdentity | None:
    """The repository a PR URL names, without any provider read (used when a read fails)."""

    try:
        parts = urlsplit(url)
        if not parts.hostname:
            return None
        host = parts.hostname.lower() + (f":{parts.port}" if parts.port else "")
        kind = provider_kind(settings)
        if kind == "github":
            match = _GITHUB_PR.match(parts.path)
            if match is None:
                return None
            key = f"{match.group(1)}/{match.group(2)}"
        else:
            match = _BITBUCKET_PR.search(parts.path)
            if match is None:
                return None
            key = f"{match.group(1)}/{match.group(2)}"
        return RepositoryIdentity(provider_kind=kind, host=host, repository_key=key)
    except ValueError:
        return None


def repository_identity(
    settings: Settings, metadata: PRMetadata | None, comparison: BehaviorComparison | None
) -> RepositoryIdentity | None:
    """The provider-neutral identity a run reviewed, or ``None`` when it cannot be derived."""

    try:
        if metadata is not None:
            parts = urlsplit(metadata.url)
            if not parts.hostname:
                return None
            host = parts.hostname.lower() + (f":{parts.port}" if parts.port else "")
            return RepositoryIdentity(
                provider_kind=provider_kind(settings),
                host=host,
                repository_key=metadata.repository,
            )
        if comparison is not None and comparison.repository.startswith("local/"):
            return RepositoryIdentity(
                provider_kind="local_git", host="local", repository_key=comparison.repository
            )
    except ValueError:
        return None
    return None


class ReviewSource:
    """``ReviewedComparisonSource`` over persisted run artifacts and the event log."""

    def __init__(self, settings: Settings, database_path: str, event_store: EventStore) -> None:
        self._settings = settings
        self._database_path = database_path
        self._events = event_store

    def metadata(self, run_id: str) -> tuple[PRMetadata | None, BehaviorComparison | None]:
        with PrReviewArtifactStore(self._database_path) as artifacts:
            return artifacts.load_metadata(run_id), artifacts.load_behavior_comparison(run_id)

    def identity(self, run_id: str) -> RepositoryIdentity | None:
        metadata, comparison = self.metadata(run_id)
        return repository_identity(self._settings, metadata, comparison)

    def load(self, run_id: str, content_sha: str) -> ReviewedComparison | None:
        metadata, comparison = self.metadata(run_id)
        if comparison is None or compute_comparison_content_sha(comparison) != content_sha:
            return None
        identity = repository_identity(self._settings, metadata, comparison)
        if identity is None:
            return None
        pull_request = None
        if metadata is not None and metadata.pull_request_id.isdigit():
            pull_request = int(metadata.pull_request_id)
        with SQLiteProgramStore(self._database_path) as store:
            coverage = store.coverage_for_run(run_id)
        return ReviewedComparison(
            run_id=run_id,
            comparison=comparison,
            content_sha=content_sha,
            repository=identity,
            coverage=coverage,
            seeding=self._seeding(run_id, comparison.id, content_sha),
            pull_request=pull_request,
        )

    def _seeding(self, run_id: str, comparison_id: str, content_sha: str) -> dict[str, str]:
        for event in self._events.read(run_id):
            if (
                str(event.type) == EventType.BEHAVIOR_COMPARISON_RECORDED
                and event.payload.get("comparison_id") == comparison_id
                and event.payload.get("content_sha") == content_sha
            ):
                seeding = event.payload.get("seeding")
                if isinstance(seeding, dict):
                    return {
                        str(key): str(value)
                        for key, value in seeding.items()
                        if value in {"seeded", "unseeded", "seeding_failed"}
                    }
        return {}


class VerificationSource:
    """Evidence references and the four separate layers for one run."""

    def __init__(self, settings: Settings, database_path: str, reviews: ReviewSource) -> None:
        self._settings = settings
        self._database_path = database_path
        self._reviews = reviews

    def evidence_for_item(
        self, run_id: str, content_sha: str, item_id: str
    ) -> tuple[EvidenceReference, ...]:
        refs: list[EvidenceReference] = []
        store = SQLiteVerificationStore(self._database_path)
        try:
            for request in store.list_requests(run_id):
                for decision in store.selected_gate_decisions(request.request_id):
                    refs.append(
                        EvidenceReference(
                            kind="gate_decision",
                            record_id=decision.decision_id,
                            digest=decision.digest,
                            status=decision.status,
                        )
                    )
                for assessment in store.list_assessments(request.request_id):
                    refs.append(
                        EvidenceReference(
                            kind="claim_assessment",
                            record_id=assessment.assessment_id,
                            digest=assessment.digest,
                            status=assessment.status,
                        )
                    )
                for evidence in store.list_evidence(request.request_id):
                    refs.append(
                        EvidenceReference(
                            kind="verification_evidence",
                            record_id=evidence.evidence_id,
                            digest=evidence.digest,
                            status=evidence.status,
                        )
                    )
        finally:
            store.close()
        unique = {(ref.kind, ref.record_id): ref for ref in refs}
        return tuple(unique[key] for key in sorted(unique))[:_MAX_EVIDENCE]

    def summary(self, run_id: str) -> ProtectedGateSummary | None:
        metadata, comparison = self._reviews.metadata(run_id)
        label = None if metadata is None else metadata.repository
        if label is None and comparison is not None:
            label = comparison.repository
        allowlisted = (
            label is not None and label in self._settings.verification_blocking_repositories
        )
        checks: dict[str, int] = {}
        claims: dict[str, int] = {}
        publication = None
        store = SQLiteVerificationStore(self._database_path)
        try:
            requests = store.list_requests(run_id)
            for request in requests:
                for evidence in store.list_evidence(request.request_id):
                    checks[evidence.status] = checks.get(evidence.status, 0) + 1
                for assessment in store.list_assessments(request.request_id):
                    claims[assessment.status] = claims.get(assessment.status, 0) + 1
                for decision in store.selected_gate_decisions(request.request_id):
                    if decision.scope.kind == "publication":
                        publication = decision
        finally:
            store.close()
        if not requests:
            return None
        return ProtectedGateSummary(
            mode=self._settings.verification_mode,
            repository_allowlisted=allowlisted,
            publication_scope=publication is not None,
            gate_status=None if publication is None else publication.status,
            decision_id=None if publication is None else publication.decision_id,
            decision_digest=None if publication is None else publication.digest,
            rationale_codes=() if publication is None else tuple(publication.rationale_codes),
            check_status_counts=checks,
            claim_support_counts=claims,
        )


class SettingsPublishers(PublisherResolver):
    """Maps an attachment's publish grant name to a configured publication adapter.

    ``github-app`` builds a GitHub App adapter; ``bitbucket-publish`` builds a Bitbucket
    adapter with the separate publish token. Any other name, a provider mismatch, or the
    global switch being off yields no port: the read token is never used to publish.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def for_attachment(self, attachment: RepositoryAttachment) -> PublicationPort | None:
        settings = self._settings
        if not settings.publication_enabled or not attachment.publication_enabled:
            return None
        grant = attachment.publish_grant_ref
        if grant not in settings.publish_grants:
            return None
        kind = attachment.repository.provider_kind
        if grant == "github-app" and kind == "github":
            assert settings.github_app_private_key_path is not None
            return GitHubPublicationAdapter(
                base_url=settings.github_base_url,
                app_id=settings.github_app_id.strip(),
                private_key_path=str(settings.github_app_private_key_path),
            )
        if grant == "bitbucket-publish" and kind == "bitbucket_dc":
            return BitbucketPublicationAdapter(
                base_url=settings.bitbucket_base_url,
                publish_token=settings.bitbucket_publish_token.get_secret_value(),
            )
        return None


@dataclass
class ProgramServices:
    store: SQLiteProgramStore
    projects: ProjectService
    pointers: PointerService
    transactions: TransactionService
    promotion: PromotionService
    reconciliation: ReconciliationService
    resolution: ResolutionService
    comparison: ComparisonService
    publication: PublicationService
    reviews: ReviewSource
    ids: IdFactory


class ProgramBinding:
    def __init__(
        self,
        settings: Settings,
        database_path: str,
        event_store: EventStore,
        *,
        publishers: PublisherResolver | None = None,
        ids: IdFactory | None = None,
    ) -> None:
        self.settings = settings
        self.database_path = database_path
        self.reviews = ReviewSource(settings, database_path, event_store)
        self.verification = VerificationSource(settings, database_path, self.reviews)
        self.publishers = publishers or SettingsPublishers(settings)
        self.ids = ids or RandomIdFactory()

    def store(self) -> SQLiteProgramStore:
        return SQLiteProgramStore(self.database_path)

    @contextmanager
    def services(self) -> Iterator[ProgramServices]:
        store = self.store()
        writes = self.settings.program_writes_enabled
        try:
            reconciliation = ReconciliationService(store)
            promotion = PromotionService(
                store,
                self.reviews,
                self.verification,
                reconciliation=reconciliation,
                writes_enabled=writes,
            )
            yield ProgramServices(
                store=store,
                projects=ProjectService(store, writes_enabled=writes, ids=self.ids),
                pointers=PointerService(store, writes_enabled=writes),
                transactions=TransactionService(store, writes_enabled=writes),
                promotion=promotion,
                reconciliation=reconciliation,
                resolution=ResolutionService(
                    store, self.reviews, promotion, ids=self.ids, writes_enabled=writes
                ),
                comparison=ComparisonService(store, self.reviews, self.verification),
                publication=PublicationService(
                    store,
                    self.reviews,
                    gates=self.verification,
                    evidence=self.verification,
                    publishers=self.publishers,
                    # Publication has its own rollback switch, separate from human writes.
                    writes_enabled=self.settings.publication_enabled,
                    ids=self.ids,
                ),
                reviews=self.reviews,
                ids=self.ids,
            )
        finally:
            store.close()

    # Review-flow integration ---------------------------------------------------------
    def integration(self) -> ReviewProgramIntegration:
        return ReviewProgramIntegration(self)

    def coverage_sink(self, run_id: str, side: str, coverage: SnapshotCoverage) -> None:
        """Persist the head snapshot's coverage; the base side stays in the step summary."""

        if side != "head":
            return
        with self.store() as store:
            store.put_coverage(run_id, coverage)

    def attachments_for(self, identity: RepositoryIdentity) -> tuple[RepositoryAttachment, ...]:
        with self.store() as store:
            return tuple(
                attachment
                for project in store.list_projects()
                for attachment in store.list_attachments(project.project_id)
                if attachment.repository == identity
            )

    def mark_access_lost(self, identity: RepositoryIdentity) -> tuple[str, ...]:
        """Access loss: a read 401/403/404 hides every attachment of that repository."""

        lost: list[str] = []
        with self.store() as store:
            for project in store.list_projects():
                for attachment in store.list_attachments(project.project_id):
                    if attachment.repository != identity or not attachment.visible:
                        continue
                    with store.transaction():
                        store.set_attachment_access(attachment.attachment_id, "access_lost")
                        store.append_event(
                            project.project_id,
                            "attachment_access_changed",
                            {"attachmentId": attachment.attachment_id, "status": "access_lost"},
                        )
                    lost.append(attachment.attachment_id)
        return tuple(lost)


class ReviewProgramIntegration:
    """``ProgramIntegration`` for review flows: seeds, reconciliation, publication only."""

    def __init__(self, binding: ProgramBinding) -> None:
        self._binding = binding

    def seeds(self, run_id: str) -> tuple[BehaviorSeed, ...]:
        identity = self._binding.reviews.identity(run_id)
        if identity is None:
            return ()
        visible = [a for a in self._binding.attachments_for(identity) if a.visible]
        if len(visible) != 1:
            # Seeding from several projects at once could mix identities; reconciliation
            # handles each attachment separately instead.
            return ()
        attachment = visible[0]
        seeds = []
        with self._binding.store() as store:
            for behavior in store.list_behaviors(attachment.project_id):
                if behavior.attachment_id != attachment.attachment_id or behavior.retired:
                    continue
                pointer = store.get_pointer(
                    attachment.project_id, behavior.project_behavior_id, "current"
                )
                if pointer is None:
                    continue
                record = store.get_revision(
                    attachment.project_id, behavior.project_behavior_id, pointer.revision
                )
                if record is not None:
                    seeds.append(BehaviorSeed(behavior.project_behavior_id, record.body))
        return tuple(seeds)

    def reconcile(
        self, run_id: str, comparison: BehaviorComparison, content_sha: str
    ) -> StageReport:
        identity = self._binding.reviews.identity(run_id)
        if identity is None:
            return StageReport("skipped", "repository_identity_unavailable")
        attachments = self._binding.attachments_for(identity)
        visible = [a for a in attachments if a.visible]
        if not visible:
            reason = "access_lost" if attachments else "repository_not_attached"
            return StageReport("skipped", reason)
        reviewed = self._binding.reviews.load(run_id, content_sha)
        coverage = None if reviewed is None else reviewed.coverage
        ids: list[str] = []
        reconciled = ambiguous = 0
        with self._binding.services() as services:
            for attachment in visible:
                run = services.reconciliation.reconcile(
                    attachment.project_id,
                    attachment.attachment_id,
                    comparison,
                    content_sha=content_sha,
                    run_id=run_id,
                    coverage=coverage,
                )
                ids.append(run.reconciliation_id)
                reconciled += sum(c.status == "reconciled" for c in run.candidates)
                ambiguous += sum(c.status == "ambiguous" for c in run.candidates)
        return StageReport(
            "recorded",
            details={
                "reconciliation_ids": ids,
                "reconciled": reconciled,
                "ambiguous": ambiguous,
                "attachments": len(visible),
            },
        )

    def report_access_failure(self, run_id: str, pr_url: str, category: str) -> None:
        if category not in {"unauthenticated", "forbidden", "not_found"}:
            return
        identity = identity_from_pr_url(self._binding.settings, pr_url)
        if identity is not None:
            self._binding.mark_access_lost(identity)

    def publish(self, run_id: str, content_sha: str) -> StageReport:
        if not self._binding.settings.publication_enabled:
            return StageReport("skipped", "publication_disabled")
        identity = self._binding.reviews.identity(run_id)
        if identity is None:
            return StageReport("skipped", "repository_identity_unavailable")
        enabled = [
            a
            for a in self._binding.attachments_for(identity)
            if a.visible and a.publication_enabled
        ]
        if not enabled:
            return StageReport("skipped", "publication_not_enabled")
        states: dict[str, int] = {}
        with self._binding.services() as services:
            for attachment in enabled:
                records = services.publication.publish(
                    PublicationRequest(
                        project_id=attachment.project_id,
                        attachment_id=attachment.attachment_id,
                        run_id=run_id,
                        content_sha=content_sha,
                    )
                )
                for record in records:
                    states[record.state] = states.get(record.state, 0) + 1
        return StageReport("recorded", details={"states": states, "attachments": len(enabled)})


__all__ = [
    "identity_from_pr_url",
    "ProgramBinding",
    "ProgramServices",
    "ReviewProgramIntegration",
    "ReviewSource",
    "SettingsPublishers",
    "VerificationSource",
    "provider_kind",
    "repository_identity",
]
