"""Persistent semantic program value types are strict, immutable, bounded contracts."""

from __future__ import annotations

import ast
import inspect
import typing
from pathlib import Path

import pytest
from annotated_types import MaxLen
from pydantic import BaseModel, ValidationError

import speccircuit_core.program as program
from speccircuit_core.behavior import (
    BehaviorDraft,
    CommandTransaction,
    InsertStepCommand,
    OutcomeDraftStep,
    ReplaceBehaviorCommand,
    apply_behavior_commands,
    diff_behavior,
)
from speccircuit_core.program import (
    PROTECTED_SCOPE_STATEMENT,
    BehaviorCommandTransaction,
    BehaviorRevisionRecord,
    ChangedFile,
    ChangedScope,
    EvidenceReference,
    OmittedPath,
    PointerMove,
    ProjectEvent,
    PublicationPayload,
    ReconciliationCandidate,
    ReconciliationRun,
    SemanticComparison,
    SnapshotCoverage,
    compute_candidate_set_digest,
    compute_semantic_comparison_id,
    make_revision_record,
    next_project_event,
    replacement_policy_violation,
    verify_event_chain,
)
from support.program_fixtures import (
    BEHAVIOR_ID,
    PROJECT_ID,
    actor,
    attachment,
    payment_behavior,
)

_ROOT = Path(__file__).parents[1]
_CORE_PROGRAM = _ROOT / "packages" / "core" / "src" / "speccircuit_core" / "program"
_PROGRAM_PACKAGE = _ROOT / "packages" / "program" / "src" / "speccircuit_program"
_LAYOUT_WORDS = ("layout", "viewport", "coordinate", "anchor", "renderer", "selection", "zoom")
_PR_WORDS = ("pull_request", "pullrequest", "pr_review", "github", "bitbucket", "run_executor")


def _program_models() -> list[type[BaseModel]]:
    return [
        value
        for value in vars(program).values()
        if inspect.isclass(value) and issubclass(value, BaseModel)
    ]


def _all_field_names(model: type[BaseModel]) -> set[str]:
    names = set(model.model_fields)
    names.update(field.alias for field in model.model_fields.values() if field.alias)
    return names


def test_every_program_type_is_frozen_strict_and_rejects_unknown_fields() -> None:
    models = _program_models()
    assert len(models) >= 25
    for model in models:
        config = model.model_config
        assert config.get("frozen") is True, model.__name__
        assert config.get("extra") == "forbid", model.__name__


def test_persisted_program_records_are_versioned() -> None:
    for model in (
        program.ProjectRef,
        program.RepositoryAttachment,
        BehaviorRevisionRecord,
        BehaviorCommandTransaction,
        program.TransactionOutcome,
        program.PromotionRequest,
        program.PromotionRecord,
        ReconciliationRun,
        program.AmbiguityResolution,
        SemanticComparison,
        SnapshotCoverage,
        program.PublicationTarget,
        PublicationPayload,
        program.PublicationRecord,
    ):
        assert "schema_version" in model.model_fields, model.__name__


def _is_unbounded_tuple(annotation: object, metadata: list[object]) -> bool:
    origin = typing.get_origin(annotation)
    if origin is typing.Union or str(origin) == "<class 'types.UnionType'>":
        return any(_is_unbounded_tuple(arg, metadata) for arg in typing.get_args(annotation))
    if origin is not tuple:
        return False
    args = typing.get_args(annotation)
    variadic = len(args) == 2 and args[1] is Ellipsis
    return variadic and not any(isinstance(item, MaxLen) for item in metadata)


def test_every_program_collection_is_bounded() -> None:
    allowed_unbounded = {
        # Inherited from the as-built CommandTransaction; the validator bounds it.
        ("BehaviorCommandTransaction", "commands"),
    }
    for model in _program_models():
        for name, field in model.model_fields.items():
            if (model.__name__, name) in allowed_unbounded:
                continue
            assert not _is_unbounded_tuple(field.annotation, list(field.metadata)), (
                f"{model.__name__}.{name} is an unbounded collection"
            )


def test_no_program_type_carries_layout_or_renderer_fields() -> None:
    for model in _program_models():
        for name in _all_field_names(model):
            lowered = name.lower()
            assert not any(word in lowered for word in _LAYOUT_WORDS), (model.__name__, name)


def _imports(root: Path) -> set[str]:
    found: set[str] = set()
    for path in root.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                found.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                found.add(node.module)
    return found


def test_program_contracts_reference_no_pr_provider_run_or_renderer_modules() -> None:
    for root in (_CORE_PROGRAM, _PROGRAM_PACKAGE):
        for module in _imports(root):
            lowered = module.lower()
            assert not any(word in lowered for word in _PR_WORDS), module
            assert not any(word in lowered for word in _LAYOUT_WORDS), module
            assert not lowered.startswith(
                ("speccircuit_adapters", "speccircuit_pr_review", "speccircuit_api")
            ), module
            assert not lowered.startswith(("tests", "httpx", "sqlite3", "sqlalchemy")), module


def test_behavior_command_transaction_is_a_strict_superset_of_command_transaction() -> None:
    assert issubclass(BehaviorCommandTransaction, CommandTransaction)
    assert set(CommandTransaction.model_fields) <= set(BehaviorCommandTransaction.model_fields)
    model = payment_behavior()
    command = InsertStepCommand(
        command_id="cmd-1",
        sequence={"kind": "behavior_body"},
        index=0,
        step=OutcomeDraftStep(title="Log attempt", outcome_kind="other"),
    )
    transaction = BehaviorCommandTransaction(
        transaction_id="tx_1",
        project_id=PROJECT_ID,
        project_behavior_id=BEHAVIOR_ID,
        base_revision=model.revision,
        target_pointer="desired",
        origin="cli",
        actor=actor("cli"),
        commands=(command,),
    )
    plain = transaction.as_command_transaction()
    assert plain == CommandTransaction(base_revision=model.revision, commands=(command,))
    analyzer = apply_behavior_commands(model, plain.commands, expected_revision=model.revision)
    reviewer = apply_behavior_commands(
        model, transaction.commands, expected_revision=transaction.base_revision
    )
    assert analyzer.target_revision == reviewer.target_revision


def test_reviewer_transactions_require_actor_and_bounded_commands() -> None:
    model = payment_behavior()
    base = {
        "transaction_id": "tx_1",
        "project_id": PROJECT_ID,
        "project_behavior_id": BEHAVIOR_ID,
        "base_revision": model.revision,
        "target_pointer": "desired",
        "origin": "drakon",
    }
    command = {
        "type": "remove_step",
        "command_id": "cmd-1",
        "step_id": "step_done",
    }
    with pytest.raises(ValidationError, match="actor"):
        BehaviorCommandTransaction.model_validate({**base, "commands": [command]})
    with pytest.raises(ValidationError, match="at least one command"):
        BehaviorCommandTransaction.model_validate(
            {**base, "actor": actor("drakon"), "commands": []}
        )
    too_many = [{**command, "command_id": f"cmd-{i}"} for i in range(201)]
    with pytest.raises(ValidationError, match="at most"):
        BehaviorCommandTransaction.model_validate(
            {**base, "actor": actor("drakon"), "commands": too_many}
        )
    with pytest.raises(ValidationError, match="extra"):
        BehaviorCommandTransaction.model_validate(
            {**base, "actor": actor("drakon"), "commands": [command], "layout": {"x": 1}}
        )


def _replacement_transaction(
    origin: str, *, exceptional: bool = False
) -> BehaviorCommandTransaction:
    model = payment_behavior()
    return BehaviorCommandTransaction(
        transaction_id="tx_replace",
        project_id=PROJECT_ID,
        project_behavior_id=BEHAVIOR_ID,
        base_revision=model.revision,
        target_pointer="current",
        origin=origin,
        actor=actor("api"),
        exceptional=exceptional,
        rationale="Rewrite after a large refactor" if exceptional else None,
        commands=(
            ReplaceBehaviorCommand(
                command_id="cmd-r",
                replacement=BehaviorDraft(
                    title="Process payment",
                    body=(OutcomeDraftStep(title="Done", outcome_kind="success"),),
                ),
            ),
        ),
    )


def test_replacement_is_forbidden_for_reviewers_unless_explicitly_exceptional() -> None:
    assert replacement_policy_violation(_replacement_transaction("api"))
    assert replacement_policy_violation(_replacement_transaction("drakon"))
    assert not replacement_policy_violation(_replacement_transaction("api", exceptional=True))
    assert not replacement_policy_violation(_replacement_transaction("analyzer"))
    with pytest.raises(ValidationError, match="rationale"):
        BehaviorCommandTransaction.model_validate(
            {
                **_replacement_transaction("api").model_dump(by_alias=True),
                "exceptional": True,
                "rationale": None,
            }
        )


def test_revision_records_verify_identity_and_body_digest() -> None:
    body = payment_behavior()
    record = make_revision_record(
        body,
        project_id=PROJECT_ID,
        origin="promotion",
        promotion_id="prm_1",
        actor=actor(),
    )
    assert record.project_behavior_id == body.id
    data = record.model_dump(by_alias=True)
    with pytest.raises(ValidationError, match="body digest"):
        BehaviorRevisionRecord.model_validate({**data, "bodyDigest": "0" * 64})
    with pytest.raises(ValidationError, match="project behavior ID"):
        BehaviorRevisionRecord.model_validate({**data, "projectBehaviorId": "behavior_other"})
    with pytest.raises(ValidationError, match="own parent"):
        BehaviorRevisionRecord.model_validate({**data, "parentRevisions": [body.revision]})
    with pytest.raises(ValidationError):
        BehaviorRevisionRecord.model_validate(
            {**data, "parentRevisions": ["1" * 64, "2" * 64, "3" * 64]}
        )
    with pytest.raises(ValidationError, match="transaction"):
        make_revision_record(body, project_id=PROJECT_ID, origin="correction", actor=actor())


def test_pointer_moves_are_typed_compare_and_swap_requests_by_a_human() -> None:
    revision = payment_behavior().revision
    move = PointerMove(
        project_id=PROJECT_ID,
        project_behavior_id=BEHAVIOR_ID,
        kind="current",
        expected_revision=None,
        expected_version=0,
        revision=revision,
        reason="promotion",
        promotion_id="prm_1",
        actor=actor(),
    )
    assert move.new_version == 1
    with pytest.raises(ValidationError, match="expected revision"):
        PointerMove.model_validate({**move.model_dump(by_alias=True), "expectedVersion": 2})
    with pytest.raises(ValidationError, match="actor"):
        PointerMove.model_validate({**move.model_dump(by_alias=True), "actor": None})
    with pytest.raises(ValidationError, match="cause"):
        PointerMove.model_validate({**move.model_dump(by_alias=True), "promotionId": None})


def test_project_event_payloads_cannot_carry_free_text_and_chain_is_verified() -> None:
    first = next_project_event(PROJECT_ID, None, "project_created", {"projectId": PROJECT_ID})
    second = next_project_event(
        PROJECT_ID, first, "pointer_moved", {"revision": "a" * 64, "version": 2}
    )
    verify_event_chain([first, second])
    with pytest.raises(ValidationError, match="identifiers"):
        next_project_event(PROJECT_ID, second, "promotion_recorded", {"note": "def secret(): ..."})
    with pytest.raises(ValidationError, match="camelCase"):
        next_project_event(PROJECT_ID, second, "promotion_recorded", {"Bad Key": "x"})
    tampered = second.model_dump(by_alias=True)
    tampered["payload"]["version"] = 3
    with pytest.raises(ValidationError, match="hash"):
        ProjectEvent.model_validate(tampered)
    with pytest.raises(ValueError, match="sequence"):
        verify_event_chain([second])


def test_reconciliation_candidates_never_auto_reconcile_heuristics() -> None:
    revision = payment_behavior().revision
    rename = {
        "candidate_id": "cand_1",
        "kind": "rename",
        "status": "ambiguous",
        "persistent": [{"project_behavior_id": BEHAVIOR_ID, "revision": revision}],
        "analyzed": [
            {"comparison_item_id": "item_1", "behavior_id": "behavior_x", "revision": revision}
        ],
        "rationale_codes": ["title_similar"],
        "confidence": 60,
    }
    ReconciliationCandidate.model_validate(rename)
    with pytest.raises(ValidationError, match="never reconciled automatically"):
        ReconciliationCandidate.model_validate({**rename, "status": "reconciled"})
    with pytest.raises(ValidationError, match="reconciled automatically"):
        ReconciliationCandidate.model_validate({**rename, "kind": "exact"})
    with pytest.raises(ValidationError, match="advisory"):
        ReconciliationCandidate.model_validate(
            {
                **rename,
                "kind": "exact",
                "status": "reconciled",
                "advisory": True,
                "rationale_codes": ["model_proposed"],
            }
        )
    with pytest.raises(ValidationError, match="model_proposed"):
        ReconciliationCandidate.model_validate({**rename, "advisory": True})
    with pytest.raises(ValidationError):
        ReconciliationCandidate.model_validate({**rename, "confidence": 101})
    candidate = ReconciliationCandidate.model_validate(rename)
    run = ReconciliationRun(
        reconciliation_id="rec_1",
        project_id=PROJECT_ID,
        attachment_id="att_1",
        comparison_content_sha="c" * 64,
        candidates=(candidate,),
        candidate_set_digest=compute_candidate_set_digest((candidate,)),
    )
    assert run.open_ambiguity == (candidate,)
    with pytest.raises(ValidationError, match="digest"):
        ReconciliationRun.model_validate(
            {**run.model_dump(by_alias=True), "candidateSetDigest": "0" * 64}
        )


def test_semantic_comparison_identity_depends_only_on_revisions_kind_and_algorithm() -> None:
    before = payment_behavior()
    after = payment_behavior(title="Process card payment")
    diff = diff_behavior(before, after)
    identity = compute_semantic_comparison_id(before.revision, after.revision, "current_vs_desired")
    comparison = SemanticComparison(
        comparison_id=identity,
        project_id=PROJECT_ID,
        project_behavior_id=BEHAVIOR_ID,
        kind="current_vs_desired",
        left_revision=before.revision,
        right_revision=after.revision,
        diff=diff,
        coverage_digest="d" * 64,
        ambiguity_candidate_ids=("cand_1",),
        evidence_refs=(
            EvidenceReference(
                kind="gate_decision", record_id="gate_1", digest="e" * 64, status="blocked"
            ),
        ),
    )
    assert comparison.has_ambiguity
    assert identity == compute_semantic_comparison_id(
        before.revision, after.revision, "current_vs_desired"
    )
    assert identity != compute_semantic_comparison_id(
        before.revision, after.revision, "source_vs_desired"
    )
    with pytest.raises(ValidationError, match="comparison ID"):
        SemanticComparison.model_validate(
            {**comparison.model_dump(by_alias=True), "kind": "source_vs_current"}
        )


def test_snapshot_coverage_accounts_for_every_requested_path() -> None:
    coverage = SnapshotCoverage(
        requested_paths=3,
        collected_paths=("src/a.py", "src/b.py"),
        omitted_paths=(OmittedPath(path="assets/logo.png", reason="binary"),),
        changed_scope=ChangedScope(
            files=(ChangedFile(path="src/a.py", change="modified", additions=3, deletions=1),),
            total_additions=3,
            total_deletions=1,
        ),
    )
    assert coverage.partial
    assert coverage.digest == SnapshotCoverage.model_validate(coverage.model_dump()).digest
    with pytest.raises(ValidationError, match="every requested path"):
        SnapshotCoverage(requested_paths=4, collected_paths=("src/a.py",))
    with pytest.raises(ValidationError, match="both collected and omitted"):
        SnapshotCoverage(
            requested_paths=2,
            collected_paths=("src/a.py",),
            omitted_paths=(OmittedPath(path="src/a.py", reason="limit"),),
        )
    with pytest.raises(ValidationError):
        OmittedPath(path="../etc/passwd", reason="read_error")
    with pytest.raises(ValidationError):
        OmittedPath(path="src/a.py", reason="ignored")
    complete = SnapshotCoverage(requested_paths=1, collected_paths=("src/a.py",))
    assert not complete.partial


def test_publication_payloads_keep_comparisons_informational_and_scope_protected_titles() -> None:
    PublicationPayload(
        artifact_kind="comparison_report",
        title="Behavior comparison",
        summary="1 behavior changed",
        body="body",
        conclusion="neutral",
    )
    with pytest.raises(ValidationError, match="informational"):
        PublicationPayload(
            artifact_kind="comparison_report",
            title="Behavior comparison",
            summary="s",
            body="b",
            conclusion="success",
        )
    with pytest.raises(ValidationError, match="scope"):
        PublicationPayload(
            artifact_kind="protected_requirements",
            title="Requirements",
            summary="s",
            body="b",
            conclusion="success",
        )
    PublicationPayload(
        artifact_kind="protected_requirements",
        title=f"Requirements satisfied ({PROTECTED_SCOPE_STATEMENT})",
        summary="s",
        body="b",
        conclusion="success",
    )


def test_attachments_validate_identity_and_default_to_publication_disabled() -> None:
    item = attachment()
    assert item.publication_enabled is False
    assert item.visible
    assert not attachment(access_status="access_lost").visible
    with pytest.raises(ValidationError):
        attachment(host="https://github.com")
    with pytest.raises(ValidationError):
        attachment(repository_key="acme/../secrets")
    with pytest.raises(ValidationError):
        attachment(read_grant_ref="ghp_SecretTokenValue")
