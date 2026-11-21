# SpecCircuit

SpecCircuit is a self-hosted **verifiable AI delivery orchestrator**. It runs AI agents
through a fixed, recorded workflow, so that what an agent did, what it claimed, what
evidence backs each claim, and what a person decided can all be read back afterwards.

Its first implemented workflow is **agentic pull-request review**: paste a pull request
URL and SpecCircuit models how the change alters the code's behavior, reviews it with a
tool-using model, can check the review's claims by running tests in a sandbox, and
records every step in an append-only event log.

## The problem

AI agents now write and review code faster than people can check their work. Their output
is persuasive text: a finding or a summary reads the same whether it is right or wrong,
the reasoning behind it is gone when the session ends, and nothing connects one change to
what the system is supposed to do. Teams are left to either trust the agent or redo the
work by hand.

## The end goal

A delivery loop in which agents plan, write, review, and verify changes against a
persistent, human-owned description of the system's behavior, with three properties:

- **Every step is on the record.** Agent actions, model calls, costs, and human decisions
  are events in a tamper-evident log, not chat history.
- **Claims carry evidence.** A claim about the code is tied to a check that actually ran,
  or is marked as unsupported. No result is reported as passed without having run.
- **People stay in charge of intent.** What the system *should* do changes only through
  explicit, attributed human actions; agents propose, they do not rewrite the record.

## Where it is today

SpecCircuit is an early (`0.0.x`) open-source release for one operator on their own
machine or private network. Review is the working vertical; code writing, authentication,
and multi-user operation are planned, not implemented.

What works now:

- **PR review** for GitHub, GitHub Enterprise Server, and Bitbucket Data Center/Server,
  and review of local Git branches, using Claude deployments on Azure / Microsoft Foundry.
- **Behavior comparison**: a model of the code's behavior before and after the change,
  with a deterministic diff and diagrams, alongside ordinary review findings.
- **Human attention**: a change with a large blast radius pauses for a person to resume,
  adjust, or abort.
- **Sandboxed verification** (optional): findings become typed checks that run in a
  rootless Podman container with no network and no credentials.
- **Persistent behavior history**: accepted and intended behavior per project, promoted
  and edited only by a person, and compared against each new review.
- **A web UI, REST/WebSocket API, and CLIs** over the same records, plus a deterministic
  demo that needs no credentials.

The full capability list, and what has not been evidenced yet, is in
[Project status and capabilities](docs/status.md).

## What makes it different

- **An audit log instead of a transcript.** Every run can be replayed from
  content-hashed events to show its control flow, findings, attention decisions, and
  cost.
- **Behavior, not only diffs.** Reviews show what a change does to behavior, and that
  result can become project history that later changes are compared against.
- **Evidence kept apart from judgement.** Check results, claim support, protected gates,
  and human decisions are four separate records that are never merged into one verdict.
- **Honest about its limits.** Missing prerequisites and unrun checks are reported as
  such. Verification records are executable evidence and scoped machine gates; they never
  attest semantic truth, conformance, or merge safety.
- **Yours to run.** Self-hosted, one process and one SQLite file, read-only VCS
  credentials by default, Apache-2.0.

## Requirements

- [`uv`](https://docs.astral.sh/uv/) (installs Python 3.12 from `.python-version`)
- Git 2.39+
- Node.js 20+ and pnpm 10, for the web UI only

Reviewing real pull requests also needs an Azure / Microsoft Foundry Claude deployment and
a read-only GitHub or Bitbucket token. Sandboxed verification also needs rootless Podman.
The demo needs neither. [Running SpecCircuit](docs/running.md#prerequisites) lists what
each prerequisite unlocks and how to run without it.

## Install

From the repository root:

```bash
uv sync --frozen
pnpm --dir apps/web install --frozen-lockfile
cp .env.example .env
uv run speccircuit-db upgrade --backup-dir ./.speccircuit/db-backups
```

Re-run these, with the API stopped, after every checkout upgrade: the API refuses to
start on a database that is not at the current schema
([migration runbook](docs/migration-runbook.md)).

## Run the demo

The demo runs the whole flow on built-in fixtures, with no credentials or network calls.

```bash
# Terminal 1: API on http://localhost:8000
SPECCIRCUIT_DEMO_MODE=true SPECCIRCUIT_ALLOWED_PR_HOSTS='["demo.local"]' \
  uv run uvicorn speccircuit_api.main:app --reload

# Terminal 2: UI on http://localhost:5173
pnpm --dir apps/web dev
```

Open <http://localhost:5173> and submit:

```text
https://demo.local/projects/DEMO/repos/sample/pull-requests/1
```

The run completes, streams its event timeline, shows one finding, and reports token cost.

## Review real pull requests

1. In `.env`, set the Foundry values and one VCS provider. For GitHub:

   ```bash
   SPECCIRCUIT_AZURE_FOUNDRY_BASE_URL=https://<resource>.services.ai.azure.com/anthropic
   SPECCIRCUIT_AZURE_FOUNDRY_API_KEY=<key>
   SPECCIRCUIT_LLM_MODEL=<deployment-id>
   SPECCIRCUIT_VCS_PROVIDER=github
   SPECCIRCUIT_GITHUB_TOKEN=<token with read-only Contents and Pull requests>
   ```

   Keep `SPECCIRCUIT_DEMO_MODE=false` and `SPECCIRCUIT_VERIFICATION_MODE=disabled` (the
   `.env.example` values) until you have built a
   [verification sandbox](docs/running.md#sandboxed-verification).

2. Start the same two servers from a fresh shell, without the demo variables. A value
   exported in your shell overrides `.env`.

   ```bash
   uv run uvicorn speccircuit_api.main:app --reload   # terminal 1
   pnpm --dir apps/web dev                            # terminal 2
   ```

3. Check readiness, then paste a pull request URL at <http://localhost:5173>:

   ```bash
   curl -s localhost:8000/api/health | jq '{demo_mode, review_ready, unavailability_reason}'
   ```

   `review_ready: false` comes with the missing setting in `unavailability_reason`. It
   checks that settings are present; credentials are first exercised by a run.

Bitbucket, GitHub Enterprise Server, Azure CLI authentication, model tiers, and local
branch review (`speccircuit-review-local`) are covered in
[Configuring providers and reviews](docs/configuration.md). If something does not start,
see [Troubleshooting](docs/troubleshooting.md).

## Documentation

| Document | Contents |
|---|---|
| [Running SpecCircuit](docs/running.md) | prerequisites, sandboxed verification, running with something missing, startup failure codes |
| [Configuring providers and reviews](docs/configuration.md) | VCS providers, Foundry authentication, model routing, review profiles, measuring review quality |
| [Operating SpecCircuit](docs/operations.md) | prompt read-back, deleting runs and projects, persistent project history, publication |
| [Database migration runbook](docs/migration-runbook.md) | creating, upgrading, backing up, and restoring the database |
| [Troubleshooting](docs/troubleshooting.md) | startup failures, unavailable review, stuck runs, failed steps |
| [Architecture](docs/architecture.md) | components, the review flow, verification, limits |
| [Security and data handling](docs/security.md) | credentials, what is stored, retention and deletion |
| [Development](docs/development.md) | repository layout, checks, releasing |
| [Project status and capabilities](docs/status.md) | what is implemented, planned, and not yet evidenced |

## Support and license

Questions go to
[GitHub Discussions](https://github.com/SpecCircuit/speccircuit/discussions) and bugs to
[GitHub Issues](https://github.com/SpecCircuit/speccircuit/issues); see
[SUPPORT.md](SUPPORT.md), [CONTRIBUTING.md](CONTRIBUTING.md), and, for vulnerabilities,
[SECURITY.md](SECURITY.md). Interfaces and stored data may change between minor versions
([versioning policy](CHANGELOG.md#versioning-policy)).

SpecCircuit is by Anton Nikiforov and licensed under [Apache-2.0](LICENSE). The name and
logo are covered by the [trademark policy](TRADEMARKS.md).
