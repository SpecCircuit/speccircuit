# Project status and capabilities

SpecCircuit is an early-stage (`0.0.x`) open-source project for self-hosting: one operator
runs it on their own machine or private network. It is not a hosted service. Interfaces,
configuration, and stored data may change between minor versions (see the
[versioning policy](../CHANGELOG.md#versioning-policy)). Nothing in it attests semantic truth,
conformance, or merge safety. Questions go to
[GitHub Discussions](https://github.com/SpecCircuit/speccircuit/discussions) and bugs to
[GitHub Issues](https://github.com/SpecCircuit/speccircuit/issues); see
[SUPPORT.md](../SUPPORT.md).

## What is implemented

The event log is the canonical audit/control-flow spine: it rebuilds run, finding,
attention, and cost projections, while sensitive or large source, graph, artifact, cache,
and knowledge state remains in explicit side stores. This is audit/control-flow replay, not
exact execution replay; see the [architecture](architecture.md) for the boundary.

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

## What is not implemented or not yet evidenced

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
([`containers/verification/README.md`](../containers/verification/README.md)).
GitHub revisions are materialized through the immutable tarball endpoint. No CI
rootless sandbox run, live provider evidence, or live shadow-mode evidence has been
recorded yet.

The architectural limits (single operator, SQLite, one API worker, supported languages
and providers) are listed under [Architecture: limits](architecture.md#limits).
