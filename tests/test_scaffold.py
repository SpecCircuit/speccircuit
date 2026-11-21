"""Smoke tests for the walking-skeleton scaffold.

These assert only that the uv workspace is wired correctly: every package
imports, and the FastAPI health route reports them. Real behavior is tested as
the platform core lands in later step-1 work.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

import speccircuit_adapters
import speccircuit_core
import speccircuit_pr_review
from speccircuit_api.main import app


def test_packages_import() -> None:
    assert speccircuit_core.__version__
    assert speccircuit_adapters.__version__
    assert speccircuit_pr_review.__version__


def test_health_route_reports_workspace() -> None:
    client = TestClient(app)
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert set(body["packages"]) == {"core", "adapters", "pr_review"}
    # Config loads and is exposed (defaults from config.py). A bare-string
    # SPECCIRCUIT_LLM_MODEL resolves every tier to the same deployment.
    assert body["config"]["llm_model"] == "claude-opus-4-8"
    assert body["config"]["llm_model_review"] == "claude-opus-4-8"
    assert body["config"]["tool_call_budget"] == 12
