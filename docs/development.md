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
pnpm --dir apps/web e2e         # Playwright; run `pnpm --dir apps/web exec playwright install chromium` once
```

`tests/conftest.py` isolates tests from your `SPECCIRCUIT_*` environment and `.env`. Tests
marked `podman` need rootless Podman and a pinned image and are skipped without them;
`live_provider` tests call real providers and run only when selected explicitly. CI
enforces `ruff check`, not `ruff format`, so format only the lines you change.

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
