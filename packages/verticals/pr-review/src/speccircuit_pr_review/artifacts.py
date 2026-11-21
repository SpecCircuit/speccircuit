"""Operational SQLite snapshots used while executing a PR review."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Any, Literal
from uuid import uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    StringConstraints,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel

from speccircuit_core.behavior import (
    BehaviorComparison,
    canonical_comparison_json,
    compute_comparison_content_sha,
)
from speccircuit_core.graph import normalize_source_path
from speccircuit_core.models import PRDiff, PRMetadata
from speccircuit_core.sqlite import connect_sqlite, require_schema

ARTIFACT_TABLES: tuple[str, ...] = (
    "pr_review_metadata",
    "pr_review_diffs",
    "pr_review_sources",
    "pr_review_conventions",
    "pr_review_blast_seeds",
    "pr_review_revision_sources",
    "pr_review_behavior_comparisons",
    "pr_review_feedback",
)

REVIEW_FEEDBACK_SCHEMA_VERSION = 1
ReviewFeedbackVerdict = Literal[
    "helpful_correct",
    "partially_correct",
    "incorrect",
    "missed_behavior",
    "false_positive",
]
_FeedbackText = Annotated[str, StringConstraints(min_length=1, max_length=4_000)]
_Identifier = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"),
]
_GitObjectId = Annotated[
    str,
    StringConstraints(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$"),
]
_ContentSha = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class ReviewFeedback(BaseModel):
    """Versioned reviewer judgment bound to one immutable comparison result."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        allow_inf_nan=False,
        extra="forbid",
        frozen=True,
        populate_by_name=True,
        revalidate_instances="always",
        strict=True,
        str_strip_whitespace=True,
    )

    schema_version: Literal[REVIEW_FEEDBACK_SCHEMA_VERSION] = REVIEW_FEEDBACK_SCHEMA_VERSION
    id: _Identifier
    run_id: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    comparison_id: _Identifier
    comparison_content_sha: _ContentSha
    base_sha: _GitObjectId
    head_sha: _GitObjectId
    behavior_review_id: _Identifier | None = None
    verdict: ReviewFeedbackVerdict
    correction: _FeedbackText | None = None
    comment: _FeedbackText | None = None
    created_at: datetime

    @field_validator("schema_version", mode="before")
    @classmethod
    def validate_schema_version_is_integer(cls, value: Any) -> Any:
        if type(value) is not int:
            raise ValueError("schemaVersion must be an integer")
        return value

    @model_validator(mode="after")
    def validate_identity(self) -> ReviewFeedback:
        if self.base_sha == self.head_sha:
            raise ValueError("baseSha and headSha must be distinct")
        if self.created_at.tzinfo is None or self.created_at.utcoffset() is None:
            raise ValueError("createdAt must include a timezone")
        return self


def create_review_feedback(
    *,
    run_id: str,
    comparison: BehaviorComparison,
    verdict: ReviewFeedbackVerdict,
    behavior_review_id: str | None = None,
    correction: str | None = None,
    comment: str | None = None,
    created_at: datetime | None = None,
) -> ReviewFeedback:
    """Create feedback while deriving every result-association field server-side."""

    comparison = BehaviorComparison.model_validate(comparison)
    if behavior_review_id is not None and behavior_review_id not in {
        item.id for item in comparison.behaviors
    }:
        raise ValueError("behavior review ID does not belong to comparison")
    return ReviewFeedback(
        id=f"feedback_{uuid4().hex}",
        run_id=run_id,
        comparison_id=comparison.id,
        comparison_content_sha=compute_comparison_content_sha(comparison),
        base_sha=comparison.base_sha,
        head_sha=comparison.head_sha,
        behavior_review_id=behavior_review_id,
        verdict=verdict,
        correction=correction,
        comment=comment,
        created_at=created_at or datetime.now(UTC),
    )


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _canonical_feedback_json(feedback: ReviewFeedback) -> str:
    return json.dumps(
        feedback.model_dump(mode="json", by_alias=True),
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _validate_revision(revision: str) -> str:
    if not isinstance(revision, str) or re.fullmatch(
        r"(?:[0-9a-f]{40}|[0-9a-f]{64})", revision
    ) is None:
        raise ValueError("revision must be an exact lowercase 40- or 64-character SHA")
    return revision


def _validate_side(side: str) -> Literal["base", "head"]:
    if side == "base":
        return "base"
    if side == "head":
        return "head"
    raise ValueError("side must be 'base' or 'head'")


def _validate_content_sha(content_sha: str) -> str:
    if (
        not isinstance(content_sha, str)
        or re.fullmatch(r"[0-9a-f]{64}", content_sha) is None
    ):
        raise ValueError("content SHA must be an exact lowercase SHA-256 digest")
    return content_sha


def _normalize_sources(
    sources: Mapping[str, str], *, invalid_content_error: type[Exception] = TypeError
) -> dict[str, str]:
    normalized: dict[str, str] = {}
    for raw_path, source in sources.items():
        path = normalize_source_path(raw_path)
        if path in normalized:
            raise ValueError(f"duplicate normalized source path: {path}")
        if not isinstance(source, str):
            raise invalid_content_error("source content must be text")
        normalized[path] = source
    return dict(sorted(normalized.items()))


@dataclass(frozen=True)
class RevisionSourceSnapshot:
    """Immutable source mapping captured from one side of a Git comparison."""

    side: Literal["base", "head"]
    revision: str
    sources: Mapping[str, str]

    def __post_init__(self) -> None:
        object.__setattr__(self, "side", _validate_side(self.side))
        object.__setattr__(self, "revision", _validate_revision(self.revision))
        normalized = _normalize_sources(self.sources, invalid_content_error=ValueError)
        object.__setattr__(self, "sources", MappingProxyType(normalized))


class PrReviewArtifactStore:
    """Persist execution inputs; these snapshots are never event projections."""

    def __init__(self, database: str | Path | sqlite3.Connection) -> None:
        self._owns_connection = not isinstance(database, sqlite3.Connection)
        if isinstance(database, sqlite3.Connection):
            self._connection = database
        else:
            self._connection = connect_sqlite(database)
        self._closed = False
        try:
            require_schema(
                self._connection, ARTIFACT_TABLES, store="PR review artifact store"
            )
        except Exception:
            self.close()
            raise

    @staticmethod
    def _validate_run_id(run_id: str) -> None:
        if not run_id:
            raise ValueError("run_id must not be empty")

    def _save(self, table: str, run_id: str, value: object) -> None:
        self._validate_run_id(run_id)
        with self._connection:
            self._connection.execute(
                f"INSERT OR REPLACE INTO {table}(run_id, value_json) VALUES (?, ?)",
                (run_id, _canonical_json(value)),
            )

    def _load(self, table: str, run_id: str) -> object | None:
        self._validate_run_id(run_id)
        row = self._connection.execute(
            f"SELECT value_json FROM {table} WHERE run_id = ?", (run_id,)
        ).fetchone()
        return None if row is None else json.loads(row[0])

    def save_metadata(self, run_id: str, metadata: PRMetadata) -> None:
        self._save("pr_review_metadata", run_id, metadata.model_dump(mode="json"))

    def load_metadata(self, run_id: str) -> PRMetadata | None:
        value = self._load("pr_review_metadata", run_id)
        return None if value is None else PRMetadata.model_validate(value)

    @staticmethod
    def _validate_diff_paths(diff: PRDiff) -> PRDiff:
        for changed in diff.files:
            normalize_source_path(changed.path)
            if changed.old_path is not None:
                normalize_source_path(changed.old_path)
        return diff

    def save_diff(self, run_id: str, diff: PRDiff) -> None:
        self._validate_diff_paths(diff)
        self._save("pr_review_diffs", run_id, diff.model_dump(mode="json"))

    def load_diff(self, run_id: str) -> PRDiff | None:
        value = self._load("pr_review_diffs", run_id)
        if value is None:
            return None
        return self._validate_diff_paths(PRDiff.model_validate(value))

    def save_sources(self, run_id: str, sources: Mapping[str, str]) -> None:
        self._save("pr_review_sources", run_id, _normalize_sources(sources))

    def load_sources(self, run_id: str) -> dict[str, str] | None:
        value = self._load("pr_review_sources", run_id)
        if value is None:
            return None
        if not isinstance(value, dict):
            raise ValueError("invalid source snapshot")
        return _normalize_sources(value, invalid_content_error=ValueError)

    def save_conventions(self, run_id: str, conventions: Mapping[str, str]) -> None:
        self._save("pr_review_conventions", run_id, _normalize_sources(conventions))

    def load_conventions(self, run_id: str) -> dict[str, str] | None:
        value = self._load("pr_review_conventions", run_id)
        if value is None:
            return None
        if not isinstance(value, dict):
            raise ValueError("invalid conventions snapshot")
        return _normalize_sources(value, invalid_content_error=ValueError)

    def save_revision_sources(
        self,
        run_id: str,
        side: Literal["base", "head"],
        revision: str,
        sources: Mapping[str, str],
    ) -> None:
        self._validate_run_id(run_id)
        validated_side = _validate_side(side)
        validated_revision = _validate_revision(revision)
        value_json = _canonical_json(_normalize_sources(sources))
        with self._connection:
            self._connection.execute(
                """
                INSERT OR IGNORE INTO pr_review_revision_sources(
                    run_id, side, revision, value_json
                ) VALUES (?, ?, ?, ?)
                """,
                (run_id, validated_side, validated_revision, value_json),
            )
            row = self._connection.execute(
                """
                SELECT revision, value_json
                FROM pr_review_revision_sources
                WHERE run_id = ? AND side = ?
                """,
                (run_id, validated_side),
            ).fetchone()
            if row != (validated_revision, value_json):
                raise ValueError(
                    "revision source snapshot already exists with different content"
                )

    def load_revision_sources(
        self, run_id: str, side: Literal["base", "head"]
    ) -> RevisionSourceSnapshot | None:
        self._validate_run_id(run_id)
        validated_side = _validate_side(side)
        row = self._connection.execute(
            """
            SELECT side, revision, value_json
            FROM pr_review_revision_sources
            WHERE run_id = ? AND side = ?
            """,
            (run_id, validated_side),
        ).fetchone()
        if row is None:
            return None
        stored_side, revision, value_json = row
        validated_stored_side = _validate_side(stored_side)
        validated_revision = _validate_revision(revision)
        try:
            value = json.loads(value_json)
        except (json.JSONDecodeError, TypeError):
            raise ValueError("invalid revision source snapshot JSON") from None
        if not isinstance(value, dict):
            raise ValueError("invalid revision source snapshot")
        sources = _normalize_sources(value, invalid_content_error=ValueError)
        return RevisionSourceSnapshot(
            side=validated_stored_side,
            revision=validated_revision,
            sources=sources,
        )

    def delete_revision_sources(self, run_id: str) -> int:
        """Drop both revision snapshots so a run re-pinned to a new head can store its own.

        ``save_revision_sources`` refuses a second snapshot for a side, which keeps a
        replayed step from rewriting what a review read. Only a re-snapshot after the
        pull request's head moved deletes first.
        """

        self._validate_run_id(run_id)
        with self._connection:
            cursor = self._connection.execute(
                "DELETE FROM pr_review_revision_sources WHERE run_id = ?", (run_id,)
            )
        return cursor.rowcount

    def save_behavior_comparison(
        self, run_id: str, comparison: BehaviorComparison
    ) -> None:
        self._validate_run_id(run_id)
        value_json = canonical_comparison_json(comparison)
        content_sha = compute_comparison_content_sha(comparison)
        with self._connection:
            self._connection.execute(
                """
                INSERT OR IGNORE INTO pr_review_behavior_comparisons(
                    run_id, content_sha, value_json
                ) VALUES (?, ?, ?)
                """,
                (run_id, content_sha, value_json),
            )
            row = self._connection.execute(
                """
                SELECT content_sha, value_json
                FROM pr_review_behavior_comparisons
                WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
            if row != (content_sha, value_json):
                raise ValueError(
                    "behavior comparison already exists with different content"
                )

    def load_behavior_comparison(self, run_id: str) -> BehaviorComparison | None:
        self._validate_run_id(run_id)
        row = self._connection.execute(
            """
            SELECT content_sha, value_json
            FROM pr_review_behavior_comparisons
            WHERE run_id = ?
            """,
            (run_id,),
        ).fetchone()
        if row is None:
            return None
        content_sha, value_json = row
        _validate_content_sha(content_sha)
        try:
            comparison = BehaviorComparison.model_validate_json(value_json)
        except (ValueError, TypeError):
            raise ValueError("invalid behavior comparison JSON") from None
        if compute_comparison_content_sha(comparison) != content_sha:
            raise ValueError("behavior comparison content SHA mismatch")
        return comparison

    def delete_behavior_comparison(self, run_id: str) -> bool:
        """Drop a stored comparison so an operator-requested re-run can replace it.

        ``save_behavior_comparison`` rejects differing content for a run, which is what
        keeps a replayed step from silently rewriting history. Deleting first confines
        that replacement to a deliberate re-run. Historical feedback remains isolated
        by its comparison content SHA until targeted feedback or whole-run deletion.
        """

        self._validate_run_id(run_id)
        with self._connection:
            cursor = self._connection.execute(
                "DELETE FROM pr_review_behavior_comparisons WHERE run_id = ?",
                (run_id,),
            )
        return cursor.rowcount > 0

    def save_review_feedback(self, feedback: ReviewFeedback) -> None:
        """Insert one immutable feedback record, idempotently by feedback ID."""

        feedback = ReviewFeedback.model_validate(feedback)
        comparison = self.load_behavior_comparison(feedback.run_id)
        if comparison is None:
            raise ValueError("review feedback requires a stored behavior comparison")
        expected_identity = (
            comparison.id,
            compute_comparison_content_sha(comparison),
            comparison.base_sha,
            comparison.head_sha,
        )
        feedback_identity = (
            feedback.comparison_id,
            feedback.comparison_content_sha,
            feedback.base_sha,
            feedback.head_sha,
        )
        if feedback_identity != expected_identity:
            raise ValueError("review feedback does not match stored comparison")
        behavior_ids = {item.id for item in comparison.behaviors}
        if (
            feedback.behavior_review_id is not None
            and feedback.behavior_review_id not in behavior_ids
        ):
            raise ValueError("behavior review ID does not belong to stored comparison")
        value_json = _canonical_feedback_json(feedback)
        stored = (
            feedback.run_id,
            feedback.comparison_id,
            feedback.comparison_content_sha,
            feedback.base_sha,
            feedback.head_sha,
            feedback.behavior_review_id,
            feedback.created_at.isoformat(),
            feedback.schema_version,
            value_json,
        )
        with self._connection:
            self._connection.execute(
                """
                INSERT OR IGNORE INTO pr_review_feedback(
                    id, run_id, comparison_id, comparison_content_sha, base_sha, head_sha,
                    behavior_review_id, created_at, schema_version, value_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (feedback.id, *stored),
            )
            row = self._connection.execute(
                """
                SELECT run_id, comparison_id, comparison_content_sha, base_sha, head_sha,
                       behavior_review_id, created_at, schema_version, value_json
                FROM pr_review_feedback
                WHERE id = ?
                """,
                (feedback.id,),
            ).fetchone()
            if row != stored:
                raise ValueError("review feedback already exists with different content")

    @staticmethod
    def _load_review_feedback_row(row: tuple[object, ...]) -> ReviewFeedback:
        (
            stored_id,
            run_id,
            comparison_id,
            comparison_content_sha,
            base_sha,
            head_sha,
            behavior_review_id,
            created_at,
            schema_version,
            value_json,
        ) = row
        try:
            feedback = ReviewFeedback.model_validate_json(value_json)
        except (ValueError, TypeError):
            raise ValueError("invalid review feedback JSON") from None
        expected = (
            feedback.id,
            feedback.run_id,
            feedback.comparison_id,
            feedback.comparison_content_sha,
            feedback.base_sha,
            feedback.head_sha,
            feedback.behavior_review_id,
            feedback.created_at.isoformat(),
            feedback.schema_version,
        )
        if expected != (
            stored_id,
            run_id,
            comparison_id,
            comparison_content_sha,
            base_sha,
            head_sha,
            behavior_review_id,
            created_at,
            schema_version,
        ):
            raise ValueError("review feedback identity columns do not match JSON")
        return feedback

    def list_review_feedback(
        self,
        run_id: str,
        comparison_id: str,
        comparison_content_sha: str,
        base_sha: str,
        head_sha: str,
    ) -> tuple[ReviewFeedback, ...]:
        """Read feedback for one exact immutable comparison result only."""

        self._validate_run_id(run_id)
        _validate_content_sha(comparison_content_sha)
        _validate_revision(base_sha)
        _validate_revision(head_sha)
        rows = self._connection.execute(
            """
            SELECT id, run_id, comparison_id, comparison_content_sha, base_sha, head_sha,
                   behavior_review_id, created_at, schema_version, value_json
            FROM pr_review_feedback
            WHERE run_id = ? AND comparison_id = ? AND comparison_content_sha = ?
              AND base_sha = ? AND head_sha = ?
            ORDER BY created_at, id
            """,
            (run_id, comparison_id, comparison_content_sha, base_sha, head_sha),
        ).fetchall()
        return tuple(self._load_review_feedback_row(row) for row in rows)

    def delete_review_feedback(self, feedback_id: str) -> bool:
        """Delete one feedback record for targeted retention/privacy handling."""

        if not feedback_id:
            raise ValueError("feedback_id must not be empty")
        with self._connection:
            cursor = self._connection.execute(
                "DELETE FROM pr_review_feedback WHERE id = ?", (feedback_id,)
            )
        return cursor.rowcount > 0

    def delete_review_feedback_for_comparison(
        self,
        run_id: str,
        comparison_id: str,
        comparison_content_sha: str,
        base_sha: str,
        head_sha: str,
    ) -> int:
        """Delete feedback for one exact result; this is intentionally not run-wide."""

        self._validate_run_id(run_id)
        _validate_content_sha(comparison_content_sha)
        _validate_revision(base_sha)
        _validate_revision(head_sha)
        with self._connection:
            cursor = self._connection.execute(
                """
                DELETE FROM pr_review_feedback
                WHERE run_id = ? AND comparison_id = ? AND comparison_content_sha = ?
                  AND base_sha = ? AND head_sha = ?
                """,
                (run_id, comparison_id, comparison_content_sha, base_sha, head_sha),
            )
        return cursor.rowcount

    def save_blast_seed_ids(self, run_id: str, seed_ids: Sequence[str]) -> None:
        if any(not isinstance(seed_id, str) or not seed_id for seed_id in seed_ids):
            raise ValueError("blast seed IDs must be non-empty strings")
        self._save("pr_review_blast_seeds", run_id, sorted(set(seed_ids)))

    def load_blast_seed_ids(self, run_id: str) -> tuple[str, ...] | None:
        value = self._load("pr_review_blast_seeds", run_id)
        if value is None:
            return None
        if not isinstance(value, list) or any(
            not isinstance(seed_id, str) or not seed_id for seed_id in value
        ):
            raise ValueError("invalid blast seed snapshot")
        return tuple(sorted(set(value)))

    save_pr_metadata = save_metadata
    load_pr_metadata = load_metadata
    save_pr_diff = save_diff
    load_pr_diff = load_diff
    save_source_mapping = save_sources
    load_source_mapping = load_sources
    save_blast_seeds = save_blast_seed_ids
    load_blast_seeds = load_blast_seed_ids

    def close(self) -> None:
        if not self._closed and self._owns_connection:
            self._connection.close()
        self._closed = True

    def __enter__(self) -> PrReviewArtifactStore:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()
