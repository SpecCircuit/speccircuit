"""Persistent semantic program tables.

Hand-written. Every insert-once body is stored as canonical JSON beside its digest and is
verified on load. The only mutable columns are pointer state, attachment access and
publication state, publication record state, behavior retirement, and run references that
an explicit run deletion turns into tombstones (``run_id`` NULL, evidence ``withdrawn``).
Run references are deliberately not foreign keys: runs live in the run-scoped tables and
are deleted independently.
"""

from __future__ import annotations

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE program_projects (
        project_id TEXT PRIMARY KEY,
        body_json TEXT NOT NULL,
        digest TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE program_repository_attachments (
        attachment_id TEXT PRIMARY KEY,
        project_id TEXT NOT NULL REFERENCES program_projects(project_id),
        provider_kind TEXT NOT NULL,
        host TEXT NOT NULL,
        repository_key TEXT NOT NULL,
        identity_json TEXT NOT NULL,
        identity_digest TEXT NOT NULL,
        read_grant_ref TEXT,
        publish_grant_ref TEXT,
        publication_enabled INTEGER NOT NULL DEFAULT 0 CHECK (publication_enabled IN (0, 1)),
        access_status TEXT NOT NULL
            CHECK (access_status IN ('unverified', 'verified', 'access_lost')),
        access_checked_at TEXT,
        created_at TEXT NOT NULL,
        UNIQUE (project_id, provider_kind, host, repository_key)
    )
    """,
    "CREATE INDEX program_attachments_project_idx ON program_repository_attachments(project_id)",
    """
    CREATE TABLE program_behaviors (
        project_id TEXT NOT NULL REFERENCES program_projects(project_id),
        project_behavior_id TEXT NOT NULL,
        attachment_id TEXT NOT NULL REFERENCES program_repository_attachments(attachment_id),
        title TEXT NOT NULL,
        retired INTEGER NOT NULL DEFAULT 0 CHECK (retired IN (0, 1)),
        created_at TEXT NOT NULL,
        PRIMARY KEY (project_id, project_behavior_id)
    )
    """,
    """
    CREATE TABLE program_behavior_revisions (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id TEXT NOT NULL,
        project_behavior_id TEXT NOT NULL,
        behavior_revision TEXT NOT NULL,
        origin TEXT NOT NULL,
        promotion_id TEXT,
        record_json TEXT NOT NULL,
        record_digest TEXT NOT NULL,
        body_json TEXT NOT NULL,
        body_digest TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE (project_id, project_behavior_id, behavior_revision),
        FOREIGN KEY (project_id, project_behavior_id)
            REFERENCES program_behaviors(project_id, project_behavior_id)
    )
    """,
    """
    CREATE TABLE program_pointers (
        project_id TEXT NOT NULL,
        project_behavior_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('current', 'desired')),
        revision TEXT NOT NULL,
        version INTEGER NOT NULL CHECK (version >= 1),
        updated_at TEXT NOT NULL,
        PRIMARY KEY (project_id, project_behavior_id, kind),
        FOREIGN KEY (project_id, project_behavior_id, revision)
            REFERENCES program_behavior_revisions(
                project_id, project_behavior_id, behavior_revision
            )
    )
    """,
    """
    CREATE TABLE program_pointer_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id TEXT NOT NULL,
        project_behavior_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        version INTEGER NOT NULL,
        move_json TEXT NOT NULL,
        move_digest TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        UNIQUE (project_id, project_behavior_id, kind, version)
    )
    """,
    """
    CREATE TABLE program_transactions (
        project_id TEXT NOT NULL,
        transaction_id TEXT NOT NULL,
        project_behavior_id TEXT NOT NULL,
        status TEXT NOT NULL,
        body_json TEXT NOT NULL,
        digest TEXT NOT NULL,
        outcome_json TEXT NOT NULL,
        outcome_digest TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        PRIMARY KEY (project_id, transaction_id)
    )
    """,
    "CREATE INDEX program_transactions_behavior_idx"
    " ON program_transactions(project_id, project_behavior_id)",
    """
    CREATE TABLE program_promotions (
        project_id TEXT NOT NULL,
        promotion_id TEXT NOT NULL,
        project_behavior_id TEXT NOT NULL,
        run_id TEXT,
        run_withdrawn INTEGER NOT NULL DEFAULT 0 CHECK (run_withdrawn IN (0, 1)),
        body_json TEXT NOT NULL,
        digest TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        PRIMARY KEY (project_id, promotion_id)
    )
    """,
    "CREATE INDEX program_promotions_run_idx ON program_promotions(run_id)",
    """
    CREATE TABLE program_evidence_pins (
        project_id TEXT NOT NULL,
        promotion_id TEXT NOT NULL,
        position INTEGER NOT NULL,
        kind TEXT NOT NULL,
        record_id TEXT NOT NULL,
        digest TEXT NOT NULL,
        status TEXT NOT NULL,
        availability TEXT NOT NULL CHECK (availability IN ('available', 'withdrawn')),
        run_id TEXT,
        PRIMARY KEY (project_id, promotion_id, position),
        FOREIGN KEY (project_id, promotion_id)
            REFERENCES program_promotions(project_id, promotion_id)
    )
    """,
    "CREATE INDEX program_evidence_pins_run_idx ON program_evidence_pins(run_id)",
    """
    CREATE TABLE program_reconciliation_runs (
        project_id TEXT NOT NULL,
        reconciliation_id TEXT NOT NULL,
        attachment_id TEXT NOT NULL,
        run_id TEXT,
        comparison_content_sha TEXT NOT NULL,
        body_json TEXT NOT NULL,
        digest TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        PRIMARY KEY (project_id, reconciliation_id)
    )
    """,
    "CREATE INDEX program_reconciliation_runs_run_idx ON program_reconciliation_runs(run_id)",
    """
    CREATE TABLE program_reconciliation_candidates (
        project_id TEXT NOT NULL,
        reconciliation_id TEXT NOT NULL,
        candidate_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        initial_status TEXT NOT NULL,
        body_json TEXT NOT NULL,
        digest TEXT NOT NULL,
        PRIMARY KEY (project_id, reconciliation_id, candidate_id),
        FOREIGN KEY (project_id, reconciliation_id)
            REFERENCES program_reconciliation_runs(project_id, reconciliation_id)
    )
    """,
    """
    CREATE TABLE program_ambiguity_resolutions (
        project_id TEXT NOT NULL,
        resolution_id TEXT NOT NULL,
        reconciliation_id TEXT NOT NULL,
        candidate_id TEXT NOT NULL,
        body_json TEXT NOT NULL,
        digest TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        PRIMARY KEY (project_id, resolution_id),
        UNIQUE (project_id, reconciliation_id, candidate_id)
    )
    """,
    """
    CREATE TABLE program_semantic_comparisons (
        project_id TEXT NOT NULL,
        comparison_id TEXT NOT NULL,
        project_behavior_id TEXT NOT NULL,
        body_json TEXT NOT NULL,
        digest TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        PRIMARY KEY (project_id, comparison_id)
    )
    """,
    """
    CREATE TABLE program_snapshot_coverage (
        run_id TEXT NOT NULL,
        digest TEXT NOT NULL,
        body_json TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        PRIMARY KEY (run_id, digest)
    )
    """,
    "CREATE INDEX program_snapshot_coverage_digest_idx ON program_snapshot_coverage(digest)",
    """
    CREATE TABLE program_publication_targets (
        project_id TEXT NOT NULL,
        target_id TEXT NOT NULL,
        attachment_id TEXT NOT NULL,
        body_json TEXT NOT NULL,
        digest TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        PRIMARY KEY (project_id, target_id)
    )
    """,
    """
    CREATE TABLE program_publication_records (
        idempotency_key TEXT PRIMARY KEY,
        project_id TEXT NOT NULL,
        target_id TEXT NOT NULL,
        semantic_comparison_id TEXT NOT NULL,
        behavior_revision TEXT NOT NULL,
        artifact_kind TEXT NOT NULL,
        state TEXT NOT NULL,
        body_json TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX program_publication_records_target_idx"
    " ON program_publication_records(project_id, target_id)",
    """
    CREATE TABLE program_publication_attempts (
        attempt_id TEXT PRIMARY KEY,
        idempotency_key TEXT NOT NULL,
        project_id TEXT NOT NULL,
        body_json TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX program_publication_attempts_key_idx"
    " ON program_publication_attempts(idempotency_key)",
    """
    CREATE TABLE project_events (
        project_id TEXT NOT NULL,
        sequence INTEGER NOT NULL CHECK (sequence >= 1),
        event_type TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        previous_hash TEXT NOT NULL,
        event_hash TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        PRIMARY KEY (project_id, sequence)
    )
    """,
    """
    CREATE TABLE program_deletion_audit (
        project_id TEXT PRIMARY KEY,
        deleted_at TEXT NOT NULL,
        operator_id TEXT NOT NULL,
        final_event_hash TEXT NOT NULL,
        event_count INTEGER NOT NULL,
        deleted_rows INTEGER NOT NULL
    )
    """,
)


def upgrade() -> None:
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    raise NotImplementedError(
        "alpha migrations have no downgrade; restore from the verified pre-upgrade backup"
    )
