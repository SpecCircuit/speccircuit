# Development

## Setup

```bash
uv sync --frozen
pnpm --dir apps/web install --frozen-lockfile
```

Python 3.12 (installed by `uv` from `.python-version`), Node.js 20+, and pnpm 10. Run
commands from the repository root. Make demo mode work first
([Running SpecCircuit](running.md#quick-start-no-credentials)); it needs no credentials.

Keep experiments out of your main database:

```bash
SPECCIRCUIT_DATABASE_URL=sqlite:///./speccircuit-dev.db uv run speccircuit-db upgrade --backup-dir ./.speccircuit/db-backups
SPECCIRCUIT_DEMO_MODE=true SPECCIRCUIT_DATABASE_URL=sqlite:///./speccircuit-dev.db \
  uv run uvicorn speccircuit_api.main:app --reload
```

Adding `SPECCIRCUIT_MAX_BLAST_RADIUS=0` makes the demo pause for human attention, which
exercises resume, adjust, and abort.

## Layout

| Path | Contents |
|---|---|
| `packages/core` | provider-neutral model: events, behavior models, runtime, program value types |
| `packages/verification` | the verification kernel: planning, evidence, claim assessment, gates |
| `packages/program` | persistent project history: application services and ports |
| `packages/adapters` | SQLite stores, migrations, VCS, Foundry, Podman, publication adapters |
| `packages/verticals/pr-review` | the pull-request review flow |
| `apps/api` | FastAPI app, CLIs, composition root |
| `apps/web` | React UI |
| `tests` | Python tests; `tests/support` holds fakes that implement the same ports as adapters |
| `containers/verification` | Containerfile, image lock, and build/pin/SBOM/rollback process for the sandbox image |
| `evaluation` | review-quality evaluation cases and scoring (`speccircuit-eval`) |
| `knowledge` | local markdown knowledge root; generated notes are not automatically committed |
| `docs` | operator and developer documentation |

`tests/test_architecture_dependencies.py` enforces the dependency direction described in
[Architecture](architecture.md#packages).

## Checks

Run the narrowest test first (`uv run pytest tests/test_api.py -k name`), then the full set
that CI runs:

```bash
uv lock --check
uv run ruff check .
uv run pytest --strict-config --strict-markers
pnpm --dir apps/web lint        # TypeScript type check
pnpm --dir apps/web test
pnpm --dir apps/web build
pnpm --dir apps/web audit --audit-level=high
pnpm --dir apps/web e2e         # Playwright; run `pnpm --dir apps/web exec playwright install chromium` once
```

`tests/conftest.py` isolates tests from your `SPECCIRCUIT_*` environment and `.env`. Tests
marked `podman` need rootless Podman and a pinned image and are skipped without them;
`live_provider` tests call real providers and run only when selected explicitly. CI
enforces `ruff check`, not `ruff format`, so format only the lines you change.

CI additionally generates a CycloneDX SBOM with Syft and fails on Trivy
HIGH/CRITICAL dependency or configuration findings. See
[CONTRIBUTING.md](../CONTRIBUTING.md).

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

### Real-provider acceptance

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

## Working against a local mildford-ui

The web UI uses [`@mildford/ui`](https://www.npmjs.com/package/@mildford/ui), developed in
[MildfordHQ/mildford-ui](https://github.com/MildfordHQ/mildford-ui). To change it and see the
result in SpecCircuit before a release, clone it beside this repository and build it:

```bash
git clone https://github.com/MildfordHQ/mildford-ui.git ../mildford-ui
pnpm --dir ../mildford-ui install --frozen-lockfile
pnpm --dir ../mildford-ui build
```

Then, from `apps/web`:

```bash
pnpm mildford:link                     # $MILDFORD_UI_DIR, else ../mildford-ui beside the repository
pnpm mildford:link ~/src/mildford-ui   # or name the checkout
# in the mildford-ui checkout: pnpm dev (rebuilds dist/ on every change)
pnpm mildford:unlink                   # back to the published package
```

Linking records a `pnpm.overrides` entry in `apps/web/package.json` and a `link:` entry in
`pnpm-lock.yaml`; `mildford:unlink` removes both and reinstalls, restoring the two files
exactly. Do not commit them while linked: `pnpm mildford:check`, which CI runs before
installing, fails on a linked or non-exact `@mildford/ui`. To ship a change, publish a new
`@mildford/ui` version, unlink, and set the dependency to that version.

## Changing the database schema

Schema changes are new hand-written revisions under
`packages/adapters/src/speccircuit_adapters/migrations/versions/`, appended to `REVISIONS`
with the new schema fingerprint in `FROZEN_FINGERPRINTS` (`tests/test_migrations.py` checks
both). Never edit a released revision. See the [migration runbook](migration-runbook.md).

## Releases

Versions follow the policy in [CHANGELOG.md](../CHANGELOG.md#versioning-policy); all
workspace Python packages and `apps/web` share one version.

1. Make sure CI is green on the commit to release.
2. Set the version in every `pyproject.toml` and in `apps/web/package.json`, and run
   `uv lock`.
3. Move the **Unreleased** entries in `CHANGELOG.md` under the new version and date. Upgrade
   notes always include: stop the API, `speccircuit-db upgrade --backup-dir <dir>`,
   `speccircuit-db verify`, start.
4. Tag the commit `vX.Y.Z` on `main` and publish release notes from the CHANGELOG entry.

A release must be upgradable from the previous one with `speccircuit-db upgrade`.
