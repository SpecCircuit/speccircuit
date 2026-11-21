"""One harness per provider deployment shape; every contract scenario runs on each.

A provider may declare a capability ``unsupported`` only with an explicit reason in
``Harness.unsupported``; scenarios then assert that reason and exercise the provider's
alternative path. No contract scenario is ever skipped.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from speccircuit_adapters.vcs import BitbucketProvider, GitHubProvider
from speccircuit_adapters.vcs._http import RetryingSender, RetryPolicy
from speccircuit_core.events import Recorder, SQLiteEventStore
from speccircuit_core.models import OperationContext
from support.db import migrated_url
from support.provider_fakes import BitbucketFake, FakeServer, GitHubFake, authorized_client

NOW = 1_800_000_000.0
CONTRACT_POLICY = RetryPolicy(
    max_attempts=4, base_delay_seconds=0.5, max_delay_seconds=30.0, max_total_delay_seconds=60.0
)


@dataclass
class Harness:
    name: str
    kind: str
    fake: FakeServer
    provider: GitHubProvider | BitbucketProvider
    pr_url: str
    equivalent_urls: tuple[str, ...]
    hostile_urls: tuple[str, ...]
    events: SQLiteEventStore
    sleeps: list[float] = field(default_factory=list)
    unsupported: dict[str, str] = field(default_factory=dict)

    @property
    def context(self) -> OperationContext:
        return OperationContext(run_id="contract", actor="test")

    def metadata(self):
        return self.provider.get_pull_request(self.pr_url, self.context)

    def event_payloads(self) -> str:
        return "".join(str(event.payload) for event in self.events.read("contract"))


def _github(name: str, base_url: str, fake: GitHubFake, tmp_path: Path) -> Harness:
    events = SQLiteEventStore(migrated_url(tmp_path / 'contract-events.sqlite'))
    sleeps: list[float] = []
    retry = RetryingSender(
        CONTRACT_POLICY, sleep=sleeps.append, clock=lambda: NOW, jitter=lambda: 0.0
    )
    provider = GitHubProvider(
        base_url=base_url,
        recorder=Recorder(events, "contract", "test"),
        client=authorized_client(fake.transport()),
        retry=retry,
    )
    host = base_url.removeprefix("https://")
    upper = host.upper()
    return Harness(
        name=name,
        kind="github",
        fake=fake,
        provider=provider,
        pr_url=f"{base_url}/acme/widgets/pull/7",
        equivalent_urls=(
            f"https://{upper}/acme/widgets/pull/7",
            f"https://{host}:443/acme/widgets/pull/7",
            f"https://{host}/acme/widgets/pull/7/",
            f"https://{host}/ACME/Widgets/pull/7",
        ),
        hostile_urls=(
            f"https://user:pw@{host}/acme/widgets/pull/7",
            f"https://{host}/acme/widgets/pull/7?x=1",
            f"https://{host}/acme/widgets/pull/7#frag",
            "https://evil.example.test/acme/widgets/pull/7",
            f"http://{host}/acme/widgets/pull/7",
            f"https://{host}:8443/acme/widgets/pull/7",
            f"https://{host}/acme/widgets/pull/7/files",
            f"https://{host}/acme/%2e%2e/pull/7",
            f"https://{host}/acme/widgets/pull/07",
        ),
        events=events,
        sleeps=sleeps,
        unsupported={
            "paged_file_listing": (
                "GitHub's tree endpoint is not paginated; a truncated recursive tree "
                "falls back to a bounded non-recursive directory walk instead"
            ),
        },
    )


def _bitbucket(tmp_path: Path) -> Harness:
    fake = BitbucketFake()
    events = SQLiteEventStore(migrated_url(tmp_path / 'contract-events.sqlite'))
    sleeps: list[float] = []
    retry = RetryingSender(
        CONTRACT_POLICY, sleep=sleeps.append, clock=lambda: NOW, jitter=lambda: 0.0
    )
    provider = BitbucketProvider(
        base_url="https://stash.example.test/bitbucket",
        recorder=Recorder(events, "contract", "test"),
        client=authorized_client(fake.transport()),
        retry=retry,
    )
    path = "projects/ACME/repos/widgets/pull-requests/7"
    return Harness(
        name="bitbucket_dc",
        kind="bitbucket_dc",
        fake=fake,
        provider=provider,
        pr_url=f"https://stash.example.test/bitbucket/{path}",
        equivalent_urls=(
            f"https://STASH.example.test/bitbucket/{path}",
            f"https://stash.example.test:443/bitbucket/{path}",
            f"https://stash.example.test/bitbucket/{path}/",
            "https://stash.example.test/bitbucket/projects/acme/repos/WIDGETS/pull-requests/7",
        ),
        hostile_urls=(
            f"https://user:pw@stash.example.test/bitbucket/{path}",
            f"https://stash.example.test/bitbucket/{path}?x=1",
            f"https://stash.example.test/bitbucket/{path}#frag",
            f"https://evil.example.test/bitbucket/{path}",
            f"http://stash.example.test/bitbucket/{path}",
            f"https://stash.example.test:8443/bitbucket/{path}",
            f"https://stash.example.test/{path}",
            "https://stash.example.test/bitbucket/projects/ACME/repos/%2e%2e/pull-requests/7",
            f"https://stash.example.test/bitbucket/{path}/diff",
        ),
        events=events,
        sleeps=sleeps,
        unsupported={
            "tree_truncation": (
                "Bitbucket's files endpoint is paginated and never reports a truncated "
                "tree; completeness is proven by following every page instead"
            ),
        },
    )


DEPLOYMENTS = ("github.com", "ghes", "bitbucket_dc")


def build_harness(deployment: str, tmp_path: Path) -> Harness:
    if deployment == "github.com":
        return _github("github.com", "https://github.com", GitHubFake(), tmp_path)
    if deployment == "ghes":
        return _github(
            "ghes",
            "https://ghe.example.test",
            GitHubFake(api_origin="https://ghe.example.test", api_prefix="/api/v3"),
            tmp_path,
        )
    if deployment == "bitbucket_dc":
        return _bitbucket(tmp_path)
    raise ValueError(f"unknown deployment {deployment!r}")
