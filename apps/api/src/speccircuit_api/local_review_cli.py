"""Trusted local CLI for immutable TypeScript/JavaScript behavior reviews."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Sequence
from typing import Any
from uuid import uuid4

from speccircuit_core.behavior import compute_comparison_content_sha
from speccircuit_pr_review import PrReviewArtifactStore

from .about import add_version_argument
from .bootstrap import build_container
from .config import Settings
from .verification_view import build_verification_view


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="speccircuit-review-local",
        description=(
            "Compare two refs in an approved local Git repository without checkout."
        ),
    )
    add_version_argument(parser)
    parser.add_argument("--repository-path", required=True)
    parser.add_argument("--base-ref", required=True)
    parser.add_argument("--head-ref", required=True)
    parser.add_argument(
        "--no-merge-base",
        action="store_true",
        help="Compare the resolved base ref directly instead of its merge base with head.",
    )
    parser.add_argument(
        "--verification-text",
        action="store_true",
        help=(
            "Print the deterministic drakon_verification_text_v1 projections after the "
            "JSON summary. Needs no renderer, layout engine, or frontend."
        ),
    )
    return parser


def run_local_review(
    settings: Settings,
    repository_path: str,
    base_ref: str,
    head_ref: str,
    *,
    use_merge_base: bool = True,
) -> dict[str, Any]:
    """Execute and persist one local review, returning only non-source result metadata."""

    container = build_container(settings)
    run_id = str(uuid4())
    try:
        repository = container.local_repository(repository_path)
        canonical_path = str(repository.root)
        if not container.local_review_ready:
            raise RuntimeError("local review configuration is incomplete")
        with container.managed_local_orchestrator(run_id, canonical_path) as orchestrator:
            result = orchestrator.start(
                canonical_path,
                base_ref,
                head_ref,
                use_merge_base=use_merge_base,
                run_id=run_id,
            )
        container.catch_up()
        row = container.projections.get_run(run_id) or {}
        steps = container.projections.list_steps(run_id)
        with PrReviewArtifactStore(container.database_path) as artifacts:
            comparison = artifacts.load_behavior_comparison(run_id)
        store = container.verification_store()
        try:
            verification = build_verification_view(
                run_id=run_id,
                steps=steps,
                store=store,
                comparison=comparison,
                mode=container.verification_mode,
                sandbox_ready=container.verification_ready,
                sandbox_reason=container.verification_unavailability_reason,
                graphical_drakon_enabled=settings.graphical_drakon_enabled,
            )
        finally:
            store.close()
        return {
            "status": result.status,
            "run_id": run_id,
            "verification": {
                "state": verification["state"],
                "mode": verification["mode"],
                "gate_effect": verification["gateEffect"],
                "step_status": verification["stepStatus"],
                "check_status_counts": verification["stepOutput"]["check_status_counts"],
                "claim_assessments": verification["stepOutput"]["claim_assessments"],
                "selected_gate_decisions": verification["stepOutput"][
                    "selected_gate_decisions"
                ],
                "decision_digest": verification["decisionDigest"],
                "request_ids": [
                    request["requestId"] for request in verification["requests"]
                ],
                "authority": "evidence_only",
            },
            "verification_text": [
                projection["content"] for projection in verification["textProjections"]
            ],
            "base_sha": comparison.base_sha if comparison is not None else None,
            "head_sha": comparison.head_sha if comparison is not None else None,
            "comparison_status": comparison.status if comparison is not None else None,
            "comparison_content_sha": (
                compute_comparison_content_sha(comparison)
                if comparison is not None
                else None
            ),
            "behavior_count": len(comparison.behaviors) if comparison is not None else 0,
            "stage_count": len(steps),
            "failed_step": next(
                (
                    int(step["step"])
                    for step in steps
                    if step.get("status") == "failed"
                ),
                None,
            ),
            "stored_status": row.get("status"),
        }
    finally:
        container.close()


def main(
    argv: Sequence[str] | None = None,
    *,
    settings_factory: Callable[[], Settings] = Settings,
) -> int:
    """Run the local review CLI with fixed-schema sanitized failure output."""

    args = _parser().parse_args(argv)
    try:
        summary = run_local_review(
            settings_factory(),
            args.repository_path,
            args.base_ref,
            args.head_ref,
            use_merge_base=not args.no_merge_base,
        )
    except Exception:
        print(json.dumps({"status": "failed", "category": "local_review_failed"}))
        return 1
    texts = summary.pop("verification_text", [])
    print(json.dumps(summary, sort_keys=True))
    if args.verification_text:
        for text in texts:
            print(text, end="")
    return 0 if summary["status"] == "completed" else 1


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
