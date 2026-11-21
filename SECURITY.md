# Security Policy

## Project status

SpecCircuit is an early-stage open-source project. It is a self-hosted, single-operator
deployment: it is **not** a hosted service, is not multi-tenant, and has not completed an
external security review.

There is **no bug bounty** and **no response-time commitment**. Reports are handled on a
best-effort basis by a single maintainer.

## Security contact

The security contact is **Anton Nikiforov** (repository owner), **st@olstom.com**, or GitHub
Private Vulnerability Reporting on this repository (see below). If the contact changes, this
file is updated first.

## Supported versions

Only the current `main` branch and the latest release receive fixes. There are no backports
to older releases.

| Version | Supported |
|---|---|
| `main` | Yes, best effort |
| Latest release (`0.y.z`) | Yes, best effort |
| Everything else | No |

## Reporting a vulnerability

**Preferred — GitHub Private Vulnerability Reporting.** Open the repository's
**Security** tab and choose **Report a vulnerability**. This keeps the report
private until a fix is ready and requires no email.

**Fallback — direct contact.** If you cannot use GitHub Private Vulnerability
Reporting, email **st@olstom.com** (Anton Nikiforov).

Please do **not** open a public issue, pull request, or discussion for a
suspected vulnerability.

### Before you send: do not include sensitive data

This project exists to keep source, diffs, prompts, and model output inside
approved boundaries. **A vulnerability report is an egress path like any other.**

Do **not** include in a report:

- source code, diffs, or file contents from any real repository;
- prompts sent to, or output received from, a model provider;
- API keys, tokens, Azure CLI material, or any other credential;
- raw event rows, artifacts, logs, or database files that may embed the above.

Instead, send: the affected component or file path, the code version
(commit SHA), the configuration shape with values redacted, reproduction steps
using the **deterministic demo mode** (`SPECCIRCUIT_DEMO_MODE=true`) wherever
possible, and the observed versus expected behavior. If a real-data artifact is
genuinely necessary to demonstrate the issue, say so in the report and wait for
a secure channel to be arranged — do not attach it.

If you believe a credential of yours has already been exposed, revoke it first
and report second.

## What we especially want to hear about

SpecCircuit treats the local operator and the API host as **trusted**. Pull-request code
is **never executed on the host**; it runs only inside the verification sandbox, and only
when verification is enabled. The valuable reports are therefore about
the boundaries that are supposed to hold:

- **Secret leakage** — a credential, token, or key reaching events, projections,
  logs, artifacts, URLs, UI responses, or error text. Redaction deny-lists exist
  in `packages/core/src/speccircuit_core/runtime/cache.py`,
  `packages/core/src/speccircuit_core/runtime/loop.py`,
  `packages/core/src/speccircuit_core/events/models.py`, and
  `apps/api/src/speccircuit_api/main.py`; a bypass of any of them is in scope.
- **Unexpected egress** — any network call to a destination outside the approved
  Bitbucket, GitHub/GHES, Foundry, and documented Azure CLI identity endpoints, or
  source/diff/prompt content reaching an unintended destination.
- **Pull-request URL handling** — SSRF or host-confusion via a submitted PR URL
  (`apps/api/src/speccircuit_api/validation.py`).
- **Path traversal** — escaping the configured knowledge vault root when reading
  or writing markdown notes.
- **Audit integrity** — forging, reordering, or silently altering events such
  that `replay_timeline` still validates.
- **Sanitization failures** — provider or acceptance output that discloses
  credentials, source, or raw exception text.

Persistent history and publication add these boundaries, all in scope:

- **Publication** — a comment, check run, or Code Insights report reaching a repository,
  host, or PR other than the review's own (`speccircuit_program/publication.py`); publication
  with only a read credential; a published payload containing source, diff hunks, prompts,
  model prose, raw evidence, secrets, or filesystem paths, or unescaped hostile text
  (`speccircuit_program/publication_render.py`); a duplicate or success-coloured artifact for
  partial, ambiguous, or inconclusive results; GitHub App key or installation-token
  exposure (`speccircuit_adapters/vcs/publication/`).
- **Persistent history integrity** — a stored revision, transaction, promotion,
  reconciliation, or project event altered without `IntegrityViolation`; a pointer moved
  without a human action and actor; a model, flow, check status, or gate decision promoting,
  resolving ambiguity, or moving a pointer.
- **Project boundaries** — history, evidence references, excerpts, or comparisons served
  across projects or for an attachment in `access_lost`.
- **Source excerpts** — secrets passing the excerpt redactor
  (`apps/api/src/speccircuit_api/excerpts.py`) or excerpts served for a foreign revision.
- **Migrations** — an upgrade that changes stored content digests, accepts an unknown
  schema, or a backup/restore that does not verify its digest.
- **Editor input** — a transaction carrying layout or renderer state into stored history,
  or hostile behavior text executing in the web UI.

## Known and accepted limitations

These are documented design boundaries, not vulnerabilities. Reports
that restate them will be closed with a pointer here.

- The local operator, the API host, and the local filesystem are trusted.
- The API has **no authentication or authorization**; it is expected to be bound
  to a private interface. `SPECCIRCUIT_OPERATOR_ID` attributes human writes on a
  single-operator install; it is not authentication and does not distinguish users.
- SQLite databases, artifacts, and markdown notes are stored **unencrypted at
  rest**, protected only by filesystem permissions.
- Jobs run in FastAPI `BackgroundTasks`; there is no durable job dispatch, and
  recovery is explicit at-least-once rather than exactly-once.
- `speccircuit-db backup`/`restore` cover the database only. Whole-run and whole-project
  logical deletion are offline maintenance commands; automatic supersede cleanup and secure
  erasure are not provided, and provider-side published objects are never deleted by the
  product (they are listed for manual cleanup). See
  `docs/security.md` (retention and deletion).
- Opt-in prompt retention (`SPECCIRCUIT_PROMPT_RETENTION_ENABLED=true`) deliberately
  stores diffs and imported source that the event log otherwise excludes. It is
  off by default.
- The n8n adapter is a non-functional stub, not a supported integration.
- Cleanup routines do not perform secure erasure.

## Handling process

1. **Acknowledgement** — best effort; no response-time target is promised.
2. **Triage** — reproduction against `main`, with impact assessed under the
   trust assumptions above.
3. **Fix** — developed privately; a regression test is added where practical.
4. **Disclosure** — coordinated with the reporter. Credit is given unless
   anonymity is requested.

A confirmed vulnerability is fixed on `main` and released as a patch tag through
[docs/development.md](docs/development.md#releases). Once the fix is available, it is
disclosed in a GitHub security advisory on this repository, coordinated with the reporter,
with the affected versions, the fix tag, and any operator action (for example credential
rotation or GitHub App reinstallation).

## Operator security guidance

If you are running this software, see:

- [`docs/security.md`](docs/security.md#credentials) — least-privilege
  VCS/Foundry/CI credentials and Azure CLI profile isolation.
- `README.md` — install and first run;
  [`docs/configuration.md`](docs/configuration.md) — provider configuration examples.
- `.env.example` — configuration surface. Never commit a populated `.env`; it is
  gitignored, along with `*.db` and `knowledge/review-context/`.
- Use least-privilege, read-only credentials for Bitbucket and a dedicated
  Foundry deployment. Rotate anything used during acceptance testing.
- Keep publish credentials separate from read credentials: a GitHub App key file
  (owner-only, outside the repository) or a dedicated Bitbucket publish token. Enable
  publication per repository attachment only after a shadow period with previews reviewed.
- Credential rotation and revocation steps are in
  [`docs/security.md`](docs/security.md#credentials).

## Scope

In scope: this repository's source, configuration, CI workflow, and
documentation.

Out of scope: vulnerabilities in third-party dependencies (report those upstream,
though we welcome a heads-up), the Bitbucket, GitHub, Jira, Azure, or Foundry services
themselves, and anything requiring pre-existing administrative access to the
operator's machine.
