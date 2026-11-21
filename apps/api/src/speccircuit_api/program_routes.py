"""Headless HTTP surface of the persistent semantic program.

Every operation the DRAKON editor performs is available here and through the
``speccircuit-program`` CLI, both calling the same application services. Request bodies are
strict (unknown fields, including any layout or viewport state, are rejected). Service
refusals and rejected transactions become synchronous 4xx responses with typed codes.
Every human write is attributed to ``SPECCIRCUIT_OPERATOR_ID`` and the calling surface
(``X-SpecCircuit-Surface: drakon`` from the editor, ``api`` otherwise); that is attribution on
a single-operator install, not authentication. Repositories whose access was lost are
hidden: their projects' history is not served.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any, Literal

from fastapi import FastAPI, Header, HTTPException, Query, status
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic.alias_generators import to_camel

from speccircuit_core.behavior import DecisionStep, LoopStep, render_drakon
from speccircuit_core.behavior.canonical import rebuild_behavior
from speccircuit_core.program import (
    ActorRef,
    BehaviorCommandTransaction,
    PromotionRequest,
    RepositoryIdentity,
    SemanticComparison,
    TransactionOutcome,
)
from speccircuit_pr_review import PrReviewArtifactStore
from speccircuit_program.access import (
    require_project,
    require_visible_attachment,
    require_visible_behavior,
    visible_behaviors,
)
from speccircuit_program.comparison import SourceSelection
from speccircuit_program.errors import ProgramRefusal
from speccircuit_program.ports import InsertConflictError, IntegrityViolation
from speccircuit_program.publication import PublicationRequest, plan_digest
from speccircuit_program.text import (
    render_comparison,
    render_history,
    render_reconciliation,
    render_transaction,
)

from .bootstrap import AppContainer
from .excerpts import excerpt

Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")]
Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]

_NOT_FOUND = {
    "unknown_project",
    "unknown_behavior",
    "unknown_attachment",
    "access_lost",
    "unknown_revision",
    "unknown_reconciliation",
    "unknown_candidate",
    "unknown_review",
    "unknown_item",
    "unknown_transaction",
    "comparison_mismatch",
}
_FORBIDDEN = {"writes_disabled", "operator_required"}
_UNPROCESSABLE = {
    "invalid_command",
    "unknown_target",
    "depth_limit",
    "step_limit",
    "replacement_forbidden",
    "side_absent",
    "decision_not_allowed",
    "item_required",
    "behavior_required",
    "source_required",
    "publish_grant_required",
    "publish_grant_is_read_grant",
    "nothing_to_compare",
}


def _status_for(code: str) -> int:
    if code in _NOT_FOUND:
        return status.HTTP_404_NOT_FOUND
    if code in _FORBIDDEN:
        return status.HTTP_403_FORBIDDEN
    if code in _UNPROCESSABLE:
        return status.HTTP_422_UNPROCESSABLE_CONTENT
    return status.HTTP_409_CONFLICT


class _Body(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid", frozen=True
    )


class ProjectCreate(_Body):
    project_id: Identifier | None = None
    name: Annotated[str, Field(min_length=1, max_length=200)]


class AttachmentCreate(_Body):
    attachment_id: Identifier | None = None
    provider_kind: Literal["github", "bitbucket_dc", "local_git"]
    host: Annotated[str, Field(min_length=1, max_length=260)]
    repository_key: Annotated[str, Field(min_length=3, max_length=260)]
    read_grant_ref: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")] | None = None


class AttachmentPublication(_Body):
    enabled: bool
    publish_grant_ref: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")] | None = None


class AttachmentAccessCheck(_Body):
    pr_url: Annotated[str, Field(min_length=1, max_length=2_000)]


class PromotionCreate(_Body):
    promotion_id: Identifier | None = None
    attachment_id: Identifier
    run_id: Annotated[str, Field(min_length=1, max_length=256)]
    comparison_content_sha: Sha256
    comparison_item_id: Identifier
    side: Literal["after", "before"] = "after"
    target_pointer: Literal["current", "desired"] = "current"
    project_behavior_id: Identifier | None = None
    rationale: Annotated[str, Field(min_length=1, max_length=2_000)] | None = None


class TransactionSubmission(_Body):
    """The surface-independent part of a transaction; origin and actor are server-set."""

    transaction_id: Identifier
    base_revision: Sha256
    target_pointer: Literal["current", "desired"]
    commands: list[dict[str, Any]] = Field(min_length=1, max_length=200)
    rationale: Annotated[str, Field(min_length=1, max_length=2_000)] | None = None
    exceptional: bool = False


class UndoRequest(_Body):
    transaction_id: Identifier


class PointerMoveRequest(_Body):
    revision: Sha256
    expected_revision: Sha256 | None = None
    expected_version: int = Field(ge=0)


class ReconciliationCreate(_Body):
    attachment_id: Identifier
    run_id: Annotated[str, Field(min_length=1, max_length=256)]
    content_sha: Sha256


class ResolutionRequest(_Body):
    resolution_id: Identifier | None = None
    promotion_id: Identifier | None = None
    decision: Literal["accept_candidate", "treat_as_new", "retire", "dismiss"]
    rationale: Annotated[str, Field(min_length=1, max_length=2_000)] | None = None
    comparison_item_id: Identifier | None = None
    project_behavior_id: Identifier | None = None
    target_pointer: Literal["current", "desired"] = "current"


class PublicationBody(_Body):
    attachment_id: Identifier
    run_id: Annotated[str, Field(min_length=1, max_length=256)]
    content_sha: Sha256


def _steps(steps):
    for step in steps:
        yield step
        if isinstance(step, DecisionStep):
            yield from _steps(step.yes)
            yield from _steps(step.no)
        elif isinstance(step, LoopStep):
            yield from _steps(step.body)


def _coverage_summary(coverage) -> dict[str, Any] | None:
    """Path-free coverage summary so every surface can show partial coverage as partial."""

    if coverage is None:
        return None
    omitted: dict[str, int] = {}
    for item in coverage.omitted_paths:
        omitted[item.reason] = omitted.get(item.reason, 0) + 1
    return {
        "partial": coverage.partial,
        "requestedPaths": coverage.requested_paths,
        "collectedPaths": len(coverage.collected_paths),
        "omittedByReason": dict(sorted(omitted.items())),
        "fileLimitReached": coverage.file_limit_reached,
        "providerTreeTruncated": coverage.provider_tree_truncated,
        "providerCompareTruncated": coverage.provider_compare_truncated,
        "unresolvedImports": coverage.unresolved_imports,
    }


def _dump(model: BaseModel) -> dict[str, Any]:
    return model.model_dump(mode="json", by_alias=True)


def build_transaction(
    project_id: str,
    behavior_id: str,
    body: TransactionSubmission | dict[str, Any],
    actor: ActorRef,
    origin: str,
) -> BehaviorCommandTransaction:
    """One construction path for API, editor, and CLI submissions."""

    if isinstance(body, dict):
        body = TransactionSubmission.model_validate(body)
    return BehaviorCommandTransaction.model_validate(
        {
            "transactionId": body.transaction_id,
            "projectId": project_id,
            "projectBehaviorId": behavior_id,
            "baseRevision": body.base_revision,
            "targetPointer": body.target_pointer,
            "origin": origin,
            "actor": actor.model_dump(by_alias=True),
            "commands": body.commands,
            "rationale": body.rationale,
            "exceptional": body.exceptional,
        }
    )


def install_program_routes(application: FastAPI, selected: AppContainer) -> None:
    program = selected.program

    def actor_for(surface: str | None) -> ActorRef:
        operator = selected.settings.operator_id
        if not operator:
            raise ProgramRefusal("operator_required", "SPECCIRCUIT_OPERATOR_ID is not configured")
        chosen = surface if surface in {"api", "drakon"} else "api"
        return ActorRef(operator_id=operator, surface=chosen)

    def call(fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except ProgramRefusal as refusal:
            raise HTTPException(
                status_code=_status_for(refusal.code), detail={"code": refusal.code}
            ) from None
        except InsertConflictError:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail={"code": "conflict"}
            ) from None
        except IntegrityViolation:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={"code": "integrity_violation"},
            ) from None
        except ValidationError:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={"code": "invalid_request"},
            ) from None

    def outcome_response(outcome: TransactionOutcome, fmt: str | None, tx) -> Any:
        if fmt == "text":
            body = render_transaction(tx, outcome)
            code = 200 if outcome.status != "rejected" else _status_for(outcome.rejection_code)
            return PlainTextResponse(body, status_code=code)
        if outcome.status == "rejected":
            return JSONResponse(
                status_code=_status_for(outcome.rejection_code or "invalid_command"),
                content={"outcome": _dump(outcome)},
            )
        return {"outcome": _dump(outcome)}

    # Capabilities -------------------------------------------------------------------
    @application.get("/api/program")
    def program_capabilities() -> dict[str, object]:
        settings = selected.settings
        return {
            "graphicalEditorEnabled": settings.graphical_drakon_enabled,
            "writesEnabled": settings.program_writes_enabled,
            "operatorConfigured": bool(settings.operator_id),
            "publicationEnabled": settings.publication_enabled,
            "publishGrants": list(settings.publish_grants),
            "textFormats": [
                "behavior_history_text_v1",
                "reconciliation_text_v1",
                "semantic_comparison_text_v1",
                "behavior_transaction_text_v1",
                "drakon_text_v1",
            ],
        }

    # Projects and attachments -------------------------------------------------------
    @application.get("/api/projects")
    def list_projects() -> list[dict[str, object]]:
        with program.services() as services:
            return [_dump(project) for project in services.store.list_projects()]

    @application.post("/api/projects", status_code=status.HTTP_201_CREATED)
    def create_project(
        body: ProjectCreate, x_speccircuit_surface: Annotated[str | None, Header()] = None
    ) -> dict[str, object]:
        with program.services() as services:
            project = call(
                lambda: services.projects.create_project(
                    body.name, actor_for(x_speccircuit_surface), project_id=body.project_id
                )
            )
            return _dump(project)

    @application.get("/api/projects/{project_id}")
    def get_project(project_id: str) -> dict[str, object]:
        with program.services() as services:
            project = call(lambda: require_project(services.store, project_id))
            attachments = [
                _dump(a) for a in services.store.list_attachments(project_id) if a.visible
            ]
            hidden = sum(not a.visible for a in services.store.list_attachments(project_id))
            return {
                "project": _dump(project),
                "attachments": attachments,
                "hiddenAttachments": hidden,
            }

    @application.post("/api/projects/{project_id}/attachments", status_code=status.HTTP_201_CREATED)
    def attach_repository(
        project_id: str,
        body: AttachmentCreate,
        x_speccircuit_surface: Annotated[str | None, Header()] = None,
    ) -> dict[str, object]:
        with program.services() as services:

            def run() -> Any:
                identity = RepositoryIdentity(
                    provider_kind=body.provider_kind,
                    host=body.host,
                    repository_key=body.repository_key,
                )
                return services.projects.attach(
                    project_id,
                    identity,
                    actor_for(x_speccircuit_surface),
                    read_grant_ref=body.read_grant_ref,
                    attachment_id=body.attachment_id,
                )

            return _dump(call(run))

    @application.post("/api/projects/{project_id}/attachments/{attachment_id}/publication")
    def set_attachment_publication(
        project_id: str,
        attachment_id: str,
        body: AttachmentPublication,
        x_speccircuit_surface: Annotated[str | None, Header()] = None,
    ) -> dict[str, object]:
        with program.services() as services:
            return _dump(
                call(
                    lambda: services.projects.set_publication(
                        project_id,
                        attachment_id,
                        actor_for(x_speccircuit_surface),
                        enabled=body.enabled,
                        publish_grant_ref=body.publish_grant_ref,
                    )
                )
            )

    @application.post("/api/projects/{project_id}/attachments/{attachment_id}/access")
    def verify_attachment_access(
        project_id: str,
        attachment_id: str,
        body: AttachmentAccessCheck,
        x_speccircuit_surface: Annotated[str | None, Header()] = None,
    ) -> dict[str, object]:
        """Re-verify read access through a PR of that repository."""

        with program.services() as services:
            attachment = services.store.get_attachment(attachment_id)
            if attachment is None or attachment.project_id != project_id:
                raise HTTPException(status_code=404, detail={"code": "unknown_attachment"})
            actor = call(lambda: actor_for(x_speccircuit_surface))
            identity, access = selected.check_repository_access(body.pr_url)
            if access == "verified" and identity != attachment.repository:
                raise HTTPException(status_code=409, detail={"code": "repository_mismatch"})
            updated = call(
                lambda: services.projects.set_access(project_id, attachment_id, access, actor)
            )
            return _dump(updated)

    # Behaviors, history, revisions --------------------------------------------------
    @application.get("/api/projects/{project_id}/behaviors")
    def list_behaviors(project_id: str) -> list[dict[str, object]]:
        with program.services() as services:
            behaviors = call(lambda: visible_behaviors(services.store, project_id))
            result = []
            for behavior in behaviors:
                pointers = {
                    kind: services.store.get_pointer(project_id, behavior.project_behavior_id, kind)
                    for kind in ("current", "desired")
                }
                result.append(
                    {
                        **_dump(behavior),
                        "pointers": {
                            kind: None if p is None else _dump(p) for kind, p in pointers.items()
                        },
                    }
                )
            return result

    @application.get("/api/projects/{project_id}/behaviors/{behavior_id}/history")
    def behavior_history(project_id: str, behavior_id: str, format: str | None = None) -> Any:
        with program.services() as services:
            behavior = call(
                lambda: require_visible_behavior(services.store, project_id, behavior_id)
            )
            store = services.store
            pointers = [
                store.get_pointer(project_id, behavior_id, k) for k in ("current", "desired")
            ]
            revisions = store.list_revisions(project_id, behavior_id)
            moves = store.pointer_history(project_id, behavior_id)
            transactions = store.list_transactions(project_id, behavior_id)
            if format == "text":
                return PlainTextResponse(
                    render_history(behavior, pointers, revisions, moves, transactions)
                )
            return {
                "behavior": _dump(behavior),
                "pointers": [None if p is None else _dump(p) for p in pointers],
                "revisions": [_dump(r.model_copy(update={"body": r.body})) for r in revisions],
                "pointerMoves": [_dump(m) for m in moves],
                "transactions": [
                    {"transaction": _dump(t.transaction), "outcome": _dump(t.outcome)}
                    for t in transactions
                ],
                "promotions": [_dump(p) for p in store.list_promotions(project_id, behavior_id)],
            }

    @application.get("/api/projects/{project_id}/behaviors/{behavior_id}/revisions/{revision}")
    def behavior_revision(
        project_id: str, behavior_id: str, revision: str, format: str | None = None
    ) -> Any:
        with program.services() as services:
            call(lambda: require_visible_behavior(services.store, project_id, behavior_id))
            record = services.store.get_revision(project_id, behavior_id, revision)
            if record is None:
                raise HTTPException(status_code=404, detail={"code": "unknown_revision"})
            if format == "text":
                return PlainTextResponse(render_drakon(record.body))
            return _dump(record)

    @application.get(
        "/api/projects/{project_id}/behaviors/{behavior_id}/revisions/{revision}"
        "/steps/{step_id}/excerpt"
    )
    def step_excerpt(
        project_id: str, behavior_id: str, revision: str, step_id: str, ref: int = 0
    ) -> dict[str, object]:
        with program.services() as services:
            call(lambda: require_visible_behavior(services.store, project_id, behavior_id))
            record = services.store.get_revision(project_id, behavior_id, revision)
            if record is None:
                raise HTTPException(status_code=404, detail={"code": "unknown_revision"})
            step = next((s for s in _steps(record.body.body) if s.id == step_id), None)
            if step is None or not 0 <= ref < len(step.source_refs):
                raise HTTPException(status_code=404, detail={"code": "unknown_source_ref"})
            source_ref = step.source_refs[ref]
            promotions = [
                p
                for p in services.store.list_promotions(project_id, behavior_id)
                if p.run_id is not None
            ]
            with PrReviewArtifactStore(selected.database_path) as artifacts:
                for promotion in promotions:
                    for side in ("head", "base"):
                        snapshot = artifacts.load_revision_sources(promotion.run_id, side)
                        if snapshot is None or snapshot.revision != source_ref.revision:
                            continue
                        text = snapshot.sources.get(source_ref.repo_relative_path)
                        if text is None:
                            continue
                        return excerpt(
                            text,
                            path=source_ref.repo_relative_path,
                            revision=source_ref.revision,
                            start_line=source_ref.start_line,
                            end_line=source_ref.end_line,
                        ).as_dict()
            raise HTTPException(status_code=410, detail={"code": "source_unavailable"})

    # Transactions and pointers ------------------------------------------------------
    @application.post("/api/projects/{project_id}/behaviors/{behavior_id}/transactions:validate")
    def validate_transaction(
        project_id: str,
        behavior_id: str,
        body: TransactionSubmission,
        format: str | None = None,
        x_speccircuit_surface: Annotated[str | None, Header()] = None,
    ) -> Any:
        with program.services() as services:
            actor = call(lambda: actor_for(x_speccircuit_surface))
            tx = call(
                lambda: build_transaction(project_id, behavior_id, body, actor, actor.surface)
            )
            outcome = services.transactions.validate(tx)
            return outcome_response(outcome, format, tx)

    @application.post("/api/projects/{project_id}/behaviors/{behavior_id}/transactions")
    def apply_transaction(
        project_id: str,
        behavior_id: str,
        body: TransactionSubmission,
        format: str | None = None,
        x_speccircuit_surface: Annotated[str | None, Header()] = None,
    ) -> Any:
        with program.services() as services:
            actor = call(lambda: actor_for(x_speccircuit_surface))
            tx = call(
                lambda: build_transaction(project_id, behavior_id, body, actor, actor.surface)
            )
            outcome = services.transactions.apply(tx)
            return outcome_response(outcome, format, tx)

    @application.post("/api/projects/{project_id}/behaviors/{behavior_id}/transactions:undo")
    def build_undo(
        project_id: str,
        behavior_id: str,
        body: UndoRequest,
        x_speccircuit_surface: Annotated[str | None, Header()] = None,
    ) -> dict[str, object]:
        """The inverse transaction, for the client to validate and apply like any other."""

        with program.services() as services:
            actor = call(lambda: actor_for(x_speccircuit_surface))
            inverse, exact = call(
                lambda: services.transactions.build_undo(
                    project_id,
                    behavior_id,
                    body.transaction_id,
                    new_transaction_id=services.ids.new("tx"),
                    actor=actor,
                    origin=actor.surface,
                )
            )
            return {
                "transaction": {
                    "transactionId": inverse.transaction_id,
                    "baseRevision": inverse.base_revision,
                    "targetPointer": inverse.target_pointer,
                    "commands": [
                        command.model_dump(mode="json", by_alias=True)
                        for command in inverse.commands
                    ],
                    "rationale": inverse.rationale,
                },
                "exact": exact,
            }

    @application.post("/api/projects/{project_id}/behaviors/{behavior_id}/pointers/{kind}")
    def move_pointer(
        project_id: str,
        behavior_id: str,
        kind: Literal["current", "desired"],
        body: PointerMoveRequest,
        x_speccircuit_surface: Annotated[str | None, Header()] = None,
    ) -> dict[str, object]:
        with program.services() as services:
            actor = call(lambda: actor_for(x_speccircuit_surface))
            pointer = call(
                lambda: services.pointers.move(
                    project_id,
                    behavior_id,
                    kind,
                    revision=body.revision,
                    expected_revision=body.expected_revision,
                    expected_version=body.expected_version,
                    actor=actor,
                )
            )
            return _dump(pointer)

    # Promotion ----------------------------------------------------------------------
    @application.post("/api/projects/{project_id}/promotions", status_code=status.HTTP_201_CREATED)
    def promote(
        project_id: str,
        body: PromotionCreate,
        format: str | None = None,
        x_speccircuit_surface: Annotated[str | None, Header()] = None,
    ) -> Any:
        with program.services() as services:
            actor = call(lambda: actor_for(x_speccircuit_surface))
            request = call(
                lambda: PromotionRequest(
                    promotion_id=body.promotion_id or services.ids.new("prm"),
                    project_id=project_id,
                    attachment_id=body.attachment_id,
                    run_id=body.run_id,
                    comparison_content_sha=body.comparison_content_sha,
                    comparison_item_id=body.comparison_item_id,
                    side=body.side,
                    target_pointer=body.target_pointer,
                    project_behavior_id=body.project_behavior_id,
                    actor=actor,
                    rationale=body.rationale,
                )
            )
            record = call(lambda: services.promotion.promote(request))
            if format == "text":
                store = services.store
                behavior = store.get_behavior(project_id, record.project_behavior_id)
                bid = record.project_behavior_id
                return PlainTextResponse(
                    render_history(
                        behavior,
                        [store.get_pointer(project_id, bid, k) for k in ("current", "desired")],
                        store.list_revisions(project_id, bid),
                        store.pointer_history(project_id, bid),
                        store.list_transactions(project_id, bid),
                    ),
                    status_code=201,
                )
            return _dump(record)

    # Reconciliation -----------------------------------------------------------------
    def _reconciliation_view(services, run) -> dict[str, object]:
        resolutions = services.store.list_resolutions(run.project_id, run.reconciliation_id)
        return {
            "reconciliation": _dump(run),
            "candidates": [_dump(c) for c in services.reconciliation.effective_candidates(run)],
            "resolutions": [_dump(r) for r in resolutions],
        }

    @application.post(
        "/api/projects/{project_id}/reconciliations", status_code=status.HTTP_201_CREATED
    )
    def reconcile(project_id: str, body: ReconciliationCreate, format: str | None = None) -> Any:
        with program.services() as services:
            reviewed = program.reviews.load(body.run_id, body.content_sha)
            if reviewed is None:
                raise HTTPException(status_code=404, detail={"code": "unknown_review"})
            attachment = call(
                lambda: require_visible_attachment(services.store, project_id, body.attachment_id)
            )
            if reviewed.repository != attachment.repository:
                raise HTTPException(status_code=409, detail={"code": "repository_mismatch"})
            run = call(
                lambda: services.reconciliation.reconcile(
                    project_id,
                    body.attachment_id,
                    reviewed.comparison,
                    content_sha=body.content_sha,
                    run_id=body.run_id,
                    coverage=reviewed.coverage,
                )
            )
            if format == "text":
                return PlainTextResponse(render_reconciliation(run), status_code=201)
            return _reconciliation_view(services, run)

    @application.get("/api/projects/{project_id}/reconciliations")
    def list_reconciliations(project_id: str) -> list[dict[str, object]]:
        with program.services() as services:
            call(lambda: require_project(services.store, project_id))
            visible = {
                a.attachment_id for a in services.store.list_attachments(project_id) if a.visible
            }
            return [
                _reconciliation_view(services, run)
                for run in services.store.list_reconciliations(project_id)
                if run.attachment_id in visible
            ]

    @application.get("/api/projects/{project_id}/reconciliations/{reconciliation_id}")
    def get_reconciliation(
        project_id: str, reconciliation_id: str, format: str | None = None
    ) -> Any:
        with program.services() as services:
            run = services.store.get_reconciliation(project_id, reconciliation_id)
            if run is None:
                raise HTTPException(status_code=404, detail={"code": "unknown_reconciliation"})
            call(lambda: require_visible_attachment(services.store, project_id, run.attachment_id))
            if format == "text":
                resolutions = services.store.list_resolutions(project_id, reconciliation_id)
                return PlainTextResponse(render_reconciliation(run, resolutions))
            return _reconciliation_view(services, run)

    @application.post(
        "/api/projects/{project_id}/reconciliations/{reconciliation_id}"
        "/candidates/{candidate_id}/resolution",
        status_code=status.HTTP_201_CREATED,
    )
    def resolve_candidate(
        project_id: str,
        reconciliation_id: str,
        candidate_id: str,
        body: ResolutionRequest,
        x_speccircuit_surface: Annotated[str | None, Header()] = None,
    ) -> dict[str, object]:
        with program.services() as services:
            actor = call(lambda: actor_for(x_speccircuit_surface))
            outcome = call(
                lambda: services.resolution.resolve(
                    project_id,
                    reconciliation_id,
                    candidate_id,
                    body.decision,
                    actor,
                    rationale=body.rationale,
                    comparison_item_id=body.comparison_item_id,
                    project_behavior_id=body.project_behavior_id,
                    target_pointer=body.target_pointer,
                    resolution_id=body.resolution_id,
                    promotion_id=body.promotion_id,
                )
            )
            return {
                "resolution": _dump(outcome.resolution),
                "promotion": None if outcome.promotion is None else _dump(outcome.promotion),
            }

    # Comparisons --------------------------------------------------------------------
    @application.get("/api/projects/{project_id}/behaviors/{behavior_id}/comparisons")
    def compare(
        project_id: str,
        behavior_id: str,
        kind: Literal["source_vs_current", "current_vs_desired", "source_vs_desired"] = (
            "current_vs_desired"
        ),
        left: Annotated[str | None, Query(pattern=r"^[0-9a-f]{64}$")] = None,
        right: Annotated[str | None, Query(pattern=r"^[0-9a-f]{64}$")] = None,
        run_id: Annotated[str | None, Query(alias="runId")] = None,
        content_sha: Annotated[str | None, Query(alias="contentSha")] = None,
        item_id: Annotated[str | None, Query(alias="itemId")] = None,
        format: str | None = None,
    ) -> Any:
        source = None
        if run_id is not None and content_sha is not None and item_id is not None:
            source = SourceSelection(run_id, content_sha, item_id)
        with program.services() as services:
            comparison: SemanticComparison = call(
                lambda: services.comparison.compare(
                    project_id,
                    behavior_id,
                    kind,
                    source=source,
                    left_revision=left if kind == "current_vs_desired" else None,
                    right_revision=right,
                )
            )
            if format == "text":
                left_model = _model_for(services, comparison, comparison.left_revision, source)
                right_model = _model_for(services, comparison, comparison.right_revision, None)
                return PlainTextResponse(render_comparison(comparison, left_model, right_model))
            coverage = (
                None
                if comparison.coverage_digest is None
                else services.store.get_coverage(comparison.coverage_digest)
            )
            return {**_dump(comparison), "coverage": _coverage_summary(coverage)}

    def _model_for(services, comparison, revision, source):
        if revision is None:
            return None
        record = services.store.get_revision(
            comparison.project_id, comparison.project_behavior_id, revision
        )
        if record is not None:
            return record.body
        if source is not None:
            reviewed = program.reviews.load(source.run_id, source.content_sha)
            if reviewed is not None:
                for item in reviewed.comparison.behaviors:
                    if item.id == source.comparison_item_id and item.after is not None:
                        model = item.after
                        if model.id != comparison.project_behavior_id:
                            model = rebuild_behavior(model, id=comparison.project_behavior_id)
                        if model.revision == revision:
                            return model
        return None

    # Publication --------------------------------------------------------------------
    def _plan_view(plan) -> dict[str, object]:
        return {
            "target": None if plan.target is None else _dump(plan.target),
            "comparisonSetId": plan.comparison_set_id,
            "refusal": plan.refusal,
            "planDigest": plan_digest(plan),
            "artifacts": [
                {
                    "artifactKind": a.artifact_kind,
                    "idempotencyKey": a.idempotency_key,
                    "payloadDigest": a.payload_digest,
                    "payload": _dump(a.payload),
                }
                for a in plan.artifacts
            ],
        }

    @application.post("/api/projects/{project_id}/publications:preview")
    def preview_publication(project_id: str, body: PublicationBody) -> dict[str, object]:
        with program.services() as services:
            plan = call(
                lambda: services.publication.preview(
                    PublicationRequest(
                        project_id=project_id,
                        attachment_id=body.attachment_id,
                        run_id=body.run_id,
                        content_sha=body.content_sha,
                    )
                )
            )
            return _plan_view(plan)

    @application.post("/api/projects/{project_id}/publications")
    def publish(
        project_id: str,
        body: PublicationBody,
        x_speccircuit_surface: Annotated[str | None, Header()] = None,
    ) -> dict[str, object]:
        with program.services() as services:
            call(lambda: actor_for(x_speccircuit_surface))
            records = call(
                lambda: services.publication.publish(
                    PublicationRequest(
                        project_id=project_id,
                        attachment_id=body.attachment_id,
                        run_id=body.run_id,
                        content_sha=body.content_sha,
                    )
                )
            )
            return {"records": [_dump(r) for r in records]}

    @application.get("/api/projects/{project_id}/publications")
    def list_publications(project_id: str) -> list[dict[str, object]]:
        with program.services() as services:
            call(lambda: require_project(services.store, project_id))
            visible = {
                a.attachment_id for a in services.store.list_attachments(project_id) if a.visible
            }
            return [
                _dump(r)
                for r in services.store.list_publications(project_id)
                if r.target.attachment_id in visible
            ]

    # Audit --------------------------------------------------------------------------
    @application.get("/api/projects/{project_id}/events")
    def project_events(project_id: str) -> list[dict[str, object]]:
        with program.services() as services:
            call(lambda: require_project(services.store, project_id))
            return [_dump(e) for e in call(lambda: services.store.list_events(project_id))]


__all__ = ["build_transaction", "install_program_routes"]
