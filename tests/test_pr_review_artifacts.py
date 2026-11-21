"""Focused tests for immutable PR-review artifact persistence."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from speccircuit_core.behavior import (
    BehaviorComparison,
    BehaviorComparisonSummary,
    canonical_comparison_json,
    compute_comparison_content_sha,
)
from speccircuit_core.sqlite import SchemaNotInitializedError
from speccircuit_pr_review import (
    PrReviewArtifactStore,
    ReviewFeedback,
    RevisionSourceSnapshot,
    create_review_feedback,
)
from support.db import migrated_connection, migrated_path, scratch_database

BASE_SHA = "a" * 40
HEAD_SHA = "b" * 64


def _comparison(*, status: str = "complete") -> BehaviorComparison:
    return BehaviorComparison(
        id="comparison_checkout",
        repository="shop-service",
        base_sha=BASE_SHA,
        head_sha=HEAD_SHA,
        status=status,
        summary=BehaviorComparisonSummary(
            modified_behaviors=0,
            added_behaviors=0,
            removed_behaviors=0,
            uncertain_behaviors=0,
        ),
        behaviors=(),
        non_behavioral_summary=("Formatting changes were ignored.",),
        coverage_notes=("Generated sources were unavailable.",),
    )


def test_store_refuses_a_database_that_migrations_did_not_create(tmp_path) -> None:
    """Stores never create tables; an unmigrated or partial database fails closed."""

    database = tmp_path / "artifacts.sqlite"
    connection = sqlite3.connect(database)
    connection.execute(
        "CREATE TABLE pr_review_sources (run_id TEXT PRIMARY KEY, value_json TEXT NOT NULL)"
    )
    connection.commit()
    connection.close()

    with pytest.raises(SchemaNotInitializedError, match="speccircuit-db upgrade"):
        PrReviewArtifactStore(database)

    connection = sqlite3.connect(database)
    tables = {
        row[0]
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    connection.close()
    assert tables == {"pr_review_sources"}

    migrated = migrated_path(tmp_path / "migrated.sqlite")
    with PrReviewArtifactStore(migrated):
        pass
    connection = sqlite3.connect(migrated)
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            """
            INSERT INTO pr_review_revision_sources(run_id, side, revision, value_json)
            VALUES ('run', 'merge', ?, '{}')
            """,
            (BASE_SHA,),
        )
    connection.close()


def test_revision_sources_keep_base_and_head_distinct_sorted_and_immutable() -> None:
    with PrReviewArtifactStore(scratch_database()) as store:
        store.save_revision_sources(
            "run",
            "base",
            BASE_SHA,
            {"z.py": "old z\n", "./src//a.py": "old a\n"},
        )
        store.save_revision_sources(
            "run",
            "head",
            HEAD_SHA,
            {"src/a.py": "new a\n", "z.py": "new z\n"},
        )

        base = store.load_revision_sources("run", "base")
        head = store.load_revision_sources("run", "head")

        assert base == RevisionSourceSnapshot(
            side="base",
            revision=BASE_SHA,
            sources={"src/a.py": "old a\n", "z.py": "old z\n"},
        )
        assert head is not None
        assert head.side == "head"
        assert head.revision == HEAD_SHA
        assert list(base.sources) == ["src/a.py", "z.py"]
        assert base.sources != head.sources
        with pytest.raises(TypeError):
            base.sources["new.py"] = "mutation"


@pytest.mark.parametrize("side", ["", "merge", "BASE"])
def test_revision_sources_reject_invalid_side(side: str) -> None:
    with (
        PrReviewArtifactStore(scratch_database()) as store,
        pytest.raises(ValueError, match="side"),
    ):
        store.save_revision_sources("run", side, BASE_SHA, {})


@pytest.mark.parametrize("revision", ["A" * 40, "a" * 39, "b" * 63, "main"])
def test_revision_sources_reject_invalid_sha(revision: str) -> None:
    with (
        PrReviewArtifactStore(scratch_database()) as store,
        pytest.raises(ValueError, match="revision"),
    ):
        store.save_revision_sources("run", "base", revision, {})


@pytest.mark.parametrize(
    "sources",
    [
        {"../secret.py": "secret"},
        {"/absolute.py": "source"},
        {"src/a.py": "one", "./src//a.py": "two"},
    ],
)
def test_revision_sources_reject_unsafe_or_duplicate_paths(
    sources: dict[str, str],
) -> None:
    with PrReviewArtifactStore(scratch_database()) as store, pytest.raises(ValueError):
        store.save_revision_sources("run", "base", BASE_SHA, sources)


def test_revision_sources_reject_non_text_content() -> None:
    with PrReviewArtifactStore(scratch_database()) as store, pytest.raises(TypeError, match="text"):
        store.save_revision_sources("run", "base", BASE_SHA, {"src/a.py": b"bytes"})


def test_revision_sources_are_idempotent_but_never_replaced() -> None:
    with PrReviewArtifactStore(scratch_database()) as store:
        store.save_revision_sources(
            "run", "base", BASE_SHA, {"z.py": "z", "./src//a.py": "a"}
        )
        store.save_revision_sources(
            "run", "base", BASE_SHA, {"src/a.py": "a", "z.py": "z"}
        )

        with pytest.raises(ValueError, match="different content"):
            store.save_revision_sources(
                "run", "base", BASE_SHA, {"src/a.py": "changed", "z.py": "z"}
            )
        with pytest.raises(ValueError, match="different content"):
            store.save_revision_sources(
                "run", "base", "c" * 40, {"src/a.py": "a", "z.py": "z"}
            )

        snapshot = store.load_revision_sources("run", "base")
        assert snapshot is not None
        assert snapshot.revision == BASE_SHA
        assert dict(snapshot.sources) == {"src/a.py": "a", "z.py": "z"}


@pytest.mark.parametrize(
    ("revision", "value_json"),
    [
        ("invalid", '{"src/a.py":"source"}'),
        (BASE_SHA, '{"../secret.py":"source"}'),
        (BASE_SHA, '{"src/a.py":1}'),
    ],
)
def test_revision_source_load_revalidates_persisted_data(
    revision: str, value_json: str
) -> None:
    connection = migrated_connection()
    with PrReviewArtifactStore(connection) as store:
        connection.execute(
            """
            INSERT INTO pr_review_revision_sources(run_id, side, revision, value_json)
            VALUES ('run', 'base', ?, ?)
            """,
            (revision, value_json),
        )
        connection.commit()

        with pytest.raises(ValueError):
            store.load_revision_sources("run", "base")
    connection.close()


def test_behavior_comparison_roundtrip_is_canonical_hashed_and_insert_once() -> None:
    comparison = _comparison()
    connection = migrated_connection()
    with PrReviewArtifactStore(connection) as store:
        store.save_behavior_comparison("run", comparison)
        store.save_behavior_comparison("run", comparison)

        content_sha, value_json = connection.execute(
            """
            SELECT content_sha, value_json
            FROM pr_review_behavior_comparisons
            WHERE run_id = 'run'
            """
        ).fetchone()
        assert value_json == canonical_comparison_json(comparison)
        assert content_sha == compute_comparison_content_sha(comparison)
        assert "baseSha" in json.loads(value_json)
        assert "base_sha" not in json.loads(value_json)
        assert store.load_behavior_comparison("run") == comparison

        with pytest.raises(ValueError, match="different content"):
            store.save_behavior_comparison("run", _comparison(status="partial"))
        assert store.load_behavior_comparison("run") == comparison
    connection.close()


def test_behavior_comparison_delete_allows_a_replacement_save() -> None:
    """Deleting is the only way past immutability, so a re-run can replace a failure."""

    failed = _comparison(status="failed")
    replacement = _comparison(status="partial")
    connection = migrated_connection()
    with PrReviewArtifactStore(connection) as store:
        store.save_behavior_comparison("run", failed)
        # Without the delete, the normal path still refuses to overwrite.
        with pytest.raises(ValueError, match="different content"):
            store.save_behavior_comparison("run", replacement)

        assert store.delete_behavior_comparison("run") is True
        assert store.load_behavior_comparison("run") is None
        store.save_behavior_comparison("run", replacement)
        assert store.load_behavior_comparison("run") == replacement

        # Immutability is restored for the replacement, not permanently waived.
        with pytest.raises(ValueError, match="different content"):
            store.save_behavior_comparison("run", failed)

        # Deleting what is not there is not an error; a re-run before the first
        # successful save must not blow up.
        assert store.delete_behavior_comparison("run") is True
        assert store.delete_behavior_comparison("run") is False
        assert store.delete_behavior_comparison("other-run") is False

        with pytest.raises(ValueError, match="run_id must not be empty"):
            store.delete_behavior_comparison("")
    connection.close()


def test_behavior_comparison_delete_is_scoped_to_one_run() -> None:
    connection = migrated_connection()
    with PrReviewArtifactStore(connection) as store:
        store.save_behavior_comparison("run-a", _comparison())
        store.save_behavior_comparison("run-b", _comparison(status="partial"))

        assert store.delete_behavior_comparison("run-a") is True
        assert store.load_behavior_comparison("run-a") is None
        assert store.load_behavior_comparison("run-b") == _comparison(status="partial")
    connection.close()


def test_behavior_comparison_load_rejects_hash_corruption() -> None:
    connection = migrated_connection()
    with PrReviewArtifactStore(connection) as store:
        store.save_behavior_comparison("run", _comparison())
        connection.execute(
            """
            UPDATE pr_review_behavior_comparisons
            SET content_sha = ?
            WHERE run_id = 'run'
            """,
            ("0" * 64,),
        )
        connection.commit()

        with pytest.raises(ValueError, match="SHA mismatch"):
            store.load_behavior_comparison("run")
    connection.close()


def test_revision_sources_and_comparison_survive_reopen(tmp_path) -> None:
    database = tmp_path / "reopen.sqlite"
    comparison = _comparison()
    with PrReviewArtifactStore(migrated_path(database)) as store:
        store.save_revision_sources(
            "run", "head", HEAD_SHA, {"./src//checkout.py": "charge()\n"}
        )
        store.save_behavior_comparison("run", comparison)

    with PrReviewArtifactStore(migrated_path(database)) as reopened:
        snapshot = reopened.load_revision_sources("run", "head")
        assert snapshot is not None
        assert snapshot.revision == HEAD_SHA
        assert dict(snapshot.sources) == {"src/checkout.py": "charge()\n"}
        assert reopened.load_behavior_comparison("run") == comparison


@pytest.mark.parametrize(
    "verdict",
    [
        "helpful_correct",
        "partially_correct",
        "incorrect",
        "missed_behavior",
        "false_positive",
    ],
)
def test_review_feedback_roundtrip_is_versioned_strict_and_revision_bound(
    verdict: str,
) -> None:
    comparison = _comparison()
    created_at = datetime(2026, 8, 1, 12, 30, tzinfo=UTC)
    feedback = create_review_feedback(
        run_id="run-a",
        comparison=comparison,
        verdict=verdict,
        correction="Report the retry behavior.",
        comment="The rest was grounded.",
        created_at=created_at,
    )

    with PrReviewArtifactStore(scratch_database()) as store:
        store.save_behavior_comparison("run-a", comparison)
        store.save_review_feedback(feedback)
        store.save_review_feedback(feedback)
        loaded = store.list_review_feedback(
            "run-a",
            comparison.id,
            compute_comparison_content_sha(comparison),
            BASE_SHA,
            HEAD_SHA,
        )

    assert loaded == (feedback,)
    assert feedback.schema_version == 1
    assert feedback.run_id == "run-a"
    assert feedback.comparison_id == comparison.id
    assert feedback.base_sha == BASE_SHA
    assert feedback.head_sha == HEAD_SHA


def test_review_feedback_isolated_by_run_and_exact_comparison_content() -> None:
    original = _comparison()
    replacement = _comparison(status="partial")
    feedback = create_review_feedback(
        run_id="run-a",
        comparison=original,
        verdict="incorrect",
    )
    with PrReviewArtifactStore(scratch_database()) as store:
        store.save_behavior_comparison("run-a", original)
        store.save_review_feedback(feedback)

        assert store.list_review_feedback(
            "run-b",
            original.id,
            compute_comparison_content_sha(original),
            BASE_SHA,
            HEAD_SHA,
        ) == ()
        assert store.list_review_feedback(
            "run-a",
            replacement.id,
            compute_comparison_content_sha(replacement),
            BASE_SHA,
            HEAD_SHA,
        ) == ()
        assert store.list_review_feedback(
            "run-a",
            original.id,
            compute_comparison_content_sha(original),
            BASE_SHA,
            HEAD_SHA,
        ) == (feedback,)


def test_review_feedback_targeted_deletion_does_not_delete_other_results() -> None:
    comparison = _comparison()
    first = create_review_feedback(
        run_id="run-a", comparison=comparison, verdict="helpful_correct"
    )
    second = create_review_feedback(
        run_id="run-b", comparison=comparison, verdict="false_positive"
    )
    identity = (
        comparison.id,
        compute_comparison_content_sha(comparison),
        BASE_SHA,
        HEAD_SHA,
    )
    with PrReviewArtifactStore(scratch_database()) as store:
        store.save_behavior_comparison("run-a", comparison)
        store.save_behavior_comparison("run-b", comparison)
        store.save_review_feedback(first)
        store.save_review_feedback(second)

        assert store.delete_review_feedback(first.id) is True
        assert store.delete_review_feedback(first.id) is False
        assert store.list_review_feedback("run-b", *identity) == (second,)
        assert store.delete_review_feedback_for_comparison("run-b", *identity) == 1
        assert store.delete_review_feedback_for_comparison("run-b", *identity) == 0


def test_review_feedback_rejects_malformed_or_corrupt_payload() -> None:
    comparison = _comparison()
    feedback = create_review_feedback(
        run_id="run-a", comparison=comparison, verdict="partially_correct"
    )
    with pytest.raises(ValidationError):
        ReviewFeedback.model_validate(
            {
                **feedback.model_dump(),
                "verdict": "almost_correct",
                "unexpected": True,
            }
        )

    connection = migrated_connection()
    with PrReviewArtifactStore(connection) as store:
        store.save_behavior_comparison("run-a", comparison)
        with pytest.raises(ValueError, match="does not match stored comparison"):
            store.save_review_feedback(
                feedback.model_copy(update={"comparison_content_sha": "0" * 64})
            )
        store.save_review_feedback(feedback)
        connection.execute(
            "UPDATE pr_review_feedback SET behavior_review_id = ? WHERE id = ?",
            ("corrupt_item", feedback.id),
        )
        connection.commit()
        with pytest.raises(ValueError, match="identity columns"):
            store.list_review_feedback(
                "run-a",
                comparison.id,
                compute_comparison_content_sha(comparison),
                BASE_SHA,
                HEAD_SHA,
            )
    connection.close()


def test_legacy_source_methods_and_aliases_remain_replaceable() -> None:
    with PrReviewArtifactStore(scratch_database()) as store:
        store.save_source_mapping("run", {"./src//a.py": "before"})
        store.save_sources("run", {"src/a.py": "after"})

        assert store.load_source_mapping("run") == {"src/a.py": "after"}
