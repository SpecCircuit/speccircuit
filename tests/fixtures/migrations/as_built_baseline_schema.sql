-- Frozen as-built baseline schema, dumped from sqlite_master after every
-- store created its tables. Used only to prove the 0001 migration fingerprint.
-- Do not edit.
CREATE TABLE events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    timestamp TEXT NOT NULL,
                    type TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    parent_id INTEGER,
                    tokens_in INTEGER NOT NULL DEFAULT 0,
                    tokens_out INTEGER NOT NULL DEFAULT 0,
                    cost REAL NOT NULL DEFAULT 0,
                    schema_version INTEGER NOT NULL,
                    content_hash TEXT NOT NULL,
                    UNIQUE (run_id, seq)
                );
CREATE INDEX events_run_seq ON events(run_id, seq);
CREATE TABLE projection_runs (
                run_id TEXT PRIMARY KEY, flow_name TEXT, status TEXT NOT NULL,
                inputs TEXT NOT NULL, started_at TEXT, completed_at TEXT,
                error TEXT, tokens_in INTEGER NOT NULL DEFAULT 0,
                tokens_out INTEGER NOT NULL DEFAULT 0, cost REAL NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                cache_write_tokens INTEGER NOT NULL DEFAULT 0,
                cost_source TEXT
            );
CREATE TABLE projection_steps (
                run_id TEXT NOT NULL, step INTEGER NOT NULL, name TEXT NOT NULL,
                status TEXT NOT NULL, started_at TEXT, ended_at TEXT, payload TEXT NOT NULL,
                PRIMARY KEY (run_id, step)
            );
CREATE TABLE projection_findings (
                source_event_id INTEGER NOT NULL, finding_index INTEGER NOT NULL,
                run_id TEXT NOT NULL, category TEXT, severity TEXT, file TEXT,
                lines TEXT, body TEXT, confidence REAL, data TEXT NOT NULL,
                PRIMARY KEY (source_event_id, finding_index)
            );
CREATE TABLE projection_attention_queue (
                request_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, status TEXT NOT NULL,
                reason TEXT, rationale TEXT, requested_at TEXT NOT NULL,
                resolved_at TEXT, decision TEXT, adjustments TEXT NOT NULL
            );
CREATE TABLE projection_cost_rollup (
                run_id TEXT NOT NULL, step INTEGER NOT NULL, skill TEXT NOT NULL,
                tokens_in INTEGER NOT NULL, tokens_out INTEGER NOT NULL, cost REAL NOT NULL,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                cache_write_tokens INTEGER NOT NULL DEFAULT 0,
                cost_source TEXT,
                PRIMARY KEY (run_id, step, skill)
            );
CREATE TABLE projection_applied_events (
                event_id INTEGER PRIMARY KEY
            );
CREATE TABLE projection_checkpoint (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                event_id INTEGER NOT NULL
            );
CREATE TABLE graph_snapshots (
                run_id TEXT PRIMARY KEY,
                graph_json TEXT NOT NULL
            );
CREATE TABLE source_snapshots (
                run_id TEXT NOT NULL,
                path TEXT NOT NULL,
                source TEXT NOT NULL,
                PRIMARY KEY (run_id, path),
                FOREIGN KEY (run_id) REFERENCES graph_snapshots(run_id) ON DELETE CASCADE
            );
CREATE TABLE pr_review_metadata (
                run_id TEXT PRIMARY KEY,
                value_json TEXT NOT NULL
            );
CREATE TABLE pr_review_diffs (
                run_id TEXT PRIMARY KEY,
                value_json TEXT NOT NULL
            );
CREATE TABLE pr_review_sources (
                run_id TEXT PRIMARY KEY,
                value_json TEXT NOT NULL
            );
CREATE TABLE pr_review_conventions (
                run_id TEXT PRIMARY KEY,
                value_json TEXT NOT NULL
            );
CREATE TABLE pr_review_blast_seeds (
                run_id TEXT PRIMARY KEY,
                value_json TEXT NOT NULL
            );
CREATE TABLE pr_review_revision_sources (
                run_id TEXT NOT NULL,
                side TEXT NOT NULL CHECK (side IN ('base', 'head')),
                revision TEXT NOT NULL,
                value_json TEXT NOT NULL,
                PRIMARY KEY (run_id, side)
            );
CREATE TABLE pr_review_behavior_comparisons (
                run_id TEXT PRIMARY KEY,
                content_sha TEXT NOT NULL,
                value_json TEXT NOT NULL
            );
CREATE TABLE pr_review_feedback (
                id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                comparison_id TEXT NOT NULL,
                comparison_content_sha TEXT NOT NULL,
                base_sha TEXT NOT NULL,
                head_sha TEXT NOT NULL,
                behavior_review_id TEXT,
                created_at TEXT NOT NULL,
                schema_version INTEGER NOT NULL CHECK (schema_version = 1),
                value_json TEXT NOT NULL
            );
CREATE INDEX pr_review_feedback_result_idx
                ON pr_review_feedback(
                    run_id, comparison_id, comparison_content_sha, base_sha, head_sha,
                    created_at, id
                );
CREATE TABLE runtime_cache (
                cache_key TEXT PRIMARY KEY,
                response_json TEXT NOT NULL,
                expires_at REAL NOT NULL
            );
CREATE TABLE prompt_bodies (
                content_hash TEXT NOT NULL,
                run_id TEXT NOT NULL,
                recorded_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                body TEXT NOT NULL,
                PRIMARY KEY (content_hash, run_id)
            );
CREATE INDEX prompt_bodies_run_idx ON prompt_bodies(run_id);
CREATE TABLE verification_requests (
    request_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    digest TEXT NOT NULL,
    schema_version INTEGER NOT NULL CHECK (schema_version = 1),
    created_at TEXT NOT NULL,
    body_json TEXT NOT NULL
);
CREATE INDEX verification_requests_run_idx
    ON verification_requests(run_id);
CREATE TABLE verification_attempts (
    attempt_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    request_id TEXT NOT NULL REFERENCES verification_requests(request_id),
    attempt_number INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN (
            'queued', 'running', 'completed', 'cancelled',
            'infrastructure_error', 'interrupted'
        )
    ),
    cancellation_requested INTEGER NOT NULL DEFAULT 0 CHECK (cancellation_requested IN (0, 1)),
    plan_digest TEXT NOT NULL,
    run_spec_digest TEXT NOT NULL,
    environment_digest TEXT NOT NULL,
    failure_code TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    body_json TEXT NOT NULL,
    UNIQUE (request_id, attempt_number)
);
CREATE INDEX verification_attempts_run_idx
    ON verification_attempts(run_id);
CREATE TABLE verification_evidence (
    evidence_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    request_id TEXT NOT NULL REFERENCES verification_requests(request_id),
    attempt_id TEXT NOT NULL REFERENCES verification_attempts(attempt_id),
    check_id TEXT NOT NULL,
    status TEXT NOT NULL,
    digest TEXT NOT NULL,
    body_json TEXT NOT NULL,
    UNIQUE (attempt_id, check_id)
);
CREATE INDEX verification_evidence_run_idx
    ON verification_evidence(run_id);
CREATE TABLE verification_claim_assessments (
    assessment_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    request_id TEXT NOT NULL REFERENCES verification_requests(request_id),
    attempt_id TEXT NOT NULL REFERENCES verification_attempts(attempt_id),
    claim_id TEXT NOT NULL,
    status TEXT NOT NULL,
    digest TEXT NOT NULL,
    body_json TEXT NOT NULL
);
CREATE INDEX verification_claim_assessments_run_idx
    ON verification_claim_assessments(run_id);
CREATE TABLE verification_gate_decisions (
    decision_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    request_id TEXT NOT NULL REFERENCES verification_requests(request_id),
    attempt_id TEXT NOT NULL REFERENCES verification_attempts(attempt_id),
    scope_key TEXT NOT NULL,
    status TEXT NOT NULL,
    digest TEXT NOT NULL,
    body_json TEXT NOT NULL
);
CREATE INDEX verification_gate_decisions_run_idx
    ON verification_gate_decisions(run_id);
CREATE TABLE verification_gate_selection (
    request_id TEXT NOT NULL REFERENCES verification_requests(request_id),
    scope_key TEXT NOT NULL,
    decision_id TEXT NOT NULL REFERENCES verification_gate_decisions(decision_id),
    run_id TEXT NOT NULL,
    selected_at TEXT NOT NULL,
    PRIMARY KEY (request_id, scope_key),
    UNIQUE (request_id, scope_key)
);
CREATE INDEX verification_gate_selection_run_idx
    ON verification_gate_selection(run_id);
CREATE TABLE verification_change_provenance (
    provenance_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    comparison_id TEXT NOT NULL,
    digest TEXT NOT NULL,
    body_json TEXT NOT NULL
);
CREATE INDEX verification_change_provenance_run_idx
    ON verification_change_provenance(run_id);
CREATE TABLE verification_policy_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('profile', 'policy')),
    resource_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    digest TEXT NOT NULL,
    actor TEXT NOT NULL,
    activated_at TEXT NOT NULL
);
