# Running SpecCircuit

This page lists every prerequisite, what each one unlocks, how to run with everything
enabled, and the supported ways to start with something missing. Whatever is missing is
reported explicitly (in `/api/health`, step outputs, and evidence statuses); nothing is
faked as working, and no check is reported as `passed` without having run.

Every setting is documented in [`.env.example`](../.env.example). Settings come from the
process environment and from `.env` in the working directory, and the environment wins,
so a variable left exported in your shell overrides the file (check with
`env | grep SPECCIRCUIT_`). Start every command from the repository root.

## Prerequisites

| Prerequisite | Needed for | Without it |
|---|---|---|
| [`uv`](https://docs.astral.sh/uv/) (installs Python 3.12 from `.python-version`) | everything | nothing runs |
| Git 2.39+ on `PATH` | local review, revision materialization for verification | local review and local verification fail when that run starts |
| Node.js 20+ and pnpm 10 | the web UI (`apps/web`; its UI library `@mildford/ui` comes from npm) | headless operation through the API, the CLIs, and deterministic text (fully supported) |
| Azure / Microsoft Foundry Claude endpoint and credential (`SPECCIRCUIT_AZURE_FOUNDRY_*`, `SPECCIRCUIT_LLM_MODEL`) | PR and local review outside demo mode | `review_ready: false` and `local_review_ready: false`; only demo mode reviews |
| A VCS credential: `SPECCIRCUIT_BITBUCKET_*`, or `SPECCIRCUIT_VCS_PROVIDER=github` with `SPECCIRCUIT_GITHUB_*` | reviewing pull requests | `review_ready: false`; local review still works |
| `SPECCIRCUIT_ALLOWED_PR_HOSTS` (JSON array of exact hosts) | narrowing which PR hosts are accepted | the configured provider's own host is accepted once it has a token |
| `SPECCIRCUIT_ALLOWED_LOCAL_REPOSITORY_ROOTS` (absolute existing directories) | local review (`speccircuit-review-local`, `POST /api/local-reviews`) | local review is refused |
| Rootless Podman for the API user, a pinned verification image, and an operator profile approving your repositories | executing checks in the Verification step (`shadow` or `blocking` mode) | choose `SPECCIRCUIT_VERIFICATION_MODE=disabled` (below) |

`.env.example` sets `SPECCIRCUIT_VERIFICATION_MODE=disabled`, so a first install needs no
sandbox. The code default is `shadow`, which refuses to start without one.

## Quick start (no credentials)

```bash
uv sync --frozen
pnpm --dir apps/web install --frozen-lockfile
cp .env.example .env
uv run speccircuit-db upgrade --backup-dir ./.speccircuit/db-backups
SPECCIRCUIT_DEMO_MODE=true SPECCIRCUIT_ALLOWED_PR_HOSTS='["demo.local"]' \
  uv run uvicorn speccircuit_api.main:app --reload        # terminal 1
pnpm --dir apps/web dev                                    # terminal 2
```

Open <http://localhost:5173> and submit
`https://demo.local/projects/DEMO/repos/sample/pull-requests/1`. Demo mode replaces the VCS
and the model with deterministic fixtures and makes no network calls. Make it work before
configuring real providers.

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
<http://localhost:5173/api/health>. The web app's UI library,
[`@mildford/ui`](https://www.npmjs.com/package/@mildford/ui), comes from npm; skip the
`pnpm` lines if you only need the API and CLIs. Re-run both install commands after
switching commits. To stop, press Ctrl+C in both terminals.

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

## Real providers

1. In `.env`, fill the Foundry values (`SPECCIRCUIT_AZURE_FOUNDRY_BASE_URL`, the auth mode
   and its key or Azure CLI profile, `SPECCIRCUIT_LLM_MODEL` with your deployment IDs) and
   one VCS provider's values. Keep `SPECCIRCUIT_DEMO_MODE=false`. See
   [Security](security.md#credentials) for the least-privilege scopes.
2. For local review, set `SPECCIRCUIT_ALLOWED_LOCAL_REPOSITORY_ROOTS`.
3. Create or upgrade the database with the service stopped
   ([migration runbook](migration-runbook.md)), start the API and the web UI as above
   without the demo variables, and check:

   ```bash
   curl -s localhost:8000/api/health
   ```

   `review_ready`, `local_review_ready`, and `verification.sandbox_ready` each come with
   the reason when they are `false`.

Provider URLs, PR-host admission, model routing, and Foundry authentication modes are
detailed in [Configuring providers and reviews](configuration.md).

## Sandboxed verification

The Verification step can run protected checks (a repository's test suite, or a
reproduction a finding proposes) in a disposable rootless Podman container with no
network and no credentials. To enable it:

1. Install rootless Podman for the API user
   (`podman info --format '{{.Host.Security.Rootless}}'` prints `true`).
2. Create an operator directory outside the checkout, owned by the API user, mode `0700`,
   for example `mkdir -p -m 700 ~/speccircuit/verification/{protected,artifacts,workspaces}`.
3. Build the verification image with a digest-pinned base and record its digest in a
   pinned `image.lock.json` in that directory, following
   [`containers/verification/README.md`](../containers/verification/README.md); point
   `SPECCIRCUIT_VERIFICATION_IMAGE_LOCK_PATH` at it.
4. Copy an installed profile (for example
   `packages/verification/src/speccircuit_verification/profiles/pilot-python.v1.json`) and
   policy (`policies/pilot-python.v1.json`) into `protected/` as `*.profile.json` and
   `*.policy.json`, set the profile's `environment.imageDigest` to the image digest and its
   `approvedRepositories` to your repositories, point
   `SPECCIRCUIT_VERIFICATION_PROTECTED_ROOT` at `protected/`, and set
   `SPECCIRCUIT_VERIFICATION_PROFILE_ID`/`_VERSION` and `_POLICY_ID`/`_VERSION`.
5. Point `SPECCIRCUIT_VERIFICATION_ARTIFACT_ROOT` and
   `SPECCIRCUIT_VERIFICATION_WORKSPACE_ROOT` at `artifacts/` and `workspaces/`.
6. Start with `SPECCIRCUIT_VERIFICATION_MODE=shadow`: gate decisions are recorded with no
   effect. Review the evidence (`GET /api/runs/{run_id}/verification` or the Verification
   panel) before enabling blocking for named repositories:

   ```bash
   SPECCIRCUIT_VERIFICATION_MODE=blocking
   SPECCIRCUIT_VERIFICATION_BLOCKING_REPOSITORIES='["PROJECT/repo"]'
   ```

   Blocking fails the Complete step when a named protected requirement is not
   `requirements_satisfied`. That is a scoped machine gate, not a review decision and not
   a claim that a change is safe to merge. Rolling back is a restart with `shadow` or
   `disabled`; recorded evidence is kept.

GitHub and Bitbucket Data Center revisions are both materialized and verified the same way.

## Running with prerequisites missing

| You lack | Start with | What you do not get |
|---|---|---|
| Any credentials or network | `SPECCIRCUIT_DEMO_MODE=true SPECCIRCUIT_ALLOWED_PR_HOSTS='["demo.local"]'` | Real VCS and model; only the demo PR is accepted. Verification records explicit `policy_denied` evidence. |
| Rootless Podman or a pinned image | `SPECCIRCUIT_VERIFICATION_MODE=disabled` | The Verification step completes as `disabled`; nothing is recorded for it. Everything else is unchanged. |
| Rootless Podman, but you want to see verification records | `SPECCIRCUIT_VERIFICATION_REQUIRE_SANDBOX=false` (keep `shadow`) | Requests, plans, and claims are recorded but nothing executes: checks are `infrastructure_error` or `policy_denied`. Never use this where gates must be enforced. |
| An operator profile approving your repository | run as is | Every check is `policy_denied`. |
| A Foundry credential | demo mode, or accept `review_ready: false` | No review outside demo mode. |
| A VCS credential | run as is | No PR review; local review still works. |
| Node.js and pnpm | start only the API | No web UI. `/api/*`, `speccircuit-review-local --verification-text`, and `GET /api/runs/{id}/verification/text` give the same records. |

These combine: for example, no Podman and no UI is `SPECCIRCUIT_VERIFICATION_MODE=disabled`
plus the API alone.

## Startup failure codes

| Message | Meaning | Fix |
|---|---|---|
| `verification preflight failed: image_unpinned` | `image.lock.json` is the shipped placeholder | build and pin the image, or set `SPECCIRCUIT_VERIFICATION_MODE=disabled` |
| `… image_missing` | the pinned digest is not in the API user's Podman store | build the image as that user (images are never pulled) |
| `… image_digest_profile_mismatch` | the lock digest differs from the profile's `environment.imageDigest` | update the operator profile |
| `… podman_unavailable` / `podman_not_rootless` | no rootless Podman for the API user; on macOS, often an installed Podman whose machine is stopped (it does not restart after a reboot) | on macOS run `podman machine start` first; otherwise install and configure it, or disable verification |
| `… protected_resource_*` | the profile/policy root is relative, a symlink, world-writable, or malformed | fix the protected root |
| `… limit_override_exceeds_profile_*` | `SPECCIRCUIT_VERIFICATION_LIMIT_OVERRIDES` loosens a limit | overrides may only tighten limits |
| `SPECCIRCUIT_VERIFICATION_MODE=blocking requires an explicit … allowlist` | blocking without repositories | set `SPECCIRCUIT_VERIFICATION_BLOCKING_REPOSITORIES` |
| `SchemaBehindHeadError: … run speccircuit-db upgrade` | the database is missing or below the current schema | stop the API and run `uv run speccircuit-db upgrade --backup-dir …` |
| `SchemaAheadError: …` | the database was upgraded by a newer release | run that release, or restore its pre-upgrade backup |
| `UnknownSchemaError: …` | an unrecognized or hand-modified schema | see the [migration runbook](migration-runbook.md#unsupported-shapes-and-recovery) |

Demo mode never refuses on sandbox grounds, because it never executes anything.
