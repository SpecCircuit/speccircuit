"""Operator-only live provider checks.

Deselected by default and always in CI. To run against an approved non-sensitive
repository, an operator sets ``LIVE_PROVIDER_CONFIRM=1`` plus the variables below and
runs ``uv run pytest -m live_provider tests/provider_contract``. Assertions never print
source, provider bodies, or credentials; record the results by hand.

* ``LIVE_PROVIDER_KIND``: ``github`` or ``bitbucket_dc``
* ``LIVE_PROVIDER_BASE_URL``: the web origin PR URLs are pasted from
* ``LIVE_PROVIDER_TOKEN``: a read-only token for the acceptance repository
* ``LIVE_PROVIDER_PR_URL``: an approved pull request on that repository
"""

from __future__ import annotations

import os
from pathlib import Path

import httpx
import pytest

from speccircuit_adapters.vcs import (
    BitbucketProvider,
    BitbucketRevisionArtifactProvider,
    GitHubProvider,
    GitHubRevisionArtifactProvider,
)
from speccircuit_core.events import Recorder, SQLiteEventStore
from speccircuit_core.execution import SourceRevision
from speccircuit_core.models import OperationContext
from speccircuit_core.ports import ProviderAuthenticationError, ensure_head_unchanged
from support.db import migrated_url
from support.execution_fakes import InMemoryArtifactStore

pytestmark = pytest.mark.live_provider
_CONTEXT = OperationContext(run_id="live-provider", actor="operator")


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        pytest.fail(f"{name} is required for a confirmed live provider run")
    return value


def _providers(tmp_path: Path, token: str):
    kind = _required("LIVE_PROVIDER_KIND")
    base_url = _required("LIVE_PROVIDER_BASE_URL")
    events = SQLiteEventStore(migrated_url(tmp_path / 'live-events.sqlite'))
    recorder = Recorder(events, "live-provider", "operator")
    client = httpx.Client(headers={"Authorization": f"Bearer {token}"}, timeout=60)
    if kind == "github":
        reads = GitHubProvider(base_url=base_url, recorder=recorder, client=client)
        archive = GitHubRevisionArtifactProvider(
            base_url=base_url, recorder=recorder, client=client
        )
    elif kind == "bitbucket_dc":
        reads = BitbucketProvider(base_url=base_url, recorder=recorder, client=client)
        archive = BitbucketRevisionArtifactProvider(
            base_url=base_url, recorder=recorder, client=client
        )
    else:
        pytest.fail("LIVE_PROVIDER_KIND must be github or bitbucket_dc")
    return reads, archive, events, client


def test_live_reads_succeed_and_stay_pinned(tmp_path: Path) -> None:
    reads, archive, events, client = _providers(tmp_path, _required("LIVE_PROVIDER_TOKEN"))
    try:
        metadata = reads.get_pull_request(_required("LIVE_PROVIDER_PR_URL"), _CONTEXT)
        assert metadata.source_revision and metadata.target_revision
        assert ensure_head_unchanged(reads, metadata, _CONTEXT) == metadata.source_revision
        diff = reads.get_diff(metadata, _CONTEXT)
        assert diff.head_revision == metadata.source_revision
        files = reads.list_repository_files(metadata, _CONTEXT)
        assert files
        reads.list_comments(metadata, _CONTEXT)
        identity = reads.repository_identity(metadata.url)
        assert identity.repository
        store = InMemoryArtifactStore()
        source = archive.materialize_revision(
            SourceRevision(
                repository=metadata.repository,
                base_sha=diff.base_revision,
                head_sha=diff.head_revision,
            ),
            store,
        )
        assert source.revision_artifact is not None
        assert source.revision_artifact.size_bytes > 0
    finally:
        client.close()
        events.close()


def test_live_invalid_token_is_an_authentication_failure(tmp_path: Path) -> None:
    reads, _, events, client = _providers(tmp_path, "invalid-token-for-acceptance")
    try:
        with pytest.raises(ProviderAuthenticationError) as rejected:
            reads.get_pull_request(_required("LIVE_PROVIDER_PR_URL"), _CONTEXT)
        assert rejected.value.category in {"unauthenticated", "forbidden"}
    finally:
        client.close()
        events.close()
