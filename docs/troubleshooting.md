# Troubleshooting

Reproduce in demo mode first (`SPECCIRCUIT_DEMO_MODE=true`, see
[Running SpecCircuit](running.md#quick-start-no-credentials)): it runs the whole flow with
no credentials and no network, which separates product problems from configuration.

## Service will not start

1. Run `uv sync --frozen`, and start from the repository root (`.env` and relative
   database paths resolve against the working directory).
2. Read the first exception. Settings validation names the malformed value, and verification
   and database refusals are listed under
   [startup failure codes](running.md#startup-failure-codes).
3. A database error asking for `speccircuit-db upgrade` is resolved with the
   [migration runbook](migration-runbook.md).
4. Check that `SPECCIRCUIT_DATABASE_URL` starts with `sqlite:///` and its directory is
   writable, and that no other process holds a long transaction on the file.
5. Run `uv run pytest tests/test_config.py tests/test_api.py` to rule out the installation.

Do not fix an import problem by changing `PYTHONPATH`; `uv sync` installs the workspace.

## Health is OK but review is unavailable

`GET /api/health` reports `review_ready` and `local_review_ready` with a reason when either
is `false`. `true` means the configuration is complete, not that the credentials work. Check,
without pasting secrets anywhere:

- `SPECCIRCUIT_VCS_PROVIDER` selects the intended provider and its base URL is right;
- its token can read PR metadata, the diff, the repository file listing, and file contents;
- the Foundry base URL is HTTPS (plain HTTP only for a local loopback proxy), the auth mode
  matches your setup, and `SPECCIRCUIT_LLM_MODEL` names deployment IDs your endpoint knows;
- in `azure_cli` mode the backend runs with the `AZURE_CONFIG_DIR` and account you logged in
  with.

Two common causes:

- **Every PR submission is refused**: the PR host is not admitted. Set
  `SPECCIRCUIT_ALLOWED_PR_HOSTS`, or set the selected provider's token so its host is
  derived. `/api/health` shows the effective hosts under `pr_host_allowlist`.
- **A real PR fails within a second at step 1 with a bare `ValueError` and zero cost**:
  the API is still in demo mode, whose fixture VCS knows only the demo URL. This happens
  when it was started with `SPECCIRCUIT_DEMO_MODE=true` on the command line, because that
  overrides `.env` and survives `--reload`. Confirm with `"demo_mode": true` in
  `/api/health`, restart from a shell without the variable, then retry the run.

`uv run speccircuit-accept-real-providers --confirm-live-providers --pr-url '<url>'` runs one
full review against a test pull request in throwaway state and prints sanitized results.
It refuses to run in CI and in demo mode.

## A run is stuck or inconsistent

1. Note the run ID and read `GET /api/runs/{id}/events`.
2. If the run is paused for attention, decide it from the Attention view; do not retry it.
3. If it failed, fix the cause named by its failed step, then use the run's retry action.
4. A process restart interrupts background work: unfinished runs are marked `recoverable`
   on startup. Use the recover action (`POST /api/runs/{id}/recover`) once the cause is
   fixed. Recovery skips completed steps but may repeat an unfinished one.

Run one API worker: duplicate detection and background work are in-process.

## A workflow step failed

| Step | First suspects |
|---|---|
| 1 Collect PR metadata | PR URL shape, VCS credential or base URL |
| 2 Fetch revision snapshots | diff or file reads, path limits, an unparseable review profile |
| 3 Blast radius | source parsing; a pause for attention is not a failure |
| 4 Behavior comparison | model output, budgets, missing snapshots |
| 5 Code review | Foundry access, model output, tool budgets |
| 6 Verification | see [Verification](#verification); `unsupported`, `infrastructure_error`, and `policy_denied` are recorded results, not failures |
| 7 Reconciliation | failures are recorded and never fail the run |
| 8 Publication | publish credential, destination, or a moved head (`stale`) |
| 9 Complete | in `blocking` mode, an unmet protected requirement on an allowlisted repository |

Failures expose an exception type and status, not raw provider responses.

If the review step fails with `forced final LLM response was not valid review JSON`, raise
`SPECCIRCUIT_MAX_TOKENS`, since reasoning and the answer share that limit.

## Verification

| Symptom | Look at |
|---|---|
| The API refuses to start with `verification preflight failed: …` | the code names the missing piece; see [startup failure codes](running.md#startup-failure-codes) and [`containers/verification/README.md`](../containers/verification/README.md) |
| Every check is `policy_denied` | the repository is not in the profile's `approvedRepositories`, or a proposal used an unknown template or parameter; see `rationaleCodes` |
| `infrastructure_error` with `executor_unavailable` | no sandbox is bound (demo mode or `SPECCIRCUIT_VERIFICATION_REQUIRE_SANDBOX=false`); nothing ran |
| A gate is `inconclusive` although the suite ran | the required report was missing, truncated, unparseable, or empty; see the evidence's `reports[].state` |
| The Verification step output is `unsupported` | the provider could not materialize the revision |

## Inspecting the database

Prefer `uv run speccircuit-db status` and `uv run speccircuit-db verify`, which open the file
read-only. For queries, open a copy, or the live file read-only:

```bash
sqlite3 'file:/absolute/path/speccircuit.db?mode=ro'
```

```sql
PRAGMA query_only = ON;

-- recent runs
SELECT run_id, status, started_at, completed_at, error, cost
FROM projection_runs ORDER BY started_at DESC LIMIT 20;

-- one run's timeline
SELECT seq, timestamp, type, actor, payload
FROM events WHERE run_id = '<run-id>' ORDER BY seq;

-- step status
SELECT step, name, status, started_at, ended_at
FROM projection_steps WHERE run_id = '<run-id>' ORDER BY step;

-- open attention requests
SELECT request_id, run_id, reason, requested_at
FROM projection_attention_queue WHERE status = 'open';
```

The `events` table is the authoritative append-only log; the `projection_*` tables are
read models rebuilt from it. Never edit either by hand. The database can contain source
code and review content from the repositories you review: handle copies accordingly.
