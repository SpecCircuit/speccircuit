"""Retrieval of feedback, knowledge, and project history is off.

Reviewer feedback, knowledge-vault notes, and persistent-program text (titles, rationales)
from earlier work never reach a model prompt. Retrieval ships disabled because no
preregistered evaluation has shown an improvement. The head revision's own
``.claude/rules`` files are review input, not retrieval, and are unaffected.
"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from speccircuit_api import demo
from speccircuit_api.bootstrap import build_container
from speccircuit_api.demo import DEMO_PR_URL
from speccircuit_api.main import create_app
from support.program_api import DEMO_HOST, DEMO_REPOSITORY, program_settings

FEEDBACK_CANARY = "FEEDBACK-CANARY-7f3a9c"
KNOWLEDGE_CANARY = "KNOWLEDGE-CANARY-1b2c3d"
PROGRAM_CANARY = "PROGRAM-CANARY-9e8d7c"


def test_no_feedback_knowledge_or_program_text_reaches_a_prompt(tmp_path, monkeypatch) -> None:
    prompts: list[str] = []
    original = demo.DemoLlmProvider.complete

    def capture(self, request, context):
        prompts.append(request.model_dump_json())
        return original(self, request, context)

    monkeypatch.setattr(demo.DemoLlmProvider, "complete", capture)
    settings = program_settings(tmp_path)
    vault = settings.knowledge_vault_path
    vault.mkdir(parents=True, exist_ok=True)
    (vault / "planted.md").write_text(f"# Planted note\n\n{KNOWLEDGE_CANARY}\n")
    container = build_container(settings)
    with TestClient(create_app(container)) as client:
        first = client.post("/api/runs", json={"pr_url": DEMO_PR_URL}).json()["id"]
        detail = client.get(f"/api/runs/{first}").json()
        comparison = client.get(f"/api/runs/{first}/behavior-comparison").json()["comparison"]
        feedback = client.post(
            f"/api/runs/{first}/behavior-comparison/feedback",
            json={
                "schemaVersion": 1,
                "comparisonId": comparison["id"],
                "comparisonContentSha": detail["behavior_comparison"]["content_sha"],
                "baseSha": comparison["baseSha"],
                "headSha": comparison["headSha"],
                "behaviorReviewId": comparison["behaviors"][0]["id"],
                "verdict": "incorrect",
                "correction": FEEDBACK_CANARY,
                "comment": FEEDBACK_CANARY,
            },
        )
        assert feedback.status_code == 201, feedback.text
        client.post("/api/projects", json={"projectId": "prj_ret", "name": PROGRAM_CANARY})
        client.post(
            "/api/projects/prj_ret/attachments",
            json={
                "attachmentId": "att_ret",
                "providerKind": "bitbucket_dc",
                "host": DEMO_HOST,
                "repositoryKey": DEMO_REPOSITORY,
            },
        )
        promoted = client.post(
            "/api/projects/prj_ret/promotions",
            json={
                "attachmentId": "att_ret",
                "runId": first,
                "comparisonContentSha": detail["behavior_comparison"]["content_sha"],
                "comparisonItemId": comparison["behaviors"][0]["id"],
                "side": "before",
                "rationale": PROGRAM_CANARY,
            },
        )
        assert promoted.status_code == 201, promoted.text

        prompts.clear()
        second = client.post("/api/runs", json={"pr_url": DEMO_PR_URL, "force": True})
        assert client.get(f"/api/runs/{second.json()['id']}").json()["status"] == "completed"

    assert prompts, "the review made no model request; the test would prove nothing"
    joined = "\n".join(prompts)
    for canary in (FEEDBACK_CANARY, KNOWLEDGE_CANARY, PROGRAM_CANARY):
        assert canary not in joined
    assert json.loads(prompts[0])["system"]
