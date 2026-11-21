"""``speccircuit-program``: the headless CLI for the persistent semantic program.

Every operation of the DRAKON editor and the HTTP API is available here and calls the same
application services. Operations print their deterministic text projection by default
(``behavior_history_text_v1``, ``behavior_transaction_text_v1``, ``reconciliation_text_v1``,
``semantic_comparison_text_v1``, ``drakon_text_v1``) and JSON with ``--json``.
Transactions are read from canonical JSON files validated against the published schema
(``speccircuit-program tx schema``). Writes are attributed to ``SPECCIRCUIT_OPERATOR_ID`` with the
``cli`` surface. Exit codes: 0 success, 2 invalid request, 3 not found, 4 refused or
conflict, 5 database not at the migration head, 1 unexpected failure.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from speccircuit_adapters.migrations import MigrationError, require_head
from speccircuit_core.behavior import render_drakon
from speccircuit_core.events import SQLiteEventStore
from speccircuit_core.program import ActorRef, PromotionRequest, RepositoryIdentity
from speccircuit_core.sqlite import sqlite_path
from speccircuit_program.access import require_visible_behavior, visible_behaviors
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

from .about import add_version_argument
from .config import Settings
from .program_binding import ProgramBinding, ProgramServices
from .program_routes import TransactionSubmission, build_transaction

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


class _Exit(Exception):
    def __init__(self, code: int, payload: dict[str, Any]) -> None:
        super().__init__(payload.get("code", "error"))
        self.code = code
        self.payload = payload


def _dump(model: BaseModel) -> dict[str, Any]:
    return model.model_dump(mode="json", by_alias=True)


def _emit(value: Any, *, text: str | None, as_json: bool) -> None:
    if text is not None and not as_json:
        sys.stdout.write(text)
        return
    sys.stdout.write(json.dumps(value, sort_keys=True, ensure_ascii=False) + "\n")


def _actor(settings: Settings) -> ActorRef:
    if not settings.operator_id:
        raise _Exit(4, {"status": "refused", "code": "operator_required"})
    return ActorRef(operator_id=settings.operator_id, surface="cli")


def _history_text(services: ProgramServices, project_id: str, behavior_id: str) -> str:
    store = services.store
    behavior = require_visible_behavior(store, project_id, behavior_id)
    return render_history(
        behavior,
        [store.get_pointer(project_id, behavior_id, k) for k in ("current", "desired")],
        store.list_revisions(project_id, behavior_id),
        store.pointer_history(project_id, behavior_id),
        store.list_transactions(project_id, behavior_id),
    )


def _transaction_file(path: str) -> TransactionSubmission:
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError as error:
        raise _Exit(2, {"status": "failed", "code": "unreadable_transaction_file"}) from error
    try:
        return TransactionSubmission.model_validate_json(raw)
    except ValidationError as error:
        raise _Exit(2, {"status": "failed", "code": "invalid_transaction"}) from error


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="speccircuit-program", description=__doc__.split("\n")[0])
    add_version_argument(parser)
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    commands = parser.add_subparsers(dest="command", required=True)

    project = commands.add_parser("project").add_subparsers(dest="action", required=True)
    create = project.add_parser("create")
    create.add_argument("--name", required=True)
    create.add_argument("--id")
    project.add_parser("list")
    show = project.add_parser("show")
    show.add_argument("project")
    attach = project.add_parser("attach")
    attach.add_argument("project")
    attach.add_argument(
        "--provider-kind", required=True, choices=["github", "bitbucket_dc", "local_git"]
    )
    attach.add_argument("--host", required=True)
    attach.add_argument("--repository-key", required=True)
    attach.add_argument("--read-grant")
    attach.add_argument("--id")
    publication = project.add_parser("publication")
    publication.add_argument("project")
    publication.add_argument("attachment")
    toggle = publication.add_mutually_exclusive_group(required=True)
    toggle.add_argument("--enable", action="store_true")
    toggle.add_argument("--disable", action="store_true")
    publication.add_argument("--publish-grant")

    behaviors = commands.add_parser("behaviors")
    behaviors.add_argument("project")

    promote = commands.add_parser("promote")
    promote.add_argument("project")
    promote.add_argument("--attachment", required=True)
    promote.add_argument("--run", required=True)
    promote.add_argument("--content-sha", required=True)
    promote.add_argument("--item", required=True)
    promote.add_argument("--side", choices=["after", "before"], default="after")
    promote.add_argument("--pointer", choices=["current", "desired"], default="current")
    promote.add_argument("--behavior")
    promote.add_argument("--id")
    promote.add_argument("--rationale")

    history = commands.add_parser("history")
    history.add_argument("project")
    history.add_argument("behavior")

    show_revision = commands.add_parser("show")
    show_revision.add_argument("project")
    show_revision.add_argument("behavior")
    show_revision.add_argument("--revision", required=True)

    tx = commands.add_parser("tx").add_subparsers(dest="action", required=True)
    for name in ("validate", "apply"):
        sub = tx.add_parser(name)
        sub.add_argument("project")
        sub.add_argument("behavior")
        sub.add_argument("file")
    undo = tx.add_parser("undo")
    undo.add_argument("project")
    undo.add_argument("behavior")
    undo.add_argument("transaction")
    tx.add_parser("schema")

    pointer = commands.add_parser("pointer").add_subparsers(dest="action", required=True)
    pointer_set = pointer.add_parser("set")
    pointer_set.add_argument("project")
    pointer_set.add_argument("behavior")
    pointer_set.add_argument("kind", choices=["current", "desired"])
    pointer_set.add_argument("--revision", required=True)
    pointer_set.add_argument("--expected-revision")
    pointer_set.add_argument("--expected-version", type=int, required=True)

    reconcile = commands.add_parser("reconcile")
    reconcile.add_argument("project")
    reconcile.add_argument("--attachment", required=True)
    reconcile.add_argument("--run", required=True)
    reconcile.add_argument("--content-sha", required=True)

    reconciliation = commands.add_parser("reconciliation")
    reconciliation.add_argument("project")
    reconciliation.add_argument("reconciliation")

    resolve = commands.add_parser("resolve")
    resolve.add_argument("project")
    resolve.add_argument("reconciliation")
    resolve.add_argument("candidate")
    resolve.add_argument(
        "--decision",
        required=True,
        choices=["accept_candidate", "treat_as_new", "retire", "dismiss"],
    )
    resolve.add_argument("--item")
    resolve.add_argument("--behavior")
    resolve.add_argument("--pointer", choices=["current", "desired"], default="current")
    resolve.add_argument("--rationale")
    resolve.add_argument("--id")
    resolve.add_argument("--promotion-id")

    compare = commands.add_parser("compare")
    compare.add_argument("project")
    compare.add_argument("behavior")
    compare.add_argument(
        "--kind",
        choices=["source_vs_current", "current_vs_desired", "source_vs_desired"],
        default="current_vs_desired",
    )
    compare.add_argument("--left")
    compare.add_argument("--right")
    compare.add_argument("--run")
    compare.add_argument("--content-sha")
    compare.add_argument("--item")

    publish = commands.add_parser("publish")
    publish.add_argument("project")
    publish.add_argument("--attachment", required=True)
    publish.add_argument("--run", required=True)
    publish.add_argument("--content-sha", required=True)
    publish.add_argument("--dry-run", action="store_true")

    publications = commands.add_parser(
        "publications",
        help="List publication records; --unsettled shows only pending or failed writes.",
    )
    publications.add_argument("project")
    publications.add_argument("--unsettled", action="store_true")

    events = commands.add_parser("events")
    events.add_argument("project")
    return parser


def _run(args: argparse.Namespace, settings: Settings, services: ProgramServices) -> int:
    as_json = args.json
    store = services.store
    if args.command == "project":
        if args.action == "create":
            project = services.projects.create_project(
                args.name, _actor(settings), project_id=args.id
            )
            _emit(_dump(project), text=None, as_json=True)
        elif args.action == "list":
            _emit([_dump(p) for p in store.list_projects()], text=None, as_json=True)
        elif args.action == "show":
            project = store.get_project(args.project)
            if project is None:
                raise ProgramRefusal("unknown_project")
            _emit(
                {
                    "project": _dump(project),
                    "attachments": [
                        _dump(a) for a in store.list_attachments(args.project) if a.visible
                    ],
                },
                text=None,
                as_json=True,
            )
        elif args.action == "attach":
            attachment = services.projects.attach(
                args.project,
                RepositoryIdentity(
                    provider_kind=args.provider_kind,
                    host=args.host,
                    repository_key=args.repository_key,
                ),
                _actor(settings),
                read_grant_ref=args.read_grant,
                attachment_id=args.id,
            )
            _emit(_dump(attachment), text=None, as_json=True)
        elif args.action == "publication":
            attachment = services.projects.set_publication(
                args.project,
                args.attachment,
                _actor(settings),
                enabled=bool(args.enable),
                publish_grant_ref=args.publish_grant,
            )
            _emit(_dump(attachment), text=None, as_json=True)
        return 0
    if args.command == "behaviors":
        _emit([_dump(b) for b in visible_behaviors(store, args.project)], text=None, as_json=True)
        return 0
    if args.command == "promote":
        record = services.promotion.promote(
            PromotionRequest(
                promotion_id=args.id or services.ids.new("prm"),
                project_id=args.project,
                attachment_id=args.attachment,
                run_id=args.run,
                comparison_content_sha=args.content_sha,
                comparison_item_id=args.item,
                side=args.side,
                target_pointer=args.pointer,
                project_behavior_id=args.behavior,
                actor=_actor(settings),
                rationale=args.rationale,
            )
        )
        _emit(
            _dump(record),
            text=_history_text(services, args.project, record.project_behavior_id),
            as_json=as_json,
        )
        return 0
    if args.command == "history":
        text = _history_text(services, args.project, args.behavior)
        payload = {
            "revisions": [_dump(r) for r in store.list_revisions(args.project, args.behavior)],
            "pointerMoves": [_dump(m) for m in store.pointer_history(args.project, args.behavior)],
        }
        _emit(payload, text=text, as_json=as_json)
        return 0
    if args.command == "show":
        require_visible_behavior(store, args.project, args.behavior)
        record = store.get_revision(args.project, args.behavior, args.revision)
        if record is None:
            raise ProgramRefusal("unknown_revision")
        _emit(_dump(record), text=render_drakon(record.body), as_json=as_json)
        return 0
    if args.command == "tx":
        if args.action == "schema":
            _emit(TransactionSubmission.model_json_schema(by_alias=True), text=None, as_json=True)
            return 0
        if args.action == "undo":
            actor = _actor(settings)
            inverse, exact = services.transactions.build_undo(
                args.project,
                args.behavior,
                args.transaction,
                new_transaction_id=services.ids.new("tx"),
                actor=actor,
                origin="cli",
            )
            _emit(
                {
                    "transaction": {
                        "transactionId": inverse.transaction_id,
                        "baseRevision": inverse.base_revision,
                        "targetPointer": inverse.target_pointer,
                        "commands": [
                            c.model_dump(mode="json", by_alias=True) for c in inverse.commands
                        ],
                        "rationale": inverse.rationale,
                    },
                    "exact": exact,
                },
                text=None,
                as_json=True,
            )
            return 0
        submission = _transaction_file(args.file)
        actor = _actor(settings)
        transaction = build_transaction(args.project, args.behavior, submission, actor, "cli")
        outcome = (
            services.transactions.validate(transaction)
            if args.action == "validate"
            else services.transactions.apply(transaction)
        )
        _emit(
            {"outcome": _dump(outcome)},
            text=render_transaction(transaction, outcome),
            as_json=as_json,
        )
        return (
            0
            if outcome.status != "rejected"
            else (3 if outcome.rejection_code in {"access_lost", "unknown_behavior"} else 4)
        )
    if args.command == "pointer":
        pointer = services.pointers.move(
            args.project,
            args.behavior,
            args.kind,
            revision=args.revision,
            expected_revision=args.expected_revision,
            expected_version=args.expected_version,
            actor=_actor(settings),
        )
        _emit(
            _dump(pointer),
            text=_history_text(services, args.project, args.behavior),
            as_json=as_json,
        )
        return 0
    if args.command == "reconcile":
        reviewed = services.reviews.load(args.run, args.content_sha)
        if reviewed is None:
            raise ProgramRefusal("unknown_review")
        run = services.reconciliation.reconcile(
            args.project,
            args.attachment,
            reviewed.comparison,
            content_sha=args.content_sha,
            run_id=args.run,
            coverage=reviewed.coverage,
        )
        _emit(_dump(run), text=render_reconciliation(run), as_json=as_json)
        return 0
    if args.command == "reconciliation":
        run = store.get_reconciliation(args.project, args.reconciliation)
        if run is None:
            raise ProgramRefusal("unknown_reconciliation")
        resolutions = store.list_resolutions(args.project, args.reconciliation)
        _emit(_dump(run), text=render_reconciliation(run, resolutions), as_json=as_json)
        return 0
    if args.command == "resolve":
        outcome = services.resolution.resolve(
            args.project,
            args.reconciliation,
            args.candidate,
            args.decision,
            _actor(settings),
            rationale=args.rationale,
            comparison_item_id=args.item,
            project_behavior_id=args.behavior,
            target_pointer=args.pointer,
            resolution_id=args.id,
            promotion_id=args.promotion_id,
        )
        run = store.get_reconciliation(args.project, args.reconciliation)
        assert run is not None
        _emit(
            {
                "resolution": _dump(outcome.resolution),
                "promotion": None if outcome.promotion is None else _dump(outcome.promotion),
            },
            text=render_reconciliation(
                run, store.list_resolutions(args.project, run.reconciliation_id)
            ),
            as_json=as_json,
        )
        return 0
    if args.command == "compare":
        source = None
        if args.run and args.content_sha and args.item:
            source = SourceSelection(args.run, args.content_sha, args.item)
        comparison = services.comparison.compare(
            args.project,
            args.behavior,
            args.kind,
            source=source,
            left_revision=args.left if args.kind == "current_vs_desired" else None,
            right_revision=args.right,
        )

        def model(revision: str | None):
            if revision is None:
                return None
            record = store.get_revision(args.project, args.behavior, revision)
            if record is not None:
                return record.body
            return None

        _emit(
            _dump(comparison),
            text=render_comparison(
                comparison, model(comparison.left_revision), model(comparison.right_revision)
            ),
            as_json=as_json,
        )
        return 0
    if args.command == "publish":
        request = PublicationRequest(
            project_id=args.project,
            attachment_id=args.attachment,
            run_id=args.run,
            content_sha=args.content_sha,
        )
        if args.dry_run:
            plan = services.publication.preview(request)
            _emit(
                {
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
                },
                text="".join(
                    f"--- {a.artifact_kind} {a.payload_digest}\n{a.payload.title}\n\n"
                    f"{a.payload.body}\n"
                    for a in plan.artifacts
                )
                or f"publication refused: {plan.refusal}\n",
                as_json=as_json,
            )
            return 0
        _actor(settings)
        records = services.publication.publish(request)
        _emit({"records": [_dump(r) for r in records]}, text=None, as_json=True)
        return 0
    if args.command == "publications":
        records = (
            services.publication.unsettled(args.project)
            if args.unsettled
            else store.list_publications(args.project)
        )
        _emit(
            {"records": [_dump(record) for record in records]},
            text="".join(
                f"{record.state:<10} {record.artifact_kind:<22} {record.idempotency_key} "
                f"{record.target.target_id}\n"
                for record in records
            )
            or "no publication records\n",
            as_json=as_json,
        )
        return 0
    if args.command == "events":
        _emit([_dump(e) for e in store.list_events(args.project)], text=None, as_json=True)
        return 0
    raise _Exit(2, {"status": "failed", "code": "unknown_command"})


def main(
    argv: Sequence[str] | None = None,
    *,
    settings_factory: Callable[[], Settings] = Settings,
    binding_factory: Callable[[Settings, str, SQLiteEventStore], ProgramBinding] | None = None,
) -> int:
    args = _parser().parse_args(argv)
    try:
        settings = settings_factory()
        database = sqlite_path(settings.database_url)
        require_head(database)
    except MigrationError as error:
        print(json.dumps({"status": "failed", "code": error.code}, sort_keys=True))
        return 5
    except (ValidationError, ValueError):
        print(json.dumps({"status": "failed", "code": "invalid_configuration"}, sort_keys=True))
        return 2
    events = SQLiteEventStore(settings.database_url)
    try:
        binding = (binding_factory or ProgramBinding)(settings, database, events)
        with binding.services() as services:
            return _run(args, settings, services)
    except _Exit as exit_:
        print(json.dumps(exit_.payload, sort_keys=True))
        return exit_.code
    except ProgramRefusal as refusal:
        code = 3 if refusal.code in _NOT_FOUND else 4
        print(json.dumps({"status": "refused", "code": refusal.code}, sort_keys=True))
        return code
    except InsertConflictError:
        print(json.dumps({"status": "refused", "code": "conflict"}, sort_keys=True))
        return 4
    except IntegrityViolation:
        print(json.dumps({"status": "failed", "code": "integrity_violation"}, sort_keys=True))
        return 1
    except ValidationError:
        print(json.dumps({"status": "failed", "code": "invalid_request"}, sort_keys=True))
        return 2
    finally:
        events.close()


if __name__ == "__main__":
    raise SystemExit(main())
