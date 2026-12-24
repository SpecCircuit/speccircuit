# Configuring providers and reviews

Every setting is prefixed `SPECCIRCUIT_` and documented inline in
[`.env.example`](../.env.example). This page explains the settings that need more than one
line: VCS providers, PR-host admission, local review, the Foundry endpoint, model routing,
and how reviews are tuned and measured. For the prerequisite matrix and the sandbox, see
[Running SpecCircuit](running.md); for credential scopes, see
[Security](security.md#credentials).

Values exported in your shell override `.env`, so a variable set for an earlier session
(for example `SPECCIRCUIT_DEMO_MODE=true`) silently wins over the file. Check with
`env | grep SPECCIRCUIT_` before starting.

## Real VCS + Foundry run

Copy `.env.example` to `.env`, choose a VCS provider, provide its values along with
the Foundry ones, leave `SPECCIRCUIT_DEMO_MODE=false`, and start the API and the web UI
for a manual acceptance run. The API health payload reports
`review_ready: false` until the provider configuration and PR-host allowlist exist;
this checks presence only, not credentials, network access, Azure login, or provider health. Set token
pricing to the current deployment rates if cost estimates are required; zero is the
safe default when the provider does not report cost.

Outside demo mode, verification defaults to `shadow`, and `shadow` refuses to start
until rootless Podman and a digest-pinned image are in place. Set
`SPECCIRCUIT_VERIFICATION_MODE=disabled` for a first real run; you can switch to `shadow`
later without losing data. `.env.example` sets `disabled`, because the sandbox needs to
be built first (see [sandboxed verification](running.md#sandboxed-verification)).

## VCS providers and PR-host admission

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

Both hosted adapters are read-only, refuse HTTP redirects, and reject a pull request
URL outside the configured origin. They report failures as a status code rather than a provider
body. The GitHub adapter fails a review rather than returning a partial file list when
a repository is large enough for GitHub to truncate its tree response, so a truncated
snapshot is never mistaken for the whole repository.

## Local Git review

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

## Foundry endpoint and model routing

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

If the review step fails with `forced final LLM response was not valid review JSON`,
raise `SPECCIRCUIT_MAX_TOKENS`, since reasoning and the answer share that limit.

## Foundry authentication modes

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

## Non-reviewable assets are excluded automatically

Step 2 (Fetch Diff) deterministically drops **added** binary-asset files
(`.svg`, `.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`, `.ico`, `.bmp`, `.avif`) from
both the changed-file list and the diff text before the review agent sees them.
This is a pure function of each file's VCS status and suffix -- no model judgement.
A *modified* asset is kept, since editing an existing image is a reviewable change.
The step event records `excluded_added_asset_count` and a per-suffix breakdown so
the exclusion is visible in the timeline.

## Review profiles

How deep a review goes, what a repository calls its translation calls, tests, and shared
code, which lenses run (including team-authored ones), and which findings are reported
can be set per team or repository in TOML profiles kept outside the reviewed repositories
(`SPECCIRCUIT_REVIEW_PROFILES_DIR`), matched to repositories by URL. A repository may add its
own `.speccircuit/review.toml`, read from the target branch. See
[examples/review-profiles](examples/review-profiles/README.md).

## Measuring review quality

`uv run speccircuit-eval` exports a finished run as a case, lets you label each finding
accepted, rejected, or duplicate against the defects a person found and each accepted
finding's suggested change correct or wrong, replays the case at the same revisions after
you change a lens, profile, or model, and scores precision, correct fixes, recall,
duplicates, complete reports, and cost per accepted finding per cohort. See
[evaluation/review-findings](../evaluation/review-findings/README.md).
