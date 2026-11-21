"""Opt-in, sanitized acceptance run against configured real providers."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from speccircuit_adapters import BitbucketProvider, GitHubProvider
from speccircuit_adapters.migrations import upgrade as upgrade_database
from speccircuit_core.events import Event, EventType, Recorder, SQLiteEventStore, replay_timeline
from speccircuit_core.models import OperationContext
from speccircuit_core.ports import (
    BinaryContentError,
    ProviderAuthenticationError,
    ProviderNotFoundError,
    ProviderRateLimitError,
    ProviderRetryExhaustedError,
    ensure_head_unchanged,
)
from speccircuit_pr_review import PrReviewArtifactStore

from .about import add_version_argument
from .bootstrap import AppContainer, build_container
from .config import Settings
from .validation import validate_pr_url

_CI_MARKERS = (
    "CI",
    "GITHUB_ACTIONS",
    "GITLAB_CI",
    "BITBUCKET_BUILD_NUMBER",
    "TF_BUILD",
    "JENKINS_URL",
)
_REQUIRED_VCS_OPERATIONS = {
    "get_pull_request",
    "get_diff",
    "list_repository_files",
    "get_file",
}
ExpectedFailure = Literal["authentication", "provider-rate", "provider-unavailable"]
_AUTHENTICATION_FAILURE_TYPES = frozenset(
    {
        "BitbucketAuthenticationError",
        "BitbucketPermissionError",
        "GitHubAuthenticationError",
        "GitHubPermissionError",
        "ProviderAuthenticationError",
        "ProviderPermissionError",
        "AuthenticationError",
        "PermissionDeniedError",
    }
)
_NOT_FOUND_FAILURE_TYPES = frozenset(
    {"BitbucketNotFoundError", "GitHubNotFoundError", "ProviderNotFoundError"}
)
_RATE_FAILURE_TYPES = frozenset(
    {"BitbucketRateLimitError", "GitHubRateLimitError", "ProviderRateLimitError", "RateLimitError"}
)
_UNAVAILABLE_FAILURE_TYPES = frozenset(
    {
        "BitbucketRetryExhaustedError",
        "GitHubRetryExhaustedError",
        "ProviderRetryExhaustedError",
    }
)
_REQUIRED_FAILURE_CATEGORY = {
    "authentication": "provider_authentication_failed",
    "provider-rate": "provider_rate_limited",
    "provider-unavailable": "provider_unavailable",
}
_PROVIDER_READ_OPERATIONS = _REQUIRED_VCS_OPERATIONS | {"current_head_revision"}


def _disposable_database(path: Path) -> str:
    """Create a throwaway head-schema database this command owns and deletes afterwards.

    The operator's database is never migrated here; only scratch state created inside the
    command's own temporary directory is built through the real migrations.
    """

    upgrade_database(path, backup_dir=path.parent / "backups")
    return f"sqlite:///{path}"


class AcceptanceFailure(RuntimeError):
    """A categorized acceptance failure whose underlying detail must not be printed."""

    def __init__(self, category: str, summary: dict[str, Any] | None = None) -> None:
        super().__init__(category)
        self.category = category
        self.summary = summary


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m speccircuit_api.acceptance",
        description="Run an approved PR through the configured real VCS and Foundry providers.",
    )
    add_version_argument(parser)
    parser.add_argument("--pr-url", required=True)
    parser.add_argument("--confirm-live-providers", action="store_true")
    parser.add_argument("--require-priced-cost", action="store_true")
    parser.add_argument(
        "--expect-failure",
        choices=("authentication", "provider-rate", "provider-unavailable"),
        help="Pass only if the live run observes this sanitized provider failure class.",
    )
    parser.add_argument(
        "--provider-reads-only",
        action="store_true",
        help=(
            "Exercise only the configured VCS provider's pinned reads (GitHub or Bitbucket "
            "Data Center), without an LLM call; output is counts and categories only."
        ),
    )
    return parser


def _completed_operations(events: Sequence[Event], adapter: str) -> set[str]:
    return {
        str(event.payload.get("operation"))
        for event in events
        if str(event.type) == EventType.ADAPTER_CALL_COMPLETED
        and event.payload.get("adapter") == adapter
    }


def _egress_operations(events: Sequence[Event], adapter: str) -> set[str]:
    return {
        str(event.payload.get("operation"))
        for event in events
        if str(event.type) == EventType.DATA_EGRESS
        and event.payload.get("adapter") == adapter
    }


def _has_adapter_failure(events: Sequence[Event], adapter: str) -> bool:
    return any(
        str(event.type) == EventType.ADAPTER_CALL_FAILED
        and event.payload.get("adapter") == adapter
        for event in events
    )


def _observed_failure_category(events: Sequence[Event]) -> str | None:
    failed = [
        event
        for event in events
        if str(event.type) == EventType.ADAPTER_CALL_FAILED
    ]
    exception_types = {
        str(event.payload.get("exception_type")) for event in failed
    }
    if exception_types & _AUTHENTICATION_FAILURE_TYPES:
        return "provider_authentication_failed"
    if exception_types & _NOT_FOUND_FAILURE_TYPES:
        return "provider_not_found"
    if exception_types & _RATE_FAILURE_TYPES:
        return "provider_rate_limited"
    if exception_types & _UNAVAILABLE_FAILURE_TYPES:
        return "provider_unavailable"
    if failed:
        return "provider_request_failed"
    return None


def _expected_failure_summary(
    events: Sequence[Event], expected: ExpectedFailure, vcs_provider: str
) -> dict[str, Any]:
    observed = _observed_failure_category(events)
    required = _REQUIRED_FAILURE_CATEGORY[expected]
    summary = {
        "status": "passed" if observed == required else "failed",
        "mode": f"expected_{expected.replace('-', '_')}_failure",
        "observed_category": observed or "no_provider_failure",
        "vcs_provider": vcs_provider,
    }
    if observed != required:
        raise AcceptanceFailure("expected_failure_not_observed", summary)
    return summary


def _exception_failure_category(error: Exception) -> str:
    if isinstance(error, ProviderAuthenticationError):
        return "provider_authentication_failed"
    if isinstance(error, ProviderNotFoundError):
        return "provider_not_found"
    if isinstance(error, ProviderRateLimitError):
        return "provider_rate_limited"
    if isinstance(error, ProviderRetryExhaustedError):
        return "provider_unavailable"
    return "acceptance_execution_failed"


def _deployment(settings: Settings) -> str:
    if settings.vcs_provider == "bitbucket":
        return "bitbucket_dc"
    hostname = (urlsplit(settings.github_base_url).hostname or "").casefold()
    return "github.com" if hostname in {"github.com", "www.github.com"} else "ghes"


def run_provider_acceptance(
    settings: Settings,
    pr_url: str,
    *,
    require_priced_cost: bool = False,
    expected_failure: ExpectedFailure | None = None,
    client_factory: Callable[[str], httpx.Client] | None = None,
) -> dict[str, Any]:
    """Exercise the configured provider's pinned reads only; no LLM, no source output.

    Records adapter events into a disposable database and reports operation names,
    counts, and sanitized categories. ``require_priced_cost`` has no meaning here and is
    accepted only so the CLI can dispatch both runners alike.
    """

    del require_priced_cost
    if settings.demo_mode:
        raise AcceptanceFailure("demo_mode_not_allowed")
    token = settings.vcs_token.get_secret_value().strip()
    base_url = settings.vcs_base_url.strip()
    if not token or not base_url:
        raise AcceptanceFailure("provider_configuration_incomplete")
    factory = client_factory or (
        lambda value: httpx.Client(headers={"Authorization": f"Bearer {value}"}, timeout=60)
    )
    run_id = str(uuid4())
    context = OperationContext(run_id=run_id, actor="acceptance")
    with tempfile.TemporaryDirectory(prefix="speccircuit-provider-acceptance-") as directory:
        events_store = SQLiteEventStore(_disposable_database(Path(directory) / "provider.db"))
        client = factory(token)
        try:
            recorder = Recorder(events_store, run_id, "acceptance")
            provider_class = GitHubProvider if settings.vcs_provider == "github" else (
                BitbucketProvider
            )
            provider = provider_class(base_url=base_url, recorder=recorder, client=client)
            counts: dict[str, int] = {}
            try:
                metadata = provider.get_pull_request(pr_url, context)
                diff = provider.get_diff(metadata, context)
                files = provider.list_repository_files(metadata, context)
                readable = next(
                    (
                        change.path
                        for change in diff.diff.files
                        if change.status != "deleted" and change.path in set(files)
                    ),
                    None,
                )
                if readable is not None:
                    with contextlib.suppress(BinaryContentError):
                        provider.get_file(metadata, readable, context)
                ensure_head_unchanged(provider, metadata, context)
                counts = {
                    "changed_file_count": len(diff.diff.files),
                    "repository_file_count": len(files),
                }
            except Exception:
                if expected_failure is None:
                    events = list(events_store.read(run_id))
                    raise AcceptanceFailure(
                        _observed_failure_category(events) or "provider_reads_failed"
                    ) from None
            events = list(events_store.read(run_id))
        finally:
            client.close()
            events_store.close()
    if expected_failure is not None:
        summary = _expected_failure_summary(events, expected_failure, settings.vcs_provider)
        return {**summary, "deployment": _deployment(settings)}
    adapter = settings.vcs_provider
    completed = _completed_operations(events, adapter)
    checks = {
        "vcs_reads": completed >= _PROVIDER_READ_OPERATIONS - {"get_file"},
        "vcs_egress": _egress_operations(events, adapter) >= _PROVIDER_READ_OPERATIONS
        - {"get_file"},
        "vcs_no_failures": not _has_adapter_failure(events, adapter),
        "head_pinned": "current_head_revision" in completed,
    }
    summary = {
        "status": "passed" if all(checks.values()) else "failed",
        "mode": "provider_reads",
        "checks": checks,
        "vcs_provider": adapter,
        "deployment": _deployment(settings),
        "event_count": len(events),
        **counts,
    }
    if not all(checks.values()):
        raise AcceptanceFailure("acceptance_checks_failed", summary)
    return summary


def _verify_knowledge(events: Sequence[Event], vault: Path) -> bool:
    writes = [event for event in events if str(event.type) == EventType.KNOWLEDGE_WRITTEN]
    if len(writes) != 1:
        return False
    event = writes[0]
    relative = event.payload.get("path")
    if not isinstance(relative, str):
        return False
    root = vault.resolve(strict=True)
    path = (root / relative).resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        return False
    data = path.read_bytes()
    return (
        len(data) == event.payload.get("byte_count")
        and hashlib.sha256(data).hexdigest() == event.payload.get("content_hash")
    )


def verify_acceptance(
    container: AppContainer,
    run_id: str,
    vault: Path,
    *,
    require_priced_cost: bool = False,
) -> dict[str, Any]:
    """Verify real-provider behavior from integrity-checked events and projections."""

    events = replay_timeline(container.event_store, run_id)
    container.catch_up()
    event_types = [str(event.type) for event in events]
    vcs_adapter = container.settings.vcs_provider
    vcs_completed = _completed_operations(events, vcs_adapter)
    vcs_egress = _egress_operations(events, vcs_adapter)
    foundry_completed = _completed_operations(events, "foundry")
    foundry_egress = _egress_operations(events, "foundry")
    token_events = [event for event in events if str(event.type) == EventType.TOKENS_USED]
    terminal = [item for item in event_types if item in {"run_completed", "run_failed"}]
    run = container.projections.get_run(run_id)
    projected_costs = container.projections.list_costs(run_id)
    with PrReviewArtifactStore(container.database_path) as artifacts:
        comparison = artifacts.load_behavior_comparison(run_id)
    useful_comparison = (
        comparison is not None
        and comparison.status in {"complete", "partial"}
        and bool(comparison.behaviors)
    )
    event_cost = sum(event.cost for event in token_events)
    rollup_cost = sum(float(row.get("cost") or 0.0) for row in projected_costs)
    projected_run_cost = float((run or {}).get("cost") or 0.0)
    cost_sources = {str(event.payload.get("cost_source")) for event in token_events}
    cost_source = (
        "provider"
        if "provider" in cost_sources
        else "configured"
        if "configured" in cost_sources
        else "unavailable"
    )
    checks = {
        "vcs_reads": vcs_completed >= _REQUIRED_VCS_OPERATIONS,
        "vcs_egress": vcs_egress >= _REQUIRED_VCS_OPERATIONS,
        "vcs_no_failures": not _has_adapter_failure(events, vcs_adapter),
        "foundry_call": "complete" in foundry_completed,
        "foundry_egress": "complete" in foundry_egress,
        "foundry_no_failures": not _has_adapter_failure(events, "foundry"),
        "model_routing": bool(token_events)
        and all(
            event.payload.get("model")
            in {container.settings.review_model, container.settings.review_strong_model}
            for event in token_events
        ),
        "usage_recorded": sum(event.tokens_in + event.tokens_out for event in token_events) > 0,
        "knowledge_write": _verify_knowledge(events, vault),
        "review_events": {"graph_built", "review_result"} <= set(event_types),
        "useful_behavior_comparison": useful_comparison,
        "terminal_completed": terminal == ["run_completed"]
        and event_types[-1] == "run_completed"
        and (run or {}).get("status") == "completed",
        "cost_reconciled": math.isclose(event_cost, rollup_cost, abs_tol=1e-9)
        and math.isclose(event_cost, projected_run_cost, abs_tol=1e-9),
        "priced_cost": not require_priced_cost or cost_source != "unavailable",
    }
    summary = {
        "status": "passed" if all(checks.values()) else "failed",
        "checks": checks,
        "vcs_provider": vcs_adapter,
        "event_count": len(events),
        "tokens_in": sum(event.tokens_in for event in token_events),
        "tokens_out": sum(event.tokens_out for event in token_events),
        "cache_read_tokens": sum(
            int(event.payload.get("cache_read_tokens") or 0) for event in token_events
        ),
        "cache_write_tokens": sum(
            int(event.payload.get("cache_write_tokens") or 0) for event in token_events
        ),
        "cost": event_cost,
        "cost_source": cost_source,
        "comparison_status": comparison.status if comparison is not None else "missing",
        "comparison_item_count": len(comparison.behaviors) if comparison is not None else 0,
    }
    if not all(checks.values()):
        raise AcceptanceFailure("acceptance_checks_failed", summary)
    return summary


def run_live_acceptance(
    settings: Settings,
    pr_url: str,
    *,
    require_priced_cost: bool = False,
    expected_failure: ExpectedFailure | None = None,
    container_factory: Callable[[Settings], AppContainer] = build_container,
) -> dict[str, Any]:
    """Execute one uncached full workflow using disposable local state."""

    if settings.demo_mode:
        raise AcceptanceFailure("demo_mode_not_allowed")
    if not settings.knowledge_vault_path.exists():
        settings.knowledge_vault_path.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=".speccircuit-acceptance-",
        dir=settings.knowledge_vault_path,
    ) as directory:
        root = Path(directory)
        vault = root / "knowledge"
        acceptance_settings = settings.model_copy(
            update={
                "database_url": _disposable_database(root / "acceptance.db"),
                "knowledge_vault_path": vault,
                "response_cache_enabled": False,
            }
        )
        try:
            container = container_factory(acceptance_settings)
        except Exception as error:
            raise AcceptanceFailure(_exception_failure_category(error)) from None
        run_id = str(uuid4())
        try:
            if not container.review_ready:
                raise AcceptanceFailure("provider_configuration_incomplete")
            with container.managed_orchestrator(run_id) as orchestrator:
                result = orchestrator.start(
                    pr_url,
                    run_id=run_id,
                    use_result_cache=False,
                )
            events = replay_timeline(container.event_store, run_id)
            if expected_failure is not None:
                return _expected_failure_summary(
                    events, expected_failure, container.settings.vcs_provider
                )
            if result.status != "completed":
                category = _observed_failure_category(events) or "workflow_not_completed"
                raise AcceptanceFailure(category)
            return verify_acceptance(
                container,
                run_id,
                vault,
                require_priced_cost=require_priced_cost,
            )
        finally:
            container.close()


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    settings_factory: Callable[[], Settings] = Settings,
    runner: Callable[..., dict[str, Any]] | None = None,
    provider_runner: Callable[..., dict[str, Any]] = run_provider_acceptance,
) -> int:
    """CLI entry point. Output is fixed-schema JSON and never includes exception text."""

    args = _parser().parse_args(argv)
    environment = os.environ if environ is None else environ
    if not args.confirm_live_providers:
        print(json.dumps({"status": "failed", "category": "confirmation_required"}))
        return 2
    if any(environment.get(marker) for marker in _CI_MARKERS):
        print(json.dumps({"status": "failed", "category": "ci_execution_refused"}))
        return 2
    try:
        settings = settings_factory()
        try:
            pr_url = validate_pr_url(
                args.pr_url,
                allowed_hosts=settings.effective_allowed_pr_hosts,
            )
        except ValueError as error:
            raise AcceptanceFailure("pr_url_not_allowed") from error
        selected = (
            provider_runner
            if args.provider_reads_only
            else (runner if runner is not None else run_live_acceptance)
        )
        summary = selected(
            settings,
            pr_url,
            require_priced_cost=args.require_priced_cost,
            expected_failure=args.expect_failure,
        )
    except AcceptanceFailure as error:
        output = error.summary or {"status": "failed"}
        output = {**output, "status": "failed", "category": error.category}
        print(json.dumps(output, sort_keys=True))
        return 1
    except Exception:
        print(json.dumps({"status": "failed", "category": "acceptance_execution_failed"}))
        return 1
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
