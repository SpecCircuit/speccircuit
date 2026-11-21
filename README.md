# SpecCircuit

A **verifiable AI delivery orchestrator** whose first implemented vertical is
agentic pull-request review. The event log is the canonical audit/control-flow
spine: it rebuilds run, finding, attention, and cost projections, while sensitive
or large source, graph, artifact, cache, and knowledge state remains in explicit
side stores. This is audit/control-flow replay, not exact execution replay; see the
[architecture](docs/architecture.md) for the boundary.

Documentation is in [`docs/`](docs/README.md): running SpecCircuit, the database
migration runbook, troubleshooting, architecture, security and data handling, and
development.

## Status

SpecCircuit is an early-stage (`0.0.x`) open-source project for self-hosting: one operator
runs it on their own machine or private network. It is not a hosted service. Interfaces,
configuration, and stored data may change between minor versions (see the
[versioning policy](CHANGELOG.md#versioning-policy)). Nothing in it attests semantic truth,
conformance, or merge safety. Questions go to
[GitHub Discussions](https://github.com/SpecCircuit/speccircuit/discussions) and bugs to
[GitHub Issues](https://github.com/SpecCircuit/speccircuit/issues); see [SUPPORT.md](SUPPORT.md).

SpecCircuit currently provides:

- append-only, content-hashed SQLite events with validated timeline replay;
- replayable run, pipeline, finding, attention, and cost projections;
- typed ports plus Bitbucket, GitHub, Foundry, and markdown knowledge adapters;
- JavaScript/JSX/Python/TypeScript/TSX source collection, bounded dependency graph/blast radius, and snapshot tools;
- versioned behavior models/commands, deterministic semantic diffs/text projections, hash-verified comparisons, and an HTML/CSS diagram renderer;
- budgeted agent loop and staged behavior analyzer with provider prompt caching and an optional local response cache;
- nine-step event-backed SpecCircuit flow (`pr-review-speccircuit-v3`) with persisted admission, interruption, recovery, pause, and retry state; step 6 is the behavior-evidence and protected-gate verification stage, steps 7–8 reconcile against persistent project history and optionally publish;
- verification kernel (`packages/verification`): immutable head-revision materialization, installed protected check templates and policy, deterministic claim-support assessment and scoped gate decisions, insert-once hash-verified records with one active gate selection per scope, a rootless Podman execution adapter, strict JUnit/JSON evidence normalizers, verification overlays on the DRAKON surface, and a deterministic `drakon_verification_text_v1` projection;
- pause/resume/adjust/abort attention path and configurable token-cost attribution;
- centralized SQLite connection policy across all owned stores;
- FastAPI REST/WebSocket API, React UI, deterministic demo, CI, and an opt-in real-provider acceptance command;
- persistent semantic program (`packages/program`): projects and repository attachments, immutable project behavior revisions with `current`/`desired` pointers, explicit actor-attributed promotion that pins verification evidence, identity-seeded analysis, deterministic reconciliation whose heuristic candidates stay ambiguous until a human resolves them, and product-computed three-way comparisons;
- corrective editing through one typed command-transaction contract shared by the DRAKON editor, the API, and the `speccircuit-program` CLI, with deterministic text projections and digest parity across all three;
- provider publication of an informational behavior comparison (GitHub check run + PR comment, Bitbucket Data Center Code Insights + PR comment) and a scoped protected-requirements status, only behind a separate publish grant and per-attachment enablement;
- hand-written schema migrations with verified backups (`speccircuit-db`), and offline project deletion (`speccircuit-delete-project`).

A designated real provider/Foundry run remains an open gate; the repeatable,
sanitized command for it is implemented. Reviews read through either the
Bitbucket Data Center or the GitHub adapter behind one `VcsProvider` contract and one
provider contract suite. Code writing, authentication, hosted tenancy, remote
execution, and ephemeral VM workers are planned rather than implemented; publishing
review findings is not offered.

Verification records are executable evidence, claim-support assessments, and
scoped protected machine gates. They never attest semantic truth, behavior
conformance, defect absence, mergeability, or human acceptance. Rollout defaults to
`shadow` (recorded, no gate effect); `blocking` needs an explicit repository
allowlist and named protected requirements. Checks execute only inside rootless
Podman containers built from a digest-pinned image (local internal isolation, not
cross-tenant protection); the committed image lock is an unpinned placeholder, so
`shadow`/`blocking` refuse to start until an operator pins an image
([`containers/verification/README.md`](containers/verification/README.md)).
GitHub revisions are materialized through the immutable tarball endpoint. No CI
rootless sandbox run, live provider evidence, or live shadow-mode evidence has been
recorded yet.

## Layout

```
packages/core/                 platform core (event log, ports, runtime, flow, policy, cost, graph, execution contracts)
packages/verification/         verification kernel (claims, protected planning, evidence, assessment, gates, overlays)
packages/adapters/             port adapters (Foundry LLM, Bitbucket + GitHub VCS, markdown KnowledgeStore, rootless Podman, evidence normalizers, verification store; stubs)
packages/verticals/pr-review/  Vertical #1: flow def + skills + bindings + verification stage
containers/verification/       Containerfile, image lock, and build/pin/SBOM/rollback process for the sandbox image
apps/api/                      FastAPI: REST + WebSocket over the core
apps/web/                      React + Vite control plane
knowledge/                     local markdown knowledge root; generated notes are not automatically committed
docs/                          requirements + plans + diagrams
```

## Prerequisites

- [`uv`](https://docs.astral.sh/uv/) (Python toolchain; manages Python 3.12 per `.python-version`)
- Node.js 20+ and pnpm 10
- For sandboxed verification (step 6): rootless Podman and a digest-pinned verification
  image; without them the API refuses to start in the default `shadow` mode unless you
  choose a degraded mode.

[docs/running.md](docs/running.md) is the complete prerequisite matrix:
what each prerequisite unlocks, the full-capability procedure, every supported way to run
with prerequisites missing (and exactly which steps or UI become disabled), and the
startup failure codes.

## Running SpecCircuit

This is the shortest route from a fresh clone to a running instance. Each step links to
the section with the full detail.

### 1. Install dependencies

From the repository root:

```bash
uv sync --frozen
pnpm --dir apps/web install --frozen-lockfile
```

The web app's UI library, [`@mildford/ui`](https://www.npmjs.com/package/@mildford/ui)
([source](https://github.com/MildfordHQ/mildford-ui)), comes from npm. Skip the `pnpm` line if you only need the API and CLIs (headless mode).
Re-run both after switching commits. To develop against a local `mildford-ui` checkout,
see [the development guide](docs/development.md#working-against-a-local-mildford-ui).

### 2. Configure

```bash
cp .env.example .env
```

Every setting is prefixed `SPECCIRCUIT_` and documented inline in `.env.example`. Values
exported in your shell override `.env`, so a variable set for an earlier session
(for example `SPECCIRCUIT_DEMO_MODE=true`) silently wins over the file. Check with
`env | grep SPECCIRCUIT_` before starting.

### 3. Create the database

With the API stopped, run this once and again after every checkout upgrade:

```bash
uv run speccircuit-db upgrade --backup-dir ./.speccircuit/db-backups
```

The API refuses to start on a database that is not at the migration head; see
[Install and upgrade boundary](#install-and-upgrade-boundary).

### 4. Pick a mode and start the API

| Goal | Environment to add | Details |
|---|---|---|
| Try it with no credentials or network | `SPECCIRCUIT_DEMO_MODE=true SPECCIRCUIT_ALLOWED_PR_HOSTS='["demo.local"]'` | [First run: deterministic demo](#first-run-deterministic-demo) |
| Review real PRs, no verification sandbox yet | Foundry + VCS values in `.env`, plus `SPECCIRCUIT_VERIFICATION_MODE=disabled` | [Real VCS + Foundry run](#real-vcs--foundry-run) |
| Review real PRs with sandboxed verification | Foundry + VCS values, rootless Podman, a pinned image and operator profile | [Sandboxed verification](docs/running.md#sandboxed-verification) |
| Review local Git branches | `SPECCIRCUIT_ALLOWED_LOCAL_REPOSITORY_ROOTS` plus Foundry values | [Real VCS + Foundry run](#real-vcs--foundry-run) (`speccircuit-review-local`) |

Outside demo mode, verification defaults to `shadow`, and `shadow` refuses to start
until rootless Podman and a digest-pinned image are in place. Set
`SPECCIRCUIT_VERIFICATION_MODE=disabled` for a first real run; you can switch to `shadow`
later without losing data. `.env.example` sets `disabled`, because the sandbox needs to
be built first (see [sandboxed verification](docs/running.md#sandboxed-verification)).

```bash
# Terminal 1: API on http://localhost:8000
uv run uvicorn speccircuit_api.main:app --reload
```

### 5. Start the UI

```bash
# Terminal 2: UI on http://localhost:5173; proxies /api (HTTP and WebSocket) to :8000
pnpm --dir apps/web dev
```

Open <http://localhost:5173> and paste a pull request URL.

### 6. Check that it is ready

```bash
curl -s localhost:8000/api/health | jq '{demo_mode, review_ready, local_review_ready,
  unavailability_reason, pr_host_allowlist, verification: .verification | {mode, sandbox_ready}}'
```

- `review_ready: false` means a Foundry value, VCS value, or PR-host allowlist entry is
  missing. `unavailability_reason` names which one. The check covers presence only;
  credentials are first exercised by a run.
- `demo_mode` must match what you intended (see the troubleshooting list below).
- `verification.sandbox_ready: false` is expected in `disabled` mode and in demo mode.

### Troubleshooting

- **The API exits at startup with `verification preflight failed: …`**: there is no
  sandbox. Set `SPECCIRCUIT_VERIFICATION_MODE=disabled`, or provision one; see the
  [startup failure codes](docs/running.md#startup-failure-codes).
- **The API exits with `SchemaBehindHeadError`**: stop it and run `uv run speccircuit-db
  upgrade --backup-dir ./.speccircuit/db-backups`.
- **A real PR fails within a second at step 1 with a bare `ValueError` and zero cost**:
  the API is still in demo mode, whose fixture VCS knows only the demo URL. This
  happens when it was started with `SPECCIRCUIT_DEMO_MODE=true` on the command line, because
  that overrides `.env` and survives `--reload`. Confirm with `"demo_mode": true` in
  `/api/health`, restart from a shell without the variable, then retry the run.
- **Every PR submission is refused**: the PR host is not admitted. Set
  `SPECCIRCUIT_ALLOWED_PR_HOSTS`, or set the selected provider's token so its host is derived.
  `/api/health` shows the effective hosts under `pr_host_allowlist`.
- **The review step fails with `forced final LLM response was not valid review JSON`**:
  raise `SPECCIRCUIT_MAX_TOKENS`, since reasoning and the answer share that limit.

To stop, press Ctrl+C in both terminals. Stop the API before you run `speccircuit-db`,
`speccircuit-delete-run`, or `speccircuit-delete-project`.

## Install and upgrade boundary

Fresh installs use the lockfiles exactly as shown below. The database schema is owned by
hand-written Alembic migrations: stores never create tables, and the API refuses to start
on a database that is not exactly at the migration head (it never upgrades on its own).
Create or upgrade the database with the service stopped:

```bash
uv run speccircuit-db status
uv run speccircuit-db upgrade --backup-dir ./.speccircuit/db-backups
uv run speccircuit-db verify
```

`upgrade` takes a verified online backup first (SHA-256 sidecar), stamps an existing
pre-migration database only when its schema fingerprint equals the frozen `0001` baseline, and
refuses any other shape. Rollback is `speccircuit-db restore <backup>`; there are no downgrade
scripts. This is the supported upgrade path from this release onward; the
[migration runbook](docs/migration-runbook.md) covers verification, restore,
forward recovery, and what is unsupported. Re-run `uv sync --frozen` and
`pnpm --dir apps/web install --frozen-lockfile` when changing commits;
`uv lock --check` does not migrate SQLite or the markdown vault. See
[CHANGELOG.md](CHANGELOG.md) for the versioning decision and [SUPPORT.md](SUPPORT.md) for
the no-support/no-SLO boundary.

## First run: deterministic demo

The demo exercises the complete slice without external credentials or network
calls.

```bash
uv sync --frozen
pnpm --dir apps/web install --frozen-lockfile

# Create the database (once, and after every upgrade of the checkout)
uv run speccircuit-db upgrade --backup-dir ./.speccircuit/db-backups

# Terminal 1: API + deterministic VCS/LLM fixtures
SPECCIRCUIT_DEMO_MODE=true \
SPECCIRCUIT_ALLOWED_PR_HOSTS='["demo.local"]' \
uv run uvicorn speccircuit_api.main:app --reload

# Terminal 2: UI; proxies HTTP and WebSocket /api traffic to port 8000
pnpm --dir apps/web dev
```

Open <http://localhost:5173> and submit:

```text
https://demo.local/projects/DEMO/repos/sample/pull-requests/1
```

The run should complete all seven displayed steps, stream its event timeline,
show one deterministic finding, and report token cost. In demo mode Verification
completes with explicit non-pass evidence (`policy_denied`: the demo repository
is on no approved profile, and no sandbox executes), visible at
`/api/runs/<run-id>/verification`. Submitting the same pull request again returns the
earlier run while the pull request's head is still the one it reviewed; after a push it
starts a new run, with the local response cache on. `Force re-analyze` creates a fresh run
of the same head and bypasses the local LLM-response cache; provider-side prompt caching
remains enabled where supported.

Health endpoints: <http://localhost:8000/health> and
<http://localhost:5173/api/health>.

### Exercise human attention

Restart the API with a zero blast-radius threshold and an isolated demo database:

```bash
SPECCIRCUIT_DATABASE_URL=sqlite:///./speccircuit-attention-demo.db \
uv run speccircuit-db upgrade --backup-dir ./.speccircuit/db-backups

SPECCIRCUIT_DEMO_MODE=true \
SPECCIRCUIT_ALLOWED_PR_HOSTS='["demo.local"]' \
SPECCIRCUIT_DATABASE_URL=sqlite:///./speccircuit-attention-demo.db \
SPECCIRCUIT_MAX_BLAST_RADIUS=0 \
uv run uvicorn speccircuit_api.main:app --reload
```

Submit the demo URL, open **Attention**, then test Resume, Resume with adjustment,
or Abort. Each path needs a fresh forced run because the first decision resolves that
run's attention request; every accepted decision is persisted as an event.

## Real VCS + Foundry run

Copy `.env.example` to `.env`, choose a VCS provider, provide its values along with
the Foundry ones, leave `SPECCIRCUIT_DEMO_MODE=false`, and start the same two development
servers for a manual acceptance run. The API health payload reports
`review_ready: false` until the provider configuration and PR-host allowlist exist;
this checks presence only, not credentials, network access, Azure login, or provider health. Set token
pricing to the current deployment rates if cost estimates are required; zero is the
safe default when the provider does not report cost.

`SPECCIRCUIT_VCS_PROVIDER` selects the adapter and defaults to `bitbucket`. Only the
selected provider's settings are read. `SPECCIRCUIT_ALLOWED_PR_HOSTS` is a JSON array of
exact hostnames (no scheme, port, or wildcard) enforced before API admission and by
the acceptance CLI. It is optional: when it is `[]`, admission falls back to the web host
of the selected provider's base URL, but only once that provider also has a token (so the
public `https://github.com` default alone never opens admission) and never in demo mode,
which still needs `["demo.local"]`. A non-empty list always wins; use it to narrow
admission. `/api/health` reports the effective hosts and whether they are `explicit`,
`derived`, or `none`.

- **Bitbucket Server / Data Center** — set `SPECCIRCUIT_BITBUCKET_BASE_URL` to the Stash
  origin and `SPECCIRCUIT_BITBUCKET_TOKEN` to a token that may read PR metadata, diffs,
  changes, the repository file list, and raw source at a revision. Pull request URLs
  look like `<base_url>/projects/PROJ/repos/repo/pull-requests/7`.

- **GitHub** — set `SPECCIRCUIT_VCS_PROVIDER=github` and `SPECCIRCUIT_GITHUB_TOKEN` to a token
  with read-only **Contents** and **Pull requests** access. `SPECCIRCUIT_GITHUB_BASE_URL`
  is the web origin pull requests are pasted from, not the API root: leave it at
  `https://github.com`, or set your GitHub Enterprise Server origin. The adapter
  derives the REST base from it (`api.github.com` for GitHub.com, `/api/v3` on the
  same host for Enterprise Server) and pins every read to that host. Pull request
  URLs must be the canonical `<base_url>/owner/repo/pull/7` form.

Local immutable TypeScript/JavaScript behavior review uses `LocalGitRepository` and
the same staged behavior analyzer/artifact store as provider reviews. Configure
`SPECCIRCUIT_ALLOWED_LOCAL_REPOSITORY_ROOTS` as a JSON array of absolute existing approved
directories (the empty default denies every path), then run:

```bash
uv run speccircuit-review-local \
  --repository-path /approved/repositories/example \
  --base-ref main \
  --head-ref feature/retry
```

The equivalent typed API is `POST /api/local-reviews` with `repositoryPath`, `baseRef`,
`headRef`, and optional `useMergeBase`/`force`; retrieve exact progress with
`GET /api/local-reviews/{runId}` and the stored result with
`GET /api/runs/{runId}/behavior-comparison`. Refs resolve once in stage 1 and later
stages read only full immutable SHAs through `merge-base`, `diff`, `ls-tree`, and
`cat-file`; no checkout occurs. `useMergeBase` defaults true. Only `.ts`, `.tsx`,
`.js`, and `.jsx` changed scope plus bounded local imports reaches analysis.
Secret-prone paths are excluded from listing/diff retrieval and rejected for direct
blob reads.

Both hosted adapters are read-only, refuse HTTP redirects, and reject a pull request
URL outside the configured origin. They report failures as a status code rather than a provider
body. The GitHub adapter fails a review rather than returning a partial file list when
a repository is large enough for GitHub to truncate its tree response, so a truncated
snapshot is never mistaken for the whole repository.

The Foundry base URL must be an absolute HTTP(S) URL with no credentials, query,
or fragment; requests go to `<base_url>/v1/messages`. Use HTTPS for any non-loopback
endpoint because the request carries credentials and source-derived model context.

`SPECCIRCUIT_LLM_MODEL` accepts either a single deployment id or a JSON routing-label map.
Use the exact deployment ids your endpoint expects (e.g. `my-claude-opus-4-8`),
not generic model names. Invalid/blank mappings fail during `Settings` construction,
before the API starts listening.

- **Single deployment** — every task uses one model:

  ```bash
  SPECCIRCUIT_LLM_MODEL=my-claude-opus-4-8
  ```

- **Tiered** — a JSON object mapping `strong` / `medium` / `light` labels to deployments.
  The PR-review agent uses the configured **`medium`** label; the client default and
  any non-review work use **`strong`**. Labels do not prove relative capability or
  cost—the operator must map and benchmark deployments. A label you omit resolves
  toward `strong` (an unset `medium` uses `strong`):

  ```bash
  SPECCIRCUIT_LLM_MODEL='{"strong":"my-claude-opus-4-8","medium":"my-claude-sonnet-5","light":"my-claude-haiku"}'
  ```

  The health payload reports both effective deployments as `llm_model` (strong) and
  `llm_model_review` (medium).

### Non-reviewable assets are excluded automatically

Step 2 (Fetch Diff) deterministically drops **added** binary-asset files
(`.svg`, `.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`, `.ico`, `.bmp`, `.avif`) from
both the changed-file list and the diff text before the review agent sees them.
This is a pure function of each file's VCS status and suffix -- no model judgement.
A *modified* asset is kept, since editing an existing image is a reviewable change.
The step event records `excluded_added_asset_count` and a per-suffix breakdown so
the exclusion is visible in the timeline.

### Review profiles

How deep a review goes, what a repository calls its translation calls, tests, and shared
code, which lenses run (including team-authored ones), and which findings are reported
can be set per team or repository in TOML profiles kept outside the reviewed repositories
(`SPECCIRCUIT_REVIEW_PROFILES_DIR`), matched to repositories by URL. A repository may add its
own `.speccircuit/review.toml`, read from the target branch. See
[docs/examples/review-profiles](docs/examples/review-profiles/README.md).

### Measuring review quality

`uv run speccircuit-eval` exports a finished run as a case, lets you label each finding
accepted, rejected, or duplicate against the defects a person found, replays the case at
the same revisions after you change a lens, profile, or model, and scores precision,
recall, duplicates, complete reports, and cost per accepted finding per cohort. See
[evaluation/review-findings](evaluation/review-findings/README.md).

### Foundry authentication modes

`SPECCIRCUIT_AZURE_FOUNDRY_AUTH_MODE` selects how the Foundry adapter authenticates.

**`api_key` (default)** — a static key sent as the `x-api-key` header. Use this
when your endpoint issues long-lived keys.

```bash
SPECCIRCUIT_AZURE_FOUNDRY_AUTH_MODE=api_key
SPECCIRCUIT_AZURE_FOUNDRY_BASE_URL=https://<resource>.services.ai.azure.com/anthropic
SPECCIRCUIT_AZURE_FOUNDRY_API_KEY=<key>
SPECCIRCUIT_LLM_MODEL=<deployment-id>
```

**`azure_cli`** — no static API key. The adapter asks its token provider for a
Microsoft Entra token per request and sends it as `Authorization: Bearer <token>`.
Run `az login` first; Azure CLI maintains credential/session material on disk. The
provider invokes `az account get-access-token` only on an in-memory cache miss, and
that cache belongs to one managed review operation rather than the whole server.
`SPECCIRCUIT_AZURE_CLI_TOKEN_TTL_SECONDS` (default 300) bounds reuse within that scope.
This is appropriate only for an approved single-user local/operator session behind
a gateway that accepts the configured audience; it is not hosted workload identity
or multi-user credential brokerage. Run the backend under a dedicated restricted OS
identity and Azure CLI profile where practical. Set `AZURE_CONFIG_DIR` in the backend
process environment—not merely `.env`—before `az login` and server startup; protect
that directory, select the intended tenant/subscription, and verify the active account
without copying account/token output into logs or tickets. The adapter itself does
not select or validate tenant, subscription, or user.

```bash
export AZURE_CONFIG_DIR=/absolute/private/speccircuit-azure-cli
az login --tenant <tenant-id>
az account set --subscription <subscription-id>
SPECCIRCUIT_AZURE_FOUNDRY_AUTH_MODE=azure_cli
SPECCIRCUIT_AZURE_FOUNDRY_BASE_URL=http://127.0.0.1:8765/claude
SPECCIRCUIT_AZURE_FOUNDRY_TOKEN_RESOURCE=https://cognitiveservices.azure.com
SPECCIRCUIT_LLM_MODEL=my-claude-opus-4-8
# SPECCIRCUIT_AZURE_CLI_PATH=az                 # override if az is not on PATH
# SPECCIRCUIT_AZURE_CLI_TOKEN_TTL_SECONDS=300   # token reuse window
```

In `azure_cli` mode `SPECCIRCUIT_AZURE_FOUNDRY_API_KEY` is neither required nor used;
`review_ready` turns true once the base URL and the selected VCS provider's values are present.

### Reading back the prompts sent to the model

The event log records only the byte count and SHA-256 of each request, so prompt text
is normally unrecoverable. To iterate on prompt quality, opt into retention:

```bash
SPECCIRCUIT_PROMPT_RETENTION_ENABLED=true
SPECCIRCUIT_PROMPT_RETENTION_TTL_SECONDS=604800
```

Each request body is then also written to the `prompt_bodies` side store under the
same hash the `data_egress` event already carries, and can be read back per run:

```bash
uv run python -m speccircuit_api.prompts_cli list <run-id>
uv run python -m speccircuit_api.prompts_cli show <run-id> --index 3   # --raw for wire JSON
uv run python -m speccircuit_api.prompts_cli purge <run-id>
```

Retention is off by default because those bodies contain the diffs and imported source
the event log deliberately excludes. Bodies expire on their own and can be purged at
any time; events are untouched either way, so replay never depends on them.

### Whole-run deletion

With the API and background work stopped, a trusted operator can irreversibly delete one
complete run, including attributable SQLite rows and matching Markdown note metadata:

`uv run speccircuit-delete-run <run-id>`

There is no partial mode or REST endpoint. The command preserves the global projection
checkpoint and live shared response-cache entries, while sweeping expired cache rows.
See [the retention contract](docs/security.md#retention-and-deletion) for residual-data limits.

### Persistent program

Program writes are off by default. Enable them by naming the local operator that every
human write is attributed to (attribution on a single-operator install, not
authentication):

```bash
export SPECCIRCUIT_OPERATOR_ID=operator.alice
export SPECCIRCUIT_PROGRAM_WRITES_ENABLED=true
uv run speccircuit-program project create --name Payments --id prj_pay
uv run speccircuit-program project attach prj_pay --provider-kind github \
  --host github.com --repository-key acme/payments --id att_pay
uv run speccircuit-program promote prj_pay --attachment att_pay --run <run-id> \
  --content-sha <comparison-content-sha> --item <comparison-item-id>
uv run speccircuit-program history prj_pay <behavior-id>
```

Every operation is also available over `/api/projects/...` and, for corrections, in the
DRAKON editor; see [Architecture: persistent program](docs/architecture.md#persistent-program).
Publication additionally needs `SPECCIRCUIT_PUBLICATION_ENABLED=true`, a publish credential
(`SPECCIRCUIT_GITHUB_APP_ID` + `SPECCIRCUIT_GITHUB_APP_PRIVATE_KEY_PATH`, or
`SPECCIRCUIT_BITBUCKET_PUBLISH_TOKEN`, separate from the read token), and per-attachment
enablement; preview first with `speccircuit-program publish ... --dry-run`. To roll back, turn
both switches off: history stays readable and analysis continues.

With the API stopped, `uv run speccircuit-delete-project <project-id>` irreversibly removes one
project's history and lists provider-side comments and checks for manual cleanup.

## Verification

```bash
uv lock --check
uv run ruff check .
uv run pytest --strict-config --strict-markers
pnpm --dir apps/web lint
pnpm --dir apps/web test
pnpm --dir apps/web build
pnpm --dir apps/web audit --audit-level=high
# Browser tests of the project and behavior pages (once: pnpm --dir apps/web exec playwright install chromium)
pnpm --dir apps/web e2e
```

CI additionally generates a CycloneDX SBOM with Syft and fails on Trivy
HIGH/CRITICAL dependency or configuration findings. See [CONTRIBUTING.md](CONTRIBUTING.md).

The headline replay/invariant acceptance test can be run alone:

```bash
uv run pytest tests/test_transparency.py tests/test_api.py -v
```

Verification test groups (contracts/kernel, storage/formats, workflow/API, headless
acceptance):

```bash
uv run pytest tests/test_verification_contract.py tests/test_verification_policy.py \
  tests/test_verification_drakon.py tests/test_verification_store.py \
  tests/test_evidence_adapters.py tests/test_revision_artifact.py \
  tests/test_pr_step_6.py tests/test_api_verification.py -v
```

The rootless sandbox gate (`tests/test_podman_executor.py`, `tests/test_sandbox_adversarial.py`)
skips on hosts without rootless Podman and a pinned image; the mandatory CI `sandbox` job
runs it with `VERIFICATION_REQUIRE_PODMAN=1`, where a skip is a failure. A skip is never
sandbox evidence.

For an approved real-provider success-path check, use the opt-in command; it refuses
CI, requires explicit confirmation, disables the response cache, uses disposable
SQLite/knowledge state, integrity-checks events, and verifies selected-VCS reads,
Foundry/model usage, knowledge hash, terminal status, and cost reconciliation:

```bash
uv run speccircuit-accept-real-providers \
  --confirm-live-providers \
  --pr-url 'https://<approved-bitbucket>/projects/<P>/repos/<R>/pull-requests/<id>'
```

Use `--require-priced-cost` when zero/unavailable pricing must fail acceptance. The
approved PR must change at least one `.js`, `.jsx`, `.py`, `.ts`, `.tsx` file so source
fetching is exercised. Credentials come only from the environment/approved Azure CLI profile;
never put them on the command line. Cleanup is not guaranteed secure erasure.
