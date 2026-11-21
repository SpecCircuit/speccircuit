"""Contract-suite fixture: every scenario runs once per provider deployment shape."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from contract_harness import DEPLOYMENTS, Harness, build_harness


@pytest.fixture(params=DEPLOYMENTS)
def harness(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Harness]:
    built = build_harness(request.param, tmp_path)
    yield built
    built.events.close()
