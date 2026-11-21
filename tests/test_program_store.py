"""Program store contract, tamper detection, deletion, and the project audit stream."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

import pytest

from speccircuit_adapters.program import PROGRAM_TABLES, SQLiteProgramStore
from speccircuit_api.deletion import RunDeletionService
from speccircuit_api.project_deletion import (
    ProjectDeletionService,
    ProjectNotFoundError,
)
from speccircuit_api.project_deletion import (
    main as delete_project_main,
)
from speccircuit_core.behavior import diff_behavior
from speccircuit_core.events import EventType, Recorder, SQLiteEventStore
from speccircuit_core.program import (
    AmbiguityResolution,
    EvidenceReference,
    PointerMove,
    ProjectBehaviorRef,
    PromotionRequest,
    ProviderObjectRef,
    PublicationRecord,
    PublicationTarget,
    RepositoryIdentity,
    SemanticComparison,
    compute_idempotency_key,
    compute_semantic_comparison_id,
    make_revision_record,
)
from speccircuit_program.ports import (
    InsertConflictError,
    IntegrityViolation,
    NotFoundError,
    PointerConflictError,
)
from speccircuit_program.promotion import PromotionService
from support.db import migrated_path, migrated_url
from support.program_fakes import StaticEvidence, StaticReviews
from support.program_fixtures import (
    ATTACHMENT_ID,
    BASE_SHA,
    BEHAVIOR_ID,
    HEAD_SHA,
    PROJECT_ID,
    actor,
    attachment,
    comparison_item,
    make_comparison,
    payment_behavior,
    project,
    retitled,
    reviewed,
    seed_behavior,
)
from support.program_stores import STORE_FACTORIES

CANARY = "CANARY_SECRET_d41d8cd98f00"


@pytest.fixture(params=sorted(STORE_FACTORIES))
def store(request, tmp_path):
    return STORE_FACTORIES[request.param](tmp_path)


def _sqlite(tmp_path: Path) -> tuple[SQLiteProgramStore, Path]:
    database = migrated_path(tmp_path / "program.sqlite")
    return SQLiteProgramStore(database), database


# Contract (both stores) ----------------------------------------------------------------
def test_insert_once_identities_reject_conflicting_bodies(store) -> None:
    base = seed_behavior(store)
    store.create_project(project())
    with pytest.raises(InsertConflictError):
        store.create_project(project(name="Renamed"))
    store.add_attachment(attachment(access_status="verified"))
    with pytest.raises(InsertConflictError):
        store.add_attachment(attachment(repository_key="acme/other"))
    same = make_revision_record(
        base, project_id=PROJECT_ID, origin="promotion", promotion_id="prm_seed", actor=actor()
    )
    assert store.insert_revision(same) is False
    annotated = base.model_copy(update={"description": base.description})
    other_body = make_revision_record(
        retitled(annotated, "step_validate", "Validate payment").model_copy(),
        project_id=PROJECT_ID,
        origin="promotion",
        promotion_id="prm_other",
        actor=actor(),
    )
    assert other_body.behavior_revision == base.revision
    from speccircuit_core.behavior import SourceRef

    moved_refs = base.model_copy(
        update={
            "body": (
                base.body[0].model_copy(
                    update={
                        "source_refs": (
                            SourceRef(
                                repo_relative_path="src/elsewhere.py",
                                revision=HEAD_SHA,
                                role="implementation",
                            ),
                        )
                    }
                ),
                *base.body[1:],
            )
        }
    )
    conflicting = make_revision_record(
        moved_refs, project_id=PROJECT_ID, origin="promotion", promotion_id="prm_x", actor=actor()
    )
    assert conflicting.behavior_revision == base.revision
    with pytest.raises(InsertConflictError):
        store.insert_revision(conflicting)


def test_pointer_compare_and_swap_and_history_is_append_only(store) -> None:
    base = seed_behavior(store)
    changed = retitled(base, "step_done", "Return signed receipt")
    store.insert_revision(
        make_revision_record(
            changed,
            project_id=PROJECT_ID,
            parent_revisions=(base.revision,),
            origin="correction",
            transaction_id="tx_1",
            actor=actor(),
        )
    )
    move = PointerMove(
        project_id=PROJECT_ID,
        project_behavior_id=BEHAVIOR_ID,
        kind="current",
        expected_revision=base.revision,
        expected_version=1,
        revision=changed.revision,
        reason="transaction",
        transaction_id="tx_1",
        actor=actor(),
    )
    history_before = store.pointer_history(PROJECT_ID, BEHAVIOR_ID)
    assert store.move_pointer(move).version == 2
    with pytest.raises(PointerConflictError):
        store.move_pointer(move)
    history = store.pointer_history(PROJECT_ID, BEHAVIOR_ID)
    assert history[: len(history_before)] == history_before
    assert len(history) == len(history_before) + 1


def test_transaction_scope_is_atomic(store) -> None:
    with pytest.raises(RuntimeError), store.transaction():
        store.create_project(project())
        store.append_event(PROJECT_ID, "project_created", {"projectId": PROJECT_ID})
        raise RuntimeError("boom")
    assert store.get_project(PROJECT_ID) is None
    assert store.list_events(PROJECT_ID) == ()


def test_resolutions_comparisons_and_publications_round_trip(store) -> None:
    base = seed_behavior(store)
    changed = retitled(base, "step_done", "Return signed receipt")
    comparison = SemanticComparison(
        comparison_id=compute_semantic_comparison_id(
            base.revision, changed.revision, "current_vs_desired"
        ),
        project_id=PROJECT_ID,
        project_behavior_id=BEHAVIOR_ID,
        kind="current_vs_desired",
        left_revision=base.revision,
        right_revision=changed.revision,
        diff=diff_behavior(base, changed),
    )
    store.put_comparison(comparison)
    store.put_comparison(comparison)
    assert store.get_comparison(PROJECT_ID, comparison.comparison_id) == comparison
    target = PublicationTarget(
        project_id=PROJECT_ID,
        attachment_id=ATTACHMENT_ID,
        repository=RepositoryIdentity(
            provider_kind="github", host="github.com", repository_key="acme/payments"
        ),
        pull_request=7,
        head_revision=HEAD_SHA,
    )
    key = compute_idempotency_key(
        target.target_id, comparison.comparison_id, changed.revision, "comparison_report"
    )
    pending = PublicationRecord(
        idempotency_key=key,
        project_id=PROJECT_ID,
        target_id=target.target_id,
        target=target,
        semantic_comparison_id=comparison.comparison_id,
        behavior_revision=changed.revision,
        artifact_kind="comparison_report",
        payload_digest="1" * 64,
        conclusion="neutral",
        state="pending",
    )
    store.save_publication(pending)
    published = pending.model_copy(
        update={
            "state": "published",
            "provider_object": ProviderObjectRef(kind="check_run", object_id="99"),
        }
    )
    store.save_publication(published)
    assert store.get_publication(key) == published
    assert store.list_publications(PROJECT_ID, target.target_id) == (published,)


# SQLite-only: tamper detection, concurrency ---------------------------------------------
def test_tampered_bodies_and_events_fail_on_load(tmp_path: Path) -> None:
    store, database = _sqlite(tmp_path)
    seed_behavior(store)
    store.append_event(PROJECT_ID, "project_created", {"projectId": PROJECT_ID})
    store.append_event(PROJECT_ID, "attachment_added", {"attachmentId": ATTACHMENT_ID})
    with closing(sqlite3.connect(database)) as connection:
        connection.execute(
            "UPDATE program_behavior_revisions SET body_json = replace(body_json,"
            " 'Validate payment', 'Skip validation')"
        )
        connection.commit()
    with pytest.raises(IntegrityViolation):
        store.list_revisions(PROJECT_ID, BEHAVIOR_ID)
    with closing(sqlite3.connect(database)) as connection:
        connection.execute(
            "UPDATE project_events SET payload_json = ? WHERE sequence = 1",
            (json.dumps({"projectId": "prj_other"}),),
        )
        connection.commit()
    with pytest.raises(IntegrityViolation):
        store.list_events(PROJECT_ID)
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("DELETE FROM project_events WHERE sequence = 1")
        connection.commit()
    with pytest.raises(IntegrityViolation):
        store.list_events(PROJECT_ID)
    store.close()


def test_concurrent_pointer_moves_from_two_connections_cannot_both_succeed(tmp_path: Path) -> None:
    first, database = _sqlite(tmp_path)
    base = seed_behavior(first)
    second = SQLiteProgramStore(database)
    revisions = []
    for index, store in enumerate((first, second)):
        changed = retitled(base, "step_done", f"Return receipt {index}")
        store.insert_revision(
            make_revision_record(
                changed,
                project_id=PROJECT_ID,
                parent_revisions=(base.revision,),
                origin="correction",
                transaction_id=f"tx_{index}",
                actor=actor(),
            )
        )
        revisions.append(changed.revision)
    barrier = threading.Barrier(2)
    outcomes: list[str] = []

    def move(store, index):
        barrier.wait()
        try:
            store.move_pointer(
                PointerMove(
                    project_id=PROJECT_ID,
                    project_behavior_id=BEHAVIOR_ID,
                    kind="current",
                    expected_revision=base.revision,
                    expected_version=1,
                    revision=revisions[index],
                    reason="transaction",
                    transaction_id=f"tx_{index}",
                    actor=actor(),
                )
            )
            outcomes.append("moved")
        except PointerConflictError:
            outcomes.append("conflict")

    threads = [threading.Thread(target=move, args=(s, i)) for i, s in enumerate((first, second))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(outcomes) == ["conflict", "moved"]
    assert first.get_pointer(PROJECT_ID, BEHAVIOR_ID, "current").version == 2
    assert len(first.pointer_history(PROJECT_ID, BEHAVIOR_ID)) == 2
    first.close()
    second.close()


# Run deletion and project deletion ------------------------------------------------------
EVIDENCE = (
    EvidenceReference(kind="gate_decision", record_id="gate_1", digest="e" * 64, status="blocked"),
    EvidenceReference(
        kind="claim_assessment", record_id="assess_1", digest="f" * 64, status="supported"
    ),
)


def _promoted_project(
    tmp_path: Path, *, project_id: str = PROJECT_ID, run_id: str = "run-promoted"
):
    database = migrated_path(tmp_path / "program.sqlite")
    store = SQLiteProgramStore(database)
    with store.transaction():
        if store.get_project(project_id) is None:
            store.create_project(project(project_id))
        store.add_attachment(
            attachment(
                attachment_id=f"att_{project_id}",
                project_id=project_id,
                access_status="verified",
            )
        )
    before = payment_behavior(revision=BASE_SHA)
    after = retitled(payment_behavior(revision=HEAD_SHA), "step_charge", "Charge card gateway")
    review = reviewed(
        run_id, make_comparison([comparison_item("impact_pay", before=before, after=after)])
    )
    reviews = StaticReviews()
    reviews.add(review)
    evidence = StaticEvidence()
    evidence.set(run_id, "impact_pay", EVIDENCE)
    record = PromotionService(store, reviews, evidence).promote(
        PromotionRequest(
            promotion_id=f"prm_{project_id}",
            project_id=project_id,
            attachment_id=f"att_{project_id}",
            run_id=run_id,
            comparison_content_sha=review.content_sha,
            comparison_item_id="impact_pay",
            actor=actor(),
        )
    )
    events = SQLiteEventStore(migrated_url(database))
    recorder = Recorder(events, run_id, "test")
    recorder.record(
        EventType.RUN_STARTED,
        {"flow_name": "pr-review-speccircuit-v2", "inputs": {}, "step_names": []},
    )
    events.close()
    return store, database, record


def test_run_deletion_keeps_promoted_revisions_and_withdraws_pinned_evidence(
    tmp_path: Path,
) -> None:
    store, database, record = _promoted_project(tmp_path)
    revision_before = store.get_revision(
        PROJECT_ID, record.project_behavior_id, record.behavior_revision
    )
    assert revision_before.evidence_refs == EVIDENCE

    result = RunDeletionService(database, tmp_path / "vault").delete_run("run-promoted")

    assert result.withdrawn_evidence_pins == 2
    revision = store.get_revision(PROJECT_ID, record.project_behavior_id, record.behavior_revision)
    assert revision.body == revision_before.body
    assert revision.body_digest == revision_before.body_digest
    assert [(r.record_id, r.digest, r.status, r.availability) for r in revision.evidence_refs] == [
        (r.record_id, r.digest, r.status, "withdrawn") for r in EVIDENCE
    ]
    promotion = store.get_promotion(PROJECT_ID, record.promotion_id)
    assert promotion.run_id is None and promotion.run_withdrawn
    assert promotion.behavior_revision == record.behavior_revision
    assert all(ref.availability == "withdrawn" for ref in promotion.evidence_refs)
    events = store.list_events(PROJECT_ID)
    assert events[-1].event_type == "evidence_withdrawn"
    assert "run-promoted" not in json.dumps([e.payload for e in events])
    store.close()


def _rows_for_project(database: Path, project_id: str) -> int:
    with closing(sqlite3.connect(database)) as connection:
        total = 0
        for table in PROGRAM_TABLES:
            columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            if "project_id" in columns:
                total += connection.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE project_id = ?", (project_id,)
                ).fetchone()[0]
        return total


def _snapshot_project(database: Path, project_id: str) -> dict[str, list]:
    with closing(sqlite3.connect(database)) as connection:
        result = {}
        for table in PROGRAM_TABLES:
            columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            if "project_id" in columns:
                result[table] = connection.execute(
                    f"SELECT * FROM {table} WHERE project_id = ? ORDER BY rowid", (project_id,)
                ).fetchall()
        return result


def test_project_deletion_leaves_no_residue_and_preserves_other_projects_and_runs(
    tmp_path: Path,
) -> None:
    store, database, _record = _promoted_project(tmp_path, project_id="prj_a", run_id="run-a")
    store.close()
    other, _, _ = _promoted_project(tmp_path, project_id="prj_b", run_id="run-b")
    target = PublicationTarget(
        project_id="prj_a",
        attachment_id="att_prj_a",
        repository=RepositoryIdentity(
            provider_kind="github", host="github.com", repository_key="acme/payments"
        ),
        pull_request=3,
        head_revision=HEAD_SHA,
    )
    key = compute_idempotency_key(target.target_id, "cmp_x", "a" * 64, "comparison_comment")
    store = SQLiteProgramStore(database)
    store.save_publication(
        PublicationRecord(
            idempotency_key=key,
            project_id="prj_a",
            target_id=target.target_id,
            target=target,
            semantic_comparison_id="cmp_x",
            behavior_revision="a" * 64,
            artifact_kind="comparison_comment",
            payload_digest="2" * 64,
            conclusion="neutral",
            state="published",
            provider_object=ProviderObjectRef(kind="comment", object_id="12345"),
        )
    )
    store.close()
    other_before = _snapshot_project(database, "prj_b")
    with closing(sqlite3.connect(database)) as connection:
        events_before = connection.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    result = ProjectDeletionService(database).delete_project("prj_a", operator_id="operator.alice")

    assert _rows_for_project(database, "prj_a") == 0
    assert _snapshot_project(database, "prj_b") == other_before
    assert [(o.kind, o.object_id, o.pull_request) for o in result.provider_objects] == [
        ("comment", "12345", 3)
    ]
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM events").fetchone()[0] == events_before
        audit = connection.execute(
            "SELECT project_id, operator_id, event_count, final_event_hash"
            " FROM program_deletion_audit"
        ).fetchall()
    assert audit[0][0] == "prj_a" and audit[0][1] == "operator.alice"
    assert audit[0][2] == result.event_count > 0
    with pytest.raises(ProjectNotFoundError):
        ProjectDeletionService(database).delete_project("prj_a", operator_id="operator.alice")
    other.close()


def test_project_deletion_failure_rolls_back_everything(tmp_path: Path) -> None:
    store, database, _ = _promoted_project(tmp_path)
    store.close()
    before = _snapshot_project(database, PROJECT_ID)

    def fail() -> None:
        raise RuntimeError("injected")

    with pytest.raises(RuntimeError):
        ProjectDeletionService(database, failure_injector=fail).delete_project(
            PROJECT_ID, operator_id="operator.alice"
        )
    assert _snapshot_project(database, PROJECT_ID) == before


def test_delete_project_cli_requires_an_operator_and_reports_cleanup(
    tmp_path: Path, capsys
) -> None:
    store, database, _ = _promoted_project(tmp_path)
    store.close()
    from speccircuit_api.config import Settings

    def settings(**updates):
        return lambda: Settings(database_url=f"sqlite:///{database}", **updates)

    assert delete_project_main([PROJECT_ID], settings_factory=settings()) == 2
    assert json.loads(capsys.readouterr().out)["category"] == "operator_required"
    code = delete_project_main(
        [PROJECT_ID], settings_factory=settings(operator_id="operator.alice")
    )
    assert code == 0
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "deleted" and output["provider_objects_for_manual_cleanup"] == []
    assert delete_project_main([PROJECT_ID], settings_factory=settings(operator_id="op")) == 3


def test_project_events_carry_no_behavior_text_source_or_canary(tmp_path: Path) -> None:
    store, database = _sqlite(tmp_path)
    body = payment_behavior(title=f"Process payment {CANARY}")
    seed_behavior(store, body)
    reviews = StaticReviews()
    after = retitled(
        payment_behavior(revision=HEAD_SHA, title=f"Process payment {CANARY}"), "step_done", CANARY
    )
    review = reviewed(
        "run-canary",
        make_comparison([comparison_item("impact_pay", before=body.model_copy(), after=after)]),
    )
    reviews.add(review)
    from speccircuit_program.reconciliation import ReconciliationService

    ReconciliationService(store).reconcile(
        PROJECT_ID,
        ATTACHMENT_ID,
        review.comparison,
        content_sha=review.content_sha,
        run_id="run-canary",
    )
    PromotionService(store, reviews, StaticEvidence()).promote(
        PromotionRequest(
            promotion_id="prm_canary",
            project_id=PROJECT_ID,
            attachment_id=ATTACHMENT_ID,
            run_id="run-canary",
            comparison_content_sha=review.content_sha,
            comparison_item_id="impact_pay",
            actor=actor(),
            rationale=f"Rationale with {CANARY}",
        )
    )
    with closing(sqlite3.connect(database)) as connection:
        payloads = [row[0] for row in connection.execute("SELECT payload_json FROM project_events")]
    assert payloads
    assert not any(CANARY in payload or "Process payment" in payload for payload in payloads)
    store.close()


def test_behavior_rows_require_their_attachment(store) -> None:
    store.create_project(project())
    with pytest.raises(NotFoundError):
        store.ensure_behavior(
            ProjectBehaviorRef(
                project_id=PROJECT_ID,
                project_behavior_id=BEHAVIOR_ID,
                attachment_id="att_missing",
                title="x",
            )
        )


def test_resolution_identity_is_insert_once(store) -> None:
    from speccircuit_core.program import ReconciliationRun, compute_candidate_set_digest

    seed_behavior(store)
    run = ReconciliationRun(
        reconciliation_id="rec_1",
        project_id=PROJECT_ID,
        attachment_id=ATTACHMENT_ID,
        comparison_content_sha="c" * 64,
        candidates=(),
        candidate_set_digest=compute_candidate_set_digest(()),
    )
    store.record_reconciliation(run)
    resolution = AmbiguityResolution(
        resolution_id="res_1",
        reconciliation_id="rec_1",
        candidate_id="cand_1",
        decision="dismiss",
        actor=actor(),
    )
    store.record_resolution(resolution)
    store.record_resolution(resolution)
    with pytest.raises(InsertConflictError):
        store.record_resolution(resolution.model_copy(update={"decision": "retire"}))
    with pytest.raises(InsertConflictError):
        store.record_resolution(resolution.model_copy(update={"resolution_id": "res_2"}))


def test_speccircuit_db_verify_checks_program_digests_and_detects_tampering(tmp_path: Path) -> None:
    from speccircuit_adapters.migrations import verify

    store, database, _ = _promoted_project(tmp_path)
    store.close()
    report = verify(database)
    assert report.ok
    checked = {check.table: check.rows_checked for check in report.digest_checks}
    assert checked["program_behavior_revisions"] == 1
    assert checked["program_promotions"] == 1
    assert checked["project_events"] >= 2
    with closing(sqlite3.connect(database)) as connection:
        connection.execute(
            "UPDATE program_promotions SET body_json = replace(body_json, 'after', 'before')"
        )
        connection.commit()
    tampered = verify(database)
    assert not tampered.ok
    failing = {check.table for check in tampered.digest_checks if not check.ok}
    assert failing == {"program_promotions"}
