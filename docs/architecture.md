# Architecture

SpecCircuit is a self-hosted modular monolith: one Python API process, one SQLite file, and
a React UI. Its first product is agentic pull-request review that compares how a change
alters behavior, records every step in an event log, and can check review claims by
running commands in a sandbox.

## Components

- **Web UI** (React, Vite): submits PRs, follows runs live, shows findings, cost, behavior
  diagrams, and verification results, takes attention decisions, and edits project history
  through a DRAKON-style diagram editor.
- **API** (FastAPI, Python 3.12): REST and WebSocket endpoints, the composition root, and the
  review flow, run in-process as background tasks. One worker; there is no durable queue.
- **SQLite**: the event log, read models, review artifacts, verification records, and
  project history, in one file whose schema is managed by migrations.
- **Verification artifact root and knowledge vault**: run evidence files and Markdown notes
  on disk.
- **Rootless Podman sandbox** (optional): disposable containers from a digest-pinned image
  with no network and no credentials, for executing checks.
- **External services**: the VCS (GitHub, GitHub Enterprise Server, or Bitbucket Data
  Center/Server; read-only unless publication is enabled) and Azure / Microsoft Foundry
  Claude deployments for model calls. Local Git repositories under approved roots can be
  reviewed without a VCS.

## Packages

```text
speccircuit-core
  ↑
speccircuit-verification
  ↑
speccircuit-program
  ↑                     ↑
speccircuit-adapters    speccircuit-pr-review
            \          /
           speccircuit-api
```

Core imports nothing internal; verification imports only core; program imports core and
verification; adapters and the PR vertical import those three (the vertical never imports
adapters); the API composes everything. `tests/test_architecture_dependencies.py` enforces
this.

## The review flow

A PR review (`pr-review-speccircuit-v3`) is nine persisted steps:

1. **Collect PR metadata.**
2. **Fetch revision snapshots** of the base and head, with a coverage record of what was
   collected or omitted and why; resolves the run's [review profile](examples/review-profiles/README.md).
3. **Blast radius** from a bounded dependency graph; a large radius pauses the run for a
   human decision (resume, adjust, or abort).
4. **Behavior comparison**: models the behavior before and after the change and computes a
   deterministic semantic diff.
5. **Code review**: a tool-using model loop over review units, with specialist lenses;
   findings may propose typed checks.
6. **Verification**: plans and runs checks, then assesses claims and gates (below).
7. **Reconciliation** of the comparison against the project's recorded history.
8. **Publication** to the pull request, only when enabled.
9. **Complete.**

A local review (`speccircuit-review-local` or `POST /api/local-reviews`) runs the same
analysis on two revisions of a local Git repository in seven steps.

Every step writes events to the append-only, content-hashed event log; the run, step,
finding, attention, and cost views are projections rebuilt from it. Replay verifies event
hashes and reconstructs control flow. It does not re-execute model calls or the sandbox,
and large bodies (sources, graphs, artifacts) live in separately hash-verified side stores.

## Persistent program

Review output can be promoted into persistent, project-level behavior history:

```text
Project → RepositoryAttachment → ProjectBehavior → BehaviorRevision (immutable, digest-verified)
```

- Each behavior has a `current` (accepted) and a `desired` (intended) pointer, moved only by
  compare-and-swap, with every move kept in history. Undo is a new change, never a rewrite.
- **Human actions only**: promotion, corrective edits (typed command transactions, from the
  API, the `speccircuit-program` CLI, or the diagram editor), pointer moves, and resolving
  ambiguity. They require `SPECCIRCUIT_PROGRAM_WRITES_ENABLED=true` and are attributed to
  `SPECCIRCUIT_OPERATOR_ID`. No model or flow step changes history.
- **Reconciliation** matches a new review's behaviors to history: exact and lineage matches
  apply automatically; renames, splits, merges, and other unclear cases stay `ambiguous`
  until a person resolves them.
- **Comparisons** between source, `current`, and `desired` are computed deterministically.
- **Publication** posts an informational behavior comparison (a PR comment and a check run
  or Code Insights report) through a separate publish credential, per repository
  attachment. A protected-requirements status is published only in blocking mode. Retries
  update the existing provider objects instead of duplicating them.
- Each project has its own append-only hash-chained audit stream.

A promoted or desired revision records what a person accepted or intended; it is not
semantic truth, runtime conformance, or a merge decision.

## Verification

Findings become claims with typed check proposals (never raw commands). A profile and
policy turn them into planned checks; unapproved repositories, unknown templates, and
denied capabilities stay in the plan as `policy_denied`. Checks run in the sandbox, reports
(JUnit XML or a generic JSON format) are normalized, and the results are kept in four
separate layers that are never collapsed into one:

| Layer | Values |
|---|---|
| Check status | `passed`, `failed`, `unsupported`, `incomplete`, `infrastructure_error`, `policy_denied`, `cancelled` (plus `queued`, `running`) |
| Claim support | `supported` (a failing reproduction), `contradicted` (a passing one), `inconclusive` |
| Protected gate | `requirements_satisfied`, `blocked`, `inconclusive`, `policy_denied`, scoped to named requirements |
| Human decision | `resume`, `adjust`, `abort` |

A passing suite never proves a defect absent. `SPECCIRCUIT_VERIFICATION_MODE` is `disabled`,
`shadow` (gates recorded without effect), or `blocking` (an unmet named requirement fails
the run for allowlisted repositories); see [Running SpecCircuit](running.md#sandboxed-verification).

## Limits

- No authentication or multi-user access control; one operator per installation.
- SQLite only, one API worker, in-process background work.
- Source collection is bounded and recognizes `.js`, `.jsx`, `.py`, `.ts`, and `.tsx`;
  omissions are reported in the coverage record.
- Supported providers: GitHub, GitHub Enterprise Server, and Bitbucket Data Center/Server
  (not Bitbucket Cloud or GitLab), and local Git.
- Retrieval of past feedback or notes into prompts is disabled.
