# Contributing

Contributions are welcome: bug reports, questions, documentation fixes, and pull requests.
SpecCircuit is maintained on a best-effort basis by a single maintainer, so replies can take a
while.

## Asking and reporting

- **Questions, ideas, and "how do I":** [GitHub Discussions](https://github.com/SpecCircuit/speccircuit/discussions).
- **Bugs and feature requests:** [GitHub Issues](https://github.com/SpecCircuit/speccircuit/issues). Include
  the version or commit SHA, whether the problem reproduces in demo mode, run or project/behavior IDs,
  the ordered event types, and the relevant text projection. Follow the content rules in
  [SUPPORT.md](SUPPORT.md#when-reporting-a-problem): never source, diffs, prompts, model
  output, provider response bodies, credentials, or database files.
- **Suspected vulnerabilities:** only through [SECURITY.md](SECURITY.md), never a public issue,
  pull request, or discussion.
- **Feedback on behavior comparisons** belongs in the product itself (the review feedback
  API and UI), where it stays bound to the exact comparison it describes.

## Pull requests

For anything larger than a small fix, open an issue or a discussion first so the approach can
be agreed before you invest time. Keep each pull request to one concern, with its tests and
documentation, and make sure the required checks below pass. Contributions are accepted under
the project's [Apache License 2.0](LICENSE): by submitting one, you agree that it is licensed
under those terms.

## Local setup

Use Python 3.12 with `uv`, Node.js 20+, and pnpm 10. Run `uv sync --frozen` and `pnpm --dir apps/web install --frozen-lockfile`; the web app installs the published `@mildford/ui` from npm. To change the UI library too, clone [MildfordHQ/mildford-ui](https://github.com/MildfordHQ/mildford-ui) beside this repository and use `pnpm --dir apps/web mildford:link` and `mildford:unlink` ([development guide](docs/development.md#working-against-a-local-mildford-ui)); CI refuses a committed link. Do not commit `.env`, databases, generated review context, credentials, source-derived evidence, or provider output.

## Required checks

Before proposing a change, run:

- `uv lock --check`
- `uv run ruff check .`
- `uv run pytest --strict-config --strict-markers`
- `pnpm --dir apps/web lint`
- `pnpm --dir apps/web test`
- `pnpm --dir apps/web build`
- `pnpm --dir apps/web audit --audit-level=high`
- `pnpm --dir apps/web e2e` when a change touches the Projects, project, or behavior pages, their API routes, or `apps/web/e2e/` (needs `pnpm --dir apps/web exec playwright install chromium` once; it starts its own demo API and web server on a scratch database)

The Python suite includes the migration, program-kernel, provider-contract, publication, parity, and banned-claims groups; CI also runs `tests/test_migrations.py` and `tests/provider_contract` as separate mandatory jobs. Live provider tests (`-m live_provider`) are operator-only and never run in CI.

CI also checks relative Markdown links, generates a CycloneDX SBOM with Syft and scans the checkout/dependencies with Trivy. The generated SBOM is a CI artifact, not a committed release artifact.

## Repository rules

- Do not change behavior merely to make a test pass.
- Do not add suppression comments such as `type: ignore`, `noqa`, or `eslint-disable`.
- Do not hide frontend warnings by stubbing `console.error`.
- Add/update tests and documentation with behavior, schema, store, egress, provider, or support-boundary changes.
- Keep evidence deterministic in normal CI; real-provider runs are separate and opt-in.
- Commit signing is optional. Do not add AI-attribution or `Co-Authored-By` trailers.

Make dependency additions and version changes through the package manager (`uv add`, `pnpm add`) and explain them in the pull request. Metadata-only `pyproject.toml` changes do not alter dependency resolution.

## Release notes and versioning

Update [CHANGELOG.md](CHANGELOG.md) under **Unreleased** for user/operator-visible changes. The versioning policy is defined there. Releases follow [docs/development.md](docs/development.md#releases); only the maintainer tags releases.
