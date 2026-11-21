"""Application composition root for shared stores and per-run review resources."""

from __future__ import annotations

import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import httpx

from speccircuit_adapters import (
    BitbucketProvider,
    BitbucketRevisionArtifactProvider,
    FallbackLlmProvider,
    FoundryProvider,
    GitHubProvider,
    GitHubRevisionArtifactProvider,
    LocalGitRepository,
    LocalGitRevisionArtifactProvider,
    MarkdownKnowledgeStore,
    ModelFallbackWindow,
    NpmRegistry,
    SQLiteVerificationStore,
    azure_cli_token_provider,
)
from speccircuit_adapters.migrations import require_head
from speccircuit_core.events import EventType, Recorder, SQLiteEventStore
from speccircuit_core.events.models import Event, NewEvent, compute_content_hash
from speccircuit_core.events.store import sqlite_path
from speccircuit_core.graph import GraphStore
from speccircuit_core.models import OperationContext
from speccircuit_core.ports import LlmProvider, ProviderAccessError
from speccircuit_core.program import RepositoryIdentity
from speccircuit_core.projections import ProjectionStore
from speccircuit_core.runtime import SQLitePromptStore, SQLiteRequestCache
from speccircuit_pr_review import (
    LlmBehaviorAnalyzer,
    LocalReviewDependencies,
    LocalReviewOrchestrator,
    PrReviewArtifactStore,
    PrReviewConfig,
    PrReviewDependencies,
    PrReviewOrchestrator,
)
from speccircuit_verification.events import (
    cancellation_completed_payload,
    cancellation_requested_payload,
)

from .config import Settings
from .demo import (
    DemoBehaviorAnalyzer,
    DemoLlmProvider,
    DemoRevisionArtifactProvider,
    DemoVcsProvider,
)
from .program_binding import ProgramBinding, repository_identity
from .verification_binding import VerificationBinding, build_verification_binding


class _DiscardingEventStore:
    """Adapter-event sink for out-of-run reads (repository access checks); keeps nothing."""

    def __init__(self) -> None:
        self._seq = 0

    def append(self, event: NewEvent) -> Event:
        self._seq += 1
        return Event(
            **event.model_dump(exclude={"seq", "content_hash"}),
            id=self._seq,
            seq=self._seq,
            content_hash=compute_content_hash(event, seq=self._seq),
        )

    def read(self, run_id: str, after_seq: int = 0) -> list[Event]:
        return []

    def read_all(self, after_id: int = 0) -> list[Event]:
        return []

    def close(self) -> None:
        return None


class AppContainer:
    """Own shared read/write stores and create isolated synchronous run resources."""

    def __init__(
        self,
        *,
        settings: Settings,
        database_path: str,
        event_store: SQLiteEventStore,
        projections: ProjectionStore,
        verification: VerificationBinding | None = None,
        program: ProgramBinding | None = None,
    ) -> None:
        self.settings = settings
        self.database_path = database_path
        self.event_store = event_store
        self.projections = projections
        self.projection_store = projections
        self.demo_mode = settings.demo_mode
        self.verification = verification
        # The persistent semantic program; always bound (its tables are part of the head
        # schema). Review flows only seed, reconcile, and optionally publish through it.
        self.program = program or ProgramBinding(settings, database_path, event_store)
        self._projection_lock = threading.RLock()
        self._admission_lock = threading.RLock()
        self._run_locks: dict[str, threading.RLock] = {}
        self._run_locks_lock = threading.Lock()
        self._recovery_lock = threading.Lock()
        self._recovery_candidates: set[str] = set()
        self._close_lock = threading.Lock()
        self._closed = False
        # Process-wide, so a deployment failing for one run moves the runs that follow.
        self.model_fallback = (
            ModelFallbackWindow(
                after_failures=settings.llm_fallback_after_failures,
                window_seconds=settings.llm_fallback_window_seconds,
            )
            if settings.llm_fallback_model.strip()
            else None
        )

        foundry_missing = not settings.demo_mode and (
            not settings.azure_foundry_base_url.strip()
            or (
                settings.azure_foundry_auth_mode == "api_key"
                and not self._secret(settings.azure_foundry_api_key).strip()
            )
        )
        missing: list[str] = []
        if not settings.effective_allowed_pr_hosts:
            missing.append("PR host allowlist")
        if not settings.demo_mode:
            if (
                not settings.vcs_base_url.strip()
                or not self._secret(settings.vcs_token).strip()
            ):
                label = "GitHub" if settings.vcs_provider == "github" else "Bitbucket"
                missing.append(f"{label} configuration")
            if foundry_missing:
                missing.append("Foundry configuration")
        self.review_ready = not missing
        self.unavailability_reason = None
        if not self.review_ready:
            self.unavailability_reason = (
                f"Review service unavailable: missing {', '.join(missing)}."
            )

        local_missing: list[str] = []
        if not settings.allowed_local_repository_roots:
            local_missing.append("local repository root allowlist")
        if foundry_missing:
            local_missing.append("Foundry configuration")
        self.local_review_ready = not local_missing
        self.local_unavailability_reason = None
        if not self.local_review_ready:
            self.local_unavailability_reason = (
                f"Local review service unavailable: missing {', '.join(local_missing)}."
            )

    @property
    def verification_mode(self) -> str:
        return "disabled" if self.verification is None else self.verification.rollout.mode

    @property
    def verification_ready(self) -> bool:
        return self.verification is not None and self.verification.ready

    @property
    def verification_unavailability_reason(self) -> str | None:
        if self.verification is None:
            return "Verification is not bound in this process."
        return self.verification.unavailability_reason

    def verification_store(self) -> SQLiteVerificationStore:
        """Open a verification store over the shared database; callers close it."""

        return SQLiteVerificationStore(self.database_path)

    def reconcile_verification(self) -> dict[str, list[str]]:
        """Startup reconciliation: interrupted attempts can never select; orphans die."""

        interrupted: tuple[str, ...] = ()
        store = self.verification_store()
        try:
            interrupted = store.reconcile_interrupted_attempts()
        finally:
            store.close()
        orphans: tuple[str, ...] = ()
        if self.verification is not None and self.verification.reconcile_orphans is not None:
            try:
                orphans = self.verification.reconcile_orphans()
            except Exception:  # noqa: BLE001 - startup must not die on a sandbox hiccup
                orphans = ()
        return {"interrupted_attempts": list(interrupted), "orphan_containers": list(orphans)}

    def cancel_verification(self, run_id: str) -> dict[str, list[str]]:
        """Persist cancellation intent for live attempts, then signal the executor.

        Idempotent: attempts already terminal or already flagged are reported without a
        second signal. The persisted intent is what keeps a late decision from becoming
        the active gate selection; the executor signal only ends the process tree.
        """

        store = self.verification_store()
        recorder = Recorder(self.event_store, run_id, "api")
        signalled: list[str] = []
        already: list[str] = []
        try:
            for request in store.list_requests(run_id):
                for record in store.list_attempts(request.request_id):
                    if record.is_terminal:
                        continue
                    if record.cancellation_requested:
                        already.append(record.attempt_id)
                        continue
                    store.request_attempt_cancellation(record.attempt_id)
                    recorder.record(
                        EventType.VERIFICATION_CANCELLATION_REQUESTED,
                        cancellation_requested_payload(request.request_id, record.attempt_id),
                    )
                    executor = None if self.verification is None else self.verification.executor
                    if executor is not None:
                        executor.cancel(record.attempt_id)
                    recorder.record(
                        EventType.VERIFICATION_CANCELLATION_COMPLETED,
                        cancellation_completed_payload(
                            request.request_id, record.attempt_id, status="signalled"
                        ),
                    )
                    signalled.append(record.attempt_id)
        finally:
            store.close()
        return {"cancelled": signalled, "already_requested": already}

    def _review_config(
        self, overrides: Mapping[str, object] | None = None
    ) -> PrReviewConfig:
        config = PrReviewConfig(
            tool_call_budget=self.settings.tool_call_budget,
            max_turns=self.settings.max_turns,
            max_tokens=self.settings.max_tokens,
            thinking=self.settings.thinking,
            temperature=self.settings.temperature,
            min_evidence_calls=self.settings.min_evidence_calls,
            max_gate_retries=self.settings.max_gate_retries,
            refutation_rounds=self.settings.review_refutation_rounds,
            challenge_reserve_fraction=self.settings.review_challenge_reserve_fraction,
            challenge_reserve_min=self.settings.review_challenge_reserve_min,
            repeated_result_limit=self.settings.review_repeated_result_limit,
            review_profiles_dir=self.settings.review_profiles_dir,
            max_blast_radius=self.settings.max_blast_radius,
            max_source_files=self.settings.max_source_files,
            max_dependency_depth=self.settings.max_dependency_depth,
            max_fetched_files=self.settings.review_max_fetched_files,
            max_read_chars=self.settings.review_max_read_chars,
            max_dependent_files=self.settings.review_max_dependent_files,
            max_behavior_requests=self.settings.max_behavior_requests,
            max_behavior_output_tokens=self.settings.max_behavior_output_tokens,
            max_behavior_candidates=self.settings.max_behavior_candidates,
            max_behavior_prompt_chars=self.settings.max_behavior_prompt_chars,
            response_cache_enabled=self.settings.response_cache_enabled,
            rate_card=self.settings.rate_card(),
            model=self.settings.review_model,
            max_unit_changed_lines=self.settings.review_max_unit_changed_lines,
            max_review_units=self.settings.review_max_units,
            strong_model=self.settings.review_strong_model,
            strong_unit_min_changed_lines=self.settings.review_strong_min_changed_lines,
            require_file_verdicts=self.settings.review_require_file_verdicts,
        )
        return replace(config, **overrides) if overrides else config

    def _llm_provider(
        self, recorder: Recorder, prompt_store: SQLitePromptStore | None
    ) -> LlmProvider:
        """The run's model client: bounded per call, behind the fallback window if set."""

        settings = self.settings
        credentials: dict[str, object] = (
            {
                "azure_ad_token_provider": azure_cli_token_provider(
                    resource=settings.azure_foundry_token_resource,
                    cli_path=settings.azure_cli_path,
                    ttl_seconds=settings.azure_cli_token_ttl_seconds,
                )
            }
            if settings.azure_foundry_auth_mode == "azure_cli"
            else {"api_key": self._secret(settings.azure_foundry_api_key)}
        )
        llm: LlmProvider = FoundryProvider(
            base_url=settings.azure_foundry_base_url,
            model=settings.default_model,
            recorder=recorder,
            prompt_retainer=prompt_store,
            timeout_seconds=settings.llm_request_timeout_seconds,
            **credentials,
        )
        if self.model_fallback is None:
            return llm
        return FallbackLlmProvider(
            llm,
            self.model_fallback,
            fallback_model=settings.llm_fallback_model,
            recorder=recorder,
        )

    def _vcs_provider(
        self, token: str, recorder: Recorder, client: httpx.Client
    ) -> GitHubProvider | BitbucketProvider:
        provider = GitHubProvider if self.settings.vcs_provider == "github" else BitbucketProvider
        return provider(
            base_url=self.settings.vcs_base_url,
            token=token,
            recorder=recorder,
            client=client,
        )

    def pull_request_head(self, pr_url: str) -> str | None:
        """The pull request's current head revision, or None when it cannot be read.

        Asked before a submission reuses an earlier run; like the access check, it runs
        outside any run, so its provider calls are not recorded.
        """

        if not self.review_ready:
            return None
        recorder = Recorder(_DiscardingEventStore(), "pull-request-head-check", "api")
        context = OperationContext(run_id="pull-request-head-check", actor="api")
        try:
            if self.demo_mode:
                return DemoVcsProvider(recorder).get_pull_request(pr_url, context).source_revision
            token = self._secret(self.settings.vcs_token)
            with httpx.Client(headers={"Authorization": f"Bearer {token}"}) as client:
                vcs = self._vcs_provider(token, recorder, client)
                return vcs.get_pull_request(pr_url, context).source_revision
        except Exception:  # unknown head: admission falls back to reusing the run
            return None

    @contextmanager
    def managed_orchestrator(
        self,
        run_id: str,
        *,
        config_overrides: Mapping[str, object] | None = None,
    ) -> Iterator[PrReviewOrchestrator]:
        """Build providers and SQLite snapshot connections in the calling thread.

        ``config_overrides`` re-bounds one operator-requested run; the analyzer holds its
        own config, so the override has to be applied here rather than inside the step.
        """

        if not self.review_ready:
            raise RuntimeError(self.unavailability_reason or "Review service unavailable.")
        recorder = Recorder(self.event_store, run_id, "api-adapters")
        graph_store: GraphStore | None = None
        artifacts: PrReviewArtifactStore | None = None
        cache: SQLiteRequestCache | None = None
        prompt_store: SQLitePromptStore | None = None
        http_client: httpx.Client | None = None
        registry_client: httpx.Client | None = None
        package_registry: NpmRegistry | None = None
        verification_store: SQLiteVerificationStore | None = None
        try:
            graph_store = GraphStore(self.database_path)
            artifacts = PrReviewArtifactStore(self.database_path)
            cache = SQLiteRequestCache(
                self.database_path,
                ttl_seconds=self.settings.response_cache_ttl_seconds,
                recorder=Recorder(self.event_store, run_id, "response-cache"),
            )
            if self.settings.prompt_retention_enabled:
                prompt_store = SQLitePromptStore(
                    self.database_path,
                    ttl_seconds=self.settings.prompt_retention_ttl_seconds,
                    recorder=Recorder(self.event_store, run_id, "prompt-store"),
                )
                prompt_store.purge_expired()
            # PrReviewConfig.__post_init__ range-checks every field, including overrides.
            config = self._review_config(config_overrides)
            revision_provider = None
            if self.demo_mode:
                vcs = DemoVcsProvider(recorder)
                llm = DemoLlmProvider(recorder)
                revision_provider = DemoRevisionArtifactProvider(recorder)
            else:
                token = self._secret(self.settings.vcs_token)
                http_client = httpx.Client(headers={"Authorization": f"Bearer {token}"})
                vcs = self._vcs_provider(token, recorder, http_client)
                if self.settings.vcs_provider == "github":
                    revision_provider = GitHubRevisionArtifactProvider(
                        base_url=self.settings.vcs_base_url,
                        recorder=recorder,
                        token=token,
                        client=http_client,
                    )
                else:
                    revision_provider = BitbucketRevisionArtifactProvider(
                        base_url=self.settings.vcs_base_url,
                        recorder=recorder,
                        token=token,
                        client=http_client,
                    )
                if self.settings.package_registry_url:
                    # Its own client: the VCS client carries the repository token.
                    registry_client = httpx.Client(timeout=30.0)
                    package_registry = NpmRegistry(
                        base_url=self.settings.package_registry_url,
                        recorder=recorder,
                        client=registry_client,
                    )
                llm = self._llm_provider(recorder, prompt_store)
            behavior_analyzer = (
                DemoBehaviorAnalyzer()
                if self.demo_mode
                else LlmBehaviorAnalyzer(
                    llm,
                    Recorder(self.event_store, run_id, "behavior-analyzer"),
                    config,
                )
            )
            knowledge = MarkdownKnowledgeStore(
                root=self.settings.knowledge_vault_path,
                recorder=recorder,
            )
            verification = None
            if self.verification is not None:
                verification_store = self.verification_store()
                verification = self.verification.dependencies(
                    run_id, store=verification_store, revision_provider=revision_provider
                )
            dependencies = PrReviewDependencies(
                vcs=vcs,
                llm=llm,
                knowledge=knowledge,
                event_store=self.event_store,
                graph_store=graph_store,
                artifacts=artifacts,
                behavior_analyzer=behavior_analyzer,
                cache=cache,
                verification=verification,
                coverage_sink=self.program.coverage_sink,
                program=self.program.integration(),
                package_registry=package_registry,
                revision_archive=(
                    revision_provider if self.settings.review_repository_search else None
                ),
            )
            yield PrReviewOrchestrator(dependencies, config)
        finally:
            if verification_store is not None:
                verification_store.close()
            if cache is not None:
                cache.close()
            if prompt_store is not None:
                prompt_store.close()
            if artifacts is not None:
                artifacts.close()
            if graph_store is not None:
                graph_store.close()
            if http_client is not None:
                http_client.close()
            if registry_client is not None:
                registry_client.close()

    def local_repository(self, repository_path: str | Path) -> LocalGitRepository:
        """Validate and bind one selected path to the configured default-deny roots."""

        return LocalGitRepository(
            repository_path,
            approved_roots=self.settings.allowed_local_repository_roots,
        )

    @contextmanager
    def managed_local_orchestrator(
        self,
        run_id: str,
        repository_path: str | Path,
        *,
        config_overrides: Mapping[str, object] | None = None,
    ) -> Iterator[LocalReviewOrchestrator]:
        """Build a local immutable comparison and its staged behavior analyzer."""

        if not self.local_review_ready:
            raise RuntimeError(
                self.local_unavailability_reason or "Local review service unavailable."
            )
        repository = self.local_repository(repository_path)
        recorder = Recorder(self.event_store, run_id, "local-review-adapters")
        artifacts: PrReviewArtifactStore | None = None
        prompt_store: SQLitePromptStore | None = None
        verification_store: SQLiteVerificationStore | None = None
        try:
            artifacts = PrReviewArtifactStore(self.database_path)
            if self.settings.prompt_retention_enabled:
                prompt_store = SQLitePromptStore(
                    self.database_path,
                    ttl_seconds=self.settings.prompt_retention_ttl_seconds,
                    recorder=Recorder(self.event_store, run_id, "prompt-store"),
                )
                prompt_store.purge_expired()
            config = self._review_config(config_overrides)
            if self.demo_mode:
                behavior_analyzer = DemoBehaviorAnalyzer()
            else:
                llm = self._llm_provider(recorder, prompt_store)
                behavior_analyzer = LlmBehaviorAnalyzer(
                    llm,
                    Recorder(self.event_store, run_id, "behavior-analyzer"),
                    config,
                )
            verification = None
            if self.verification is not None:
                verification_store = self.verification_store()
                verification = self.verification.dependencies(
                    run_id,
                    store=verification_store,
                    revision_provider=LocalGitRevisionArtifactProvider(repository),
                )
            dependencies = LocalReviewDependencies(
                repository=repository,
                repository_label=f"local/{repository.root.name}",
                event_store=self.event_store,
                artifacts=artifacts,
                behavior_analyzer=behavior_analyzer,
                verification=verification,
                coverage_sink=self.program.coverage_sink,
                program=self.program.integration(),
            )
            yield LocalReviewOrchestrator(dependencies, config)
        finally:
            if verification_store is not None:
                verification_store.close()
            if prompt_store is not None:
                prompt_store.close()
            if artifacts is not None:
                artifacts.close()

    def check_repository_access(
        self, pr_url: str
    ) -> tuple[RepositoryIdentity | None, str]:
        """Re-verify read access with the configured *read* credential.

        Returns the repository identity the PR resolves to and ``verified`` or
        ``access_lost``. A 401/403/404 means access is lost; other failures raise.
        """

        recorder = Recorder(_DiscardingEventStore(), "repository-access-check", "api")
        context = OperationContext(run_id="repository-access-check", actor="api")
        http_client: httpx.Client | None = None
        try:
            if self.demo_mode:
                vcs = DemoVcsProvider(recorder)
            else:
                token = self._secret(self.settings.vcs_token)
                http_client = httpx.Client(headers={"Authorization": f"Bearer {token}"})
                vcs = self._vcs_provider(token, recorder, http_client)
            try:
                metadata = vcs.get_pull_request(pr_url, context)
            except ProviderAccessError:
                return None, "access_lost"
            return repository_identity(self.settings, metadata, None), "verified"
        finally:
            if http_client is not None:
                http_client.close()

    def admission_lock(self) -> threading.RLock:
        """Serialize duplicate detection and durable admission in this process."""

        return self._admission_lock

    def operation_lock(self, run_id: str) -> threading.RLock:
        """Return the stable lock serializing operations for one run."""

        with self._run_locks_lock:
            return self._run_locks.setdefault(run_id, threading.RLock())

    def identify_recovery_candidates(self) -> set[str]:
        """Persist and snapshot nonterminal runs that predate this process lifespan."""

        candidates: set[str] = set()
        for row in self.projections.list_runs():
            if row.get("status") not in {"queued", "running", "interrupted"}:
                continue
            run_id = str(row["run_id"])
            candidates.add(run_id)
            events = list(self.event_store.read(run_id))
            latest = events[-1] if events else None
            if latest is not None and str(latest.type) != EventType.RUN_INTERRUPTED:
                Recorder(self.event_store, run_id, "api").record(
                    EventType.RUN_INTERRUPTED,
                    {"reason": "process_restart"},
                )
        if candidates:
            self.catch_up()
        with self._recovery_lock:
            self._recovery_candidates = candidates
            return set(candidates)

    def is_recovery_candidate(self, run_id: str) -> bool:
        with self._recovery_lock:
            return run_id in self._recovery_candidates

    def claim_recovery(self, run_id: str) -> bool:
        """Atomically claim one startup recovery candidate."""

        with self._recovery_lock:
            if run_id not in self._recovery_candidates:
                return False
            self._recovery_candidates.remove(run_id)
            return True

    def restore_recovery_candidate(self, run_id: str) -> None:
        with self._recovery_lock:
            self._recovery_candidates.add(run_id)

    def catch_up(self) -> int:
        """Serialize projection catch-up across request and background threads."""

        with self._projection_lock:
            return self.projections.catch_up(self.event_store)

    def close(self) -> None:
        """Close shared stores once at application shutdown."""

        with self._close_lock:
            if self._closed:
                return
            self.projections.close()
            self.event_store.close()
            self._closed = True

    @staticmethod
    def _secret(value: object) -> str:
        getter = getattr(value, "get_secret_value", None)
        return getter() if callable(getter) else str(value or "")


def build_container(
    settings: Settings,
    *,
    verification: VerificationBinding | None = None,
) -> AppContainer:
    """Build both shared stores over the one configured SQLite database file.

    The verification binding is resolved from settings unless a caller (tests, the
    acceptance command) injects one. In shadow/blocking modes a failed sandbox preflight
    raises before any store opens, unless demo mode or the require-sandbox switch says
    otherwise. A database that is not exactly at the migration head is refused first
    (``SchemaBehindHeadError`` and friends); nothing here ever migrates it.
    """

    path = sqlite_path(settings.database_url)
    # Never auto-upgrade: the operator runs ``speccircuit-db upgrade`` (backup first) while the
    # service is stopped. Below head, ahead, drifted, or unmanaged databases are refused.
    require_head(path)
    binding = verification or build_verification_binding(settings)
    events = SQLiteEventStore(settings.database_url)
    try:
        projections = ProjectionStore(
            settings.database_url, rate_card=settings.rate_card()
        )
    except Exception:
        events.close()
        raise
    return AppContainer(
        settings=settings,
        database_path=path,
        event_store=events,
        projections=projections,
        verification=binding,
    )
