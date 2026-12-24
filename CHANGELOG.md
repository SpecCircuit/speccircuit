# Changelog

All notable changes to SpecCircuit are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## Versioning policy

Until 1.0, versions are `0.y.z`:

- `0.y.0` may change schemas, configuration, APIs, persisted data, or upgrade steps
  incompatibly; its notes say what to do;
- `0.y.z` patch releases contain compatible fixes only;
- every workspace Python package and `apps/web` share one version;
- `main` is the only supported line; there are no backports.

Every release can be upgraded from the previous one in place with `speccircuit-db upgrade`,
which takes a verified backup first; rollback is restoring that backup (see the
[migration runbook](docs/migration-runbook.md)).

## [Unreleased]

### Added

- The reviewer is asked to write replacement code the way the repository already writes
  it: to search for the form it is about to propose, model the suggestion on an existing
  line, and mark that line as a `precedent` citation, which the run page points out. For
  a form the repository does not use yet, it is asked to look for a rule on it in the
  lint and formatter configuration.
- A suggested change that quotes code and cites no precedent found in the reviewed
  revision is reported with a note under "Not verified".
- The refutation round re-tests each suggested change against the forms the repository
  already uses.
- An `access_gating` lens for changes to who may see or do something in the product. It
  is selected when a changed source file adds a privilege selector, a role comparison, or
  a permission object or decorator, and asks which users gain or lose access, what the
  check returns when the privilege is absent, whether every entry point applies the same
  rule, and what a control hidden from readers used to show them.
- An `untested_behavior` lens, selected when a changed source file adds a decision (a
  conditional, a boolean or nullish choice, a case, an error path) or an access check.
  The reviewer names the test that would fail if each changed behavior broke and reports
  the behaviors with none as one `missing_tests` finding. With the lens, the review
  prompt lists the test files named after each scoped source, changed or not.
- The refutation round names the changed tests the reviewer has not opened.
- `speccircuit-eval label --fix correct|wrong` records whether an accepted finding's
  suggested change works as written, and `score` reports a correct-fix rate with its
  coverage.

### Changed

- Every recorded citation has a `precedent` field, `false` unless the reviewer marked it.
- Case files written by `speccircuit-eval` record `suggests_change` and `fix` for each
  finding; cases written before this still load.

### Security

- The web UI builds and serves with Vite 6.4.6, which fixes a critical remote code
  execution flaw in network-exposed development servers (GHSA-p4f5-76q4-ffq7).

## [0.0.1]

First public version.

### Added

- Pull-request review for GitHub, GitHub Enterprise Server, and Bitbucket Data
  Center/Server, and review of local Git branches, using Azure / Microsoft Foundry Claude
  deployments.
- A nine-step review flow recorded in an append-only, content-hashed SQLite event log:
  revision snapshots with coverage records, blast radius with a human-attention pause,
  behavior comparison of the code before and after the change, tool-using code review with
  specialist lenses and review profiles, verification, reconciliation, and publication.
- Optional sandboxed verification of review claims in rootless Podman, with separate check,
  claim-support, gate, and human-decision records and `disabled`, `shadow`, and `blocking`
  modes.
- Persistent project behavior history: promotion, corrective edits in a DRAKON-style
  diagram editor, the `speccircuit-program` CLI, or the API, reconciliation of later reviews,
  and comparisons.
- Optional publication of behavior comparisons to pull requests through a GitHub App or a
  Bitbucket publish token.
- A React web UI, a deterministic demo mode that needs no credentials, and the
  `speccircuit-db` migration, backup, and restore tool.
