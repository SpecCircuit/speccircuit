"""Shared setup for program API, CLI, and parity tests over the demo product."""

from __future__ import annotations

from pathlib import Path

from speccircuit_api.config import Settings
from speccircuit_api.demo import DEMO_PR_URL
from speccircuit_core.behavior import (
    ActionStep,
    BehaviorComparison,
    BehaviorComparisonSummary,
    BehaviorModel,
    SourceRef,
    create_behavior_comparison_item,
)
from speccircuit_core.models import PRMetadata
from speccircuit_pr_review import PrReviewArtifactStore
from support.db import migrated_url

OPERATOR = "operator.alice"
DEMO_HOST = "demo.local"
DEMO_REPOSITORY = "DEMO/sample"


def program_settings(tmp_path: Path, name: str = "program.sqlite", **fields) -> Settings:
    values = {
        "database_url": migrated_url(tmp_path / name),
        "knowledge_vault_path": tmp_path / "knowledge",
        "demo_mode": True,
        "allowed_pr_hosts": (DEMO_HOST,),
        "max_source_files": 10,
        "max_turns": 4,
        "tool_call_budget": 4,
        "operator_id": OPERATOR,
        "program_writes_enabled": True,
    }
    values.update(fields)
    return Settings(**values)


def seed_renamed_review(database_path: str, run_id: str, promoted: BehaviorModel) -> str:
    """Persist a deterministic review whose only behavior is a fresh-ID rename of
    ``promoted`` (head side), so reconciliation must report a heuristic candidate.

    Returns the comparison content SHA. The run reviewed PR 1 of the demo repository.
    """

    base_sha = (
        promoted.body[0].source_refs[0].revision if promoted.body[0].source_refs else "a" * 40
    )
    head_sha = "c" * 40 if base_sha != "c" * 40 else "d" * 40
    step = promoted.body[0]
    renamed = BehaviorModel(
        id="behavior_fresh_rename",
        title=f"{promoted.title} for orders",
        description=promoted.description,
        body=(
            ActionStep(
                id="step_fresh_return",
                title=getattr(step, "title", "Return total"),
                source_refs=(
                    SourceRef(
                        repo_relative_path=step.source_refs[0].repo_relative_path
                        if step.source_refs
                        else "src/service.ts",
                        revision=head_sha,
                        start_line=4,
                        end_line=4,
                        role="implementation",
                    ),
                ),
            ),
        ),
    )
    item = create_behavior_comparison_item(
        id="impact_fresh_rename",
        title=renamed.title,
        classification="behavior_added",
        confidence="medium",
        before=None,
        after=renamed,
        summary="Synthetic renamed behavior",
    )
    comparison = BehaviorComparison(
        id="comparison_synthetic_rename",
        repository=DEMO_REPOSITORY,
        base_sha=base_sha,
        head_sha=head_sha,
        status="complete",
        summary=BehaviorComparisonSummary(
            modified_behaviors=0, added_behaviors=1, removed_behaviors=0, uncertain_behaviors=0
        ),
        behaviors=(item,),
    )
    with PrReviewArtifactStore(database_path) as artifacts:
        artifacts.save_metadata(
            run_id,
            PRMetadata(
                url=DEMO_PR_URL,
                repository=DEMO_REPOSITORY,
                pull_request_id="1",
                title="Synthetic rename",
                author="fixture",
                source_branch="feature/rename",
                target_branch="main",
                source_revision=head_sha,
                target_revision=base_sha,
            ),
        )
        artifacts.save_behavior_comparison(run_id, comparison)
    from speccircuit_core.behavior import compute_comparison_content_sha

    return compute_comparison_content_sha(comparison)
