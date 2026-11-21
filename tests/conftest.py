"""Shared pytest fixtures.

Settings read a developer's local ``.env`` and ``SPECCIRCUIT_*`` environment by
default. Isolate the suite from both so assertions test ``config.py`` defaults,
not whatever is configured on the machine running the tests. This runs at
conftest import (before any test module is collected) because
``speccircuit_api.main`` builds its app from settings at import time.
"""

from __future__ import annotations

import os

import pytest

from speccircuit_api.config import Settings
from support.db import migrated_url, session_directory

for _key in [key for key in os.environ if key.startswith("SPECCIRCUIT_")]:
    del os.environ[_key]
Settings.model_config["env_file"] = None

# Production shadow/blocking rollout refuses to start without rootless Podman and the
# pinned image. The suite runs on hosts without them, so the requirement is lifted here
# for every container the tests build; tests that assert the refusal pass
# ``verification_require_sandbox=True`` explicitly.
os.environ["SPECCIRCUIT_VERIFICATION_REQUIRE_SANDBOX"] = "false"
# Keep per-run evidence artifacts written by test containers out of the checkout.
_ARTIFACT_ROOT = str(session_directory("speccircuit-test-verification-"))
os.environ["SPECCIRCUIT_VERIFICATION_ARTIFACT_ROOT"] = _ARTIFACT_ROOT
os.environ["SPECCIRCUIT_VERIFICATION_WORKSPACE_ROOT"] = os.path.join(_ARTIFACT_ROOT, "workspaces")
# ``speccircuit_api.main`` builds its default container at import, and the container refuses a
# database below the migration head. Point the default at a migrated scratch database
# instead of ``./speccircuit.db`` in the checkout.
os.environ["SPECCIRCUIT_DATABASE_URL"] = migrated_url(
    os.path.join(_ARTIFACT_ROOT, "default.sqlite")
)

_CI_MARKERS = ("CI", "GITHUB_ACTIONS", "GITLAB_CI", "BITBUCKET_BUILD_NUMBER", "TF_BUILD")


def live_providers_confirmed(config: pytest.Config) -> bool:
    """Live provider tests run only on an operator's explicit, local request."""

    if any(os.environ.get(marker) for marker in _CI_MARKERS):
        return False
    selected = "live_provider" in (config.getoption("markexpr", default="") or "")
    return selected and os.environ.get("LIVE_PROVIDER_CONFIRM") == "1"


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Deselect ``live_provider`` tests unless explicitly confirmed (never in CI)."""

    if live_providers_confirmed(config):
        return
    live = [item for item in items if item.get_closest_marker("live_provider")]
    if live:
        config.hook.pytest_deselected(items=live)
        items[:] = [item for item in items if not item.get_closest_marker("live_provider")]
