"""Shared behavior and identity fixtures for persistent-program tests."""

from __future__ import annotations

from speccircuit_core.behavior import (
    ActionStep,
    BehaviorModel,
    CallStep,
    DecisionStep,
    LoopStep,
    OutcomeStep,
    SourceRef,
)
from speccircuit_core.program import (
    ActorRef,
    PointerMove,
    ProjectBehaviorRef,
    ProjectRef,
    RepositoryAttachment,
    RepositoryIdentity,
    make_revision_record,
)

BASE_SHA = "a" * 40
HEAD_SHA = "b" * 40
BEHAVIOR_ID = "behavior_payment"
PROJECT_ID = "prj_payments"
ATTACHMENT_ID = "att_payments"


def actor(surface: str = "api", operator: str = "operator.alice") -> ActorRef:
    return ActorRef(operator_id=operator, surface=surface)


def source(revision: str = BASE_SHA, path: str = "src/payment.py") -> SourceRef:
    return SourceRef(
        repo_relative_path=path,
        revision=revision,
        start_line=10,
        end_line=20,
        symbol="pay",
        role="implementation",
    )


def payment_behavior(
    *, behavior_id: str = BEHAVIOR_ID, revision: str = BASE_SHA, title: str = "Process payment"
) -> BehaviorModel:
    return BehaviorModel(
        id=behavior_id,
        title=title,
        description="Charge once and report the result",
        body=(
            ActionStep(
                id="step_validate",
                title="Validate payment",
                source_refs=(source(revision),),
                confidence="high",
            ),
            DecisionStep(
                id="decision_authorized",
                question="Payment authorized?",
                yes=(
                    LoopStep(
                        id="loop_retry",
                        title="Retry transient failures",
                        max_iterations=3,
                        body=(CallStep(id="step_charge", title="Charge gateway"),),
                    ),
                ),
                no=(
                    OutcomeStep(
                        id="step_denied",
                        title="Return authorization failure",
                        outcome_kind="failure",
                    ),
                ),
            ),
            OutcomeStep(id="step_done", title="Return receipt", outcome_kind="return"),
        ),
    )


def project(project_id: str = PROJECT_ID, name: str = "Payments") -> ProjectRef:
    return ProjectRef(project_id=project_id, name=name)


def attachment(
    *,
    attachment_id: str = ATTACHMENT_ID,
    project_id: str = PROJECT_ID,
    provider_kind: str = "github",
    host: str = "github.com",
    repository_key: str = "acme/payments",
    **fields,
) -> RepositoryAttachment:
    return RepositoryAttachment(
        attachment_id=attachment_id,
        project_id=project_id,
        repository=RepositoryIdentity(
            provider_kind=provider_kind, host=host, repository_key=repository_key
        ),
        **fields,
    )


def seed_behavior(
    store,
    body: BehaviorModel | None = None,
    *,
    project_id: str = PROJECT_ID,
    attachment_id: str = ATTACHMENT_ID,
    promotion_id: str = "prm_seed",
) -> BehaviorModel:
    """Put ``body`` at the ``current`` pointer as if it had been promoted."""

    body = body or payment_behavior()
    with store.transaction():
        if store.get_project(project_id) is None:
            store.create_project(project(project_id))
        if store.get_attachment(attachment_id) is None:
            store.add_attachment(
                attachment(
                    attachment_id=attachment_id,
                    project_id=project_id,
                    access_status="verified",
                )
            )
        store.ensure_behavior(
            ProjectBehaviorRef(
                project_id=project_id,
                project_behavior_id=body.id,
                attachment_id=attachment_id,
                title=body.title,
            )
        )
        store.insert_revision(
            make_revision_record(
                body,
                project_id=project_id,
                origin="promotion",
                promotion_id=promotion_id,
                actor=actor(),
            )
        )
        store.move_pointer(
            PointerMove(
                project_id=project_id,
                project_behavior_id=body.id,
                kind="current",
                expected_revision=None,
                expected_version=0,
                revision=body.revision,
                reason="promotion",
                promotion_id=promotion_id,
                actor=actor(),
            )
        )
    return body


def retitled(model: BehaviorModel, step_id: str, title: str) -> BehaviorModel:
    """``model`` with one titled step retitled (same IDs, new revision)."""

    from speccircuit_core.behavior import apply_behavior_commands

    step_type = next(step.type for step in _walk(model.body) if step.id == step_id)
    field = "question" if step_type == "decision" else "title"
    return apply_behavior_commands(
        model,
        [
            {
                "type": "update_step",
                "commandId": f"retitle-{step_id}",
                "stepId": step_id,
                "patch": {"stepType": step_type, field: title},
            }
        ],
    ).model


def _walk(steps):
    for step in steps:
        yield step
        for child in ("yes", "no", "body"):
            yield from _walk(getattr(step, child, ()))


def comparison_item(
    item_id: str,
    *,
    before: BehaviorModel | None,
    after: BehaviorModel | None,
    title: str = "Process payment",
):
    from speccircuit_core.behavior import create_behavior_comparison_item

    if before is None:
        classification = "behavior_added"
    elif after is None:
        classification = "behavior_removed"
    else:
        classification = "behavior_modified"
    return create_behavior_comparison_item(
        id=item_id,
        title=title,
        classification=classification,
        confidence="high",
        before=before,
        after=after,
        summary="Fixture item",
    )


def make_comparison(
    items,
    *,
    status: str = "complete",
    repository: str = "acme/payments",
    base_sha: str = BASE_SHA,
    head_sha: str = HEAD_SHA,
    comparison_id: str = "comparison_fixture",
):
    from speccircuit_core.behavior import BehaviorComparison, BehaviorComparisonSummary

    items = tuple(items)
    return BehaviorComparison(
        id=comparison_id,
        repository=repository,
        base_sha=base_sha,
        head_sha=head_sha,
        status=status,
        summary=BehaviorComparisonSummary(
            modified_behaviors=sum(i.classification == "behavior_modified" for i in items),
            added_behaviors=sum(i.classification == "behavior_added" for i in items),
            removed_behaviors=sum(i.classification == "behavior_removed" for i in items),
            uncertain_behaviors=sum(i.classification == "possibly_behavioral" for i in items),
        ),
        behaviors=items,
        coverage_notes=() if status != "failed" else ("analysis failed",),
    )


def reviewed(run_id: str, comparison, *, coverage=None, seeding=None, repository=None):
    from speccircuit_core.behavior import compute_comparison_content_sha
    from speccircuit_core.program import RepositoryIdentity
    from speccircuit_program.ports import ReviewedComparison

    return ReviewedComparison(
        run_id=run_id,
        comparison=comparison,
        content_sha=compute_comparison_content_sha(comparison),
        repository=repository
        or RepositoryIdentity(
            provider_kind="github", host="github.com", repository_key="acme/payments"
        ),
        coverage=coverage,
        seeding=seeding or {},
    )
