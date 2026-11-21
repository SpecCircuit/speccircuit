# Support

SpecCircuit is an early-stage open-source project (see [Architecture](docs/architecture.md)).
It is self-hosted and single-operator: not a hosted service and not a multi-tenant product.
Nothing it produces claims behavior acceptance, conformance proof, semantic truth, defect
absence, or merge safety.

## Where to ask

| You have | Use |
|---|---|
| A question, an idea, or a "how do I" | [GitHub Discussions](https://github.com/SpecCircuit/speccircuit/discussions) |
| A bug or a feature request | [GitHub Issues](https://github.com/SpecCircuit/speccircuit/issues) |
| A suspected vulnerability | [`SECURITY.md`](SECURITY.md) (private reporting), **never a public issue** |

**There is no service-level objective and no support commitment.** Specifically:

- no availability, uptime, or response-time target;
- no guaranteed fix timeline for any report;
- no backports; `main` is the only supported line;
- best-effort help only, from a single maintainer.

Publishing a service level before it can be measured would be an unverifiable claim.

## Support limits

| | Position |
|---|---|
| Deployment | **Self-hosted only**, on the operator's own host or private network. No hosted service, no multi-tenant mode. |
| Database | **SQLite only**, one local file, **one API process** (one Uvicorn worker). PostgreSQL is not supported. |
| Upgrade path | From this release onward the supported upgrade path is `speccircuit-db upgrade --backup-dir <dir>` with the API stopped; it takes a verified backup first. Rollback is `speccircuit-db restore` from that backup ([migration runbook](docs/migration-runbook.md)). There are no downgrade scripts. |
| Source control | GitHub.com and GitHub Enterprise Server (`/api/v3`, no context path), Bitbucket **Data Center / Server**, and approved-root local Git. **Bitbucket Cloud and GitLab are not supported.** |
| Publication | Off by default. Enabled only per repository attachment with a **separate publish grant**: a GitHub App (GitHub.com; customer-registered App for GHES) or a repository-scoped Bitbucket DC publish token. Published output is informational behavior comparison plus, only in blocking mode for allowlisted repositories, a scoped protected-requirements status. |
| Languages | Source collection recognizes `.js`, `.jsx`, `.py`, `.ts`, `.tsx`; snapshots are bounded and coverage is reported, not whole-repository proof. Other languages are recorded as `unsupported_language`. |
| Verification mode | `.env.example` sets `SPECCIRCUIT_VERIFICATION_MODE=disabled`: no check is executed, so a review records no executable evidence, claim-support assessment, or gate decision, a finding's reproduction recipe is shown as not run, and no protected-requirements status can be published. `shadow` and `blocking` need rootless Podman and a verification image you build and pin yourself ([sandboxed verification](docs/running.md#sandboxed-verification)); they are **experimental**: no production use has been recorded. |
| Persistent history | Promotion, correction, pointer moves, and ambiguity resolution are human actions, enabled by `SPECCIRCUIT_PROGRAM_WRITES_ENABLED` and attributed to `SPECCIRCUIT_OPERATOR_ID`. That is attribution on a single-operator install, **not authentication**. |
| Feedback and conventions retrieval | **Disabled.** No preregistered evaluation has shown an improvement. |
| Graphical editor | DRAKON corrective editing is optional (`SPECCIRCUIT_GRAPHICAL_DRAKON_ENABLED`); every operation is also available through the HTTP API, the `speccircuit-program` CLI, and deterministic text. |
| Model provider | Azure / Microsoft Foundry Claude deployments (`api_key` or `azure_cli` auth). |
| Toolchain | Python 3.12, Node.js 20+, pnpm 10. |

No validated deployment has been recorded yet. An unrecorded deployment is untested, not
thereby unsupported.

Prerequisites, the full-capability procedure, and degraded start modes are in
[docs/running.md](docs/running.md). Before the first start of this
release, run `uv run speccircuit-db upgrade --backup-dir <dir>`; the API refuses to start on a
database below the migration head.

### Operational limits

Reviews are bounded by design. Defaults from `apps/api/src/speccircuit_api/config.py`:

| Setting | Default | Effect when exceeded |
|---|---:|---|
| `tool_call_budget` | 12 | The ordinary agent stops making evidence calls |
| `max_turns` | 8 | The ordinary review loop ends and takes a final turn |
| `max_tokens` | 21,000 | One ordinary model response is truncated/fails if insufficient |
| `max_blast_radius` | 100 | Impact analysis is truncated |
| `max_source_files` | 100 | Source collection stops; omitted paths are recorded with reason `limit` |
| `max_dependency_depth` | 5 (hard cap) | Local import collection stops |
| `max_behavior_candidates` | 8 | Excess behavior candidates are not analyzed |
| `max_behavior_requests` | 20 | Staged analyzer stops, including retries |
| `max_behavior_output_tokens` | 65,536 | Aggregate staged output budget is exhausted |
| `max_behavior_prompt_chars` | 120,000 | Analysis material is bounded/truncated with coverage notes |
| `verification_mode` | `shadow` | `disabled` runs no checks; `blocking` can fail Complete for allowlisted repositories only |
| `verification_deadline_seconds` | 1,800 | Remaining checks are left `not_started`; the attempt records `deadline_exceeded` |
| profile `limits` (tightened by `verification_limit_overrides`) | pilot profile: 900 s wall, 2 GiB memory, 512 PIDs, 4 MiB output | Checks end `incomplete`; output is truncated with a marker |
| `verification_evidence_view_max_bytes` | 65,536 | Raw evidence views are truncated with `truncated: true` |
| Transaction size | 200 commands | Larger transactions are refused |
| Publication payload | 60,000 chars (GitHub), 30,000 (Bitbucket comment), 1,900 (Bitbucket report details) | Payloads are truncated with an explicit marker |

A review that appears to "miss" something is frequently hitting one of these bounds. The
coverage summary in the run and in published reports says what was omitted and why.

## Getting help

**First, always:** reproduce in deterministic demo mode (`SPECCIRCUIT_DEMO_MODE=true`). It
exercises the full slice with no credentials and no network calls.

| Problem | Go to |
|---|---|
| Service will not start (including "database schema ... run `speccircuit-db upgrade`") | [Migration runbook](docs/migration-runbook.md) and [Troubleshooting](docs/troubleshooting.md#service-will-not-start) |
| Health OK but review unavailable | [Troubleshooting](docs/troubleshooting.md#health-is-ok-but-review-is-unavailable) |
| Run stuck, paused, or inconsistent | [Troubleshooting](docs/troubleshooting.md#a-run-is-stuck-or-inconsistent) |
| A specific workflow step failed | [Troubleshooting](docs/troubleshooting.md#a-workflow-step-failed) |
| Persistent history, promotion, reconciliation, publication | [Architecture: persistent program](docs/architecture.md#persistent-program) |
| Inspecting the database | [Troubleshooting: inspecting the database](docs/troubleshooting.md#inspecting-the-database) |
| Verification refuses to start, checks denied, gates inconclusive | [Troubleshooting: verification](docs/troubleshooting.md#verification) and [`containers/verification/README.md`](containers/verification/README.md) |
| Configuration reference | `.env.example` and [Configuring providers and reviews](docs/configuration.md) |
| Data/security boundary | [Security and data handling](docs/security.md) |
| **Suspected vulnerability** | **[`SECURITY.md`](SECURITY.md) — never a public issue** |

### When reporting a problem

Report bugs as [GitHub Issues](https://github.com/SpecCircuit/speccircuit/issues) and ask
questions in [GitHub Discussions](https://github.com/SpecCircuit/speccircuit/discussions).
Include: the release tag or commit SHA, whether it reproduces in demo mode, the run ID or
project/behavior IDs, the ordered event types, the failed step if any, the relevant text
projection (`speccircuit-program history … ` output is safe to share), and observed versus
expected behavior.

Do **not** include source code, diffs, prompts, model output, credentials, provider
response bodies, or raw database files ([`SECURITY.md`](SECURITY.md)).

## Not supported

Known gaps rather than defects. The authoritative list is **Known and accepted
limitations** in [`SECURITY.md`](SECURITY.md); the operationally significant ones:

- **No API authentication or authorization.** Bind to a private interface. Operator
  attribution (`SPECCIRCUIT_OPERATOR_ID`) is not access control.
- **No durable job dispatch.** Background work runs in FastAPI `BackgroundTasks`; recovery
  is at-least-once.
- **Single worker only.** Duplicate detection and program-write serialization are
  same-process.
- **Backup and restore cover the database only.** The Markdown vault and verification
  artifact roots are not included.
- **Deletion is offline and logical.** `speccircuit-delete-run RUN_ID` and
  `speccircuit-delete-project PROJECT_ID` require the API to be stopped; provider-side comments,
  checks, and reports are listed for manual cleanup, never deleted by the product. Cleanup
  is not secure erasure.
- **Migrations are offline and forward-only**; rollback is restore from the pre-upgrade
  backup.
- **The n8n adapter is a non-functional stub.**
- **Verification is evidence, not acceptance.** `requirements_satisfied` never means the
  change is correct, defect-free, or merge-safe.
- **The committed image lock is an unpinned placeholder** until an operator builds, scans,
  and pins the sandbox image.

## Reporting a security issue

Do not use public issues. See [`SECURITY.md`](SECURITY.md) for the private reporting path.
