# Operating SpecCircuit

Day-to-day operator tasks beyond starting the service: reading back prompts, deleting
data, and maintaining persistent project history. Stop the API before you run
`speccircuit-db`, `speccircuit-delete-run`, or `speccircuit-delete-project`. Database
creation, upgrade, backup, and restore are in the [migration runbook](migration-runbook.md).

## Reading back the prompts sent to the model

The event log records only the byte count and SHA-256 of each request, so prompt text
is normally unrecoverable. To iterate on prompt quality, opt into retention:

```bash
SPECCIRCUIT_PROMPT_RETENTION_ENABLED=true
SPECCIRCUIT_PROMPT_RETENTION_TTL_SECONDS=604800
```

Each request body is then also written to the `prompt_bodies` side store under the
same hash the `data_egress` event already carries, and can be read back per run:

```bash
uv run python -m speccircuit_api.prompts_cli list <run-id>
uv run python -m speccircuit_api.prompts_cli show <run-id> --index 3   # --raw for wire JSON
uv run python -m speccircuit_api.prompts_cli purge <run-id>
```

Retention is off by default because those bodies contain the diffs and imported source
the event log deliberately excludes. Bodies expire on their own and can be purged at
any time; events are untouched either way, so replay never depends on them.

## Whole-run deletion

With the API and background work stopped, a trusted operator can irreversibly delete one
complete run, including attributable SQLite rows and matching Markdown note metadata:

`uv run speccircuit-delete-run <run-id>`

There is no partial mode or REST endpoint. The command preserves the global projection
checkpoint and live shared response-cache entries, while sweeping expired cache rows.
See [the retention contract](security.md#retention-and-deletion) for residual-data limits.

## Persistent program

Program writes are off by default. Enable them by naming the local operator that every
human write is attributed to (attribution on a single-operator install, not
authentication):

```bash
export SPECCIRCUIT_OPERATOR_ID=operator.alice
export SPECCIRCUIT_PROGRAM_WRITES_ENABLED=true
uv run speccircuit-program project create --name Payments --id prj_pay
uv run speccircuit-program project attach prj_pay --provider-kind github \
  --host github.com --repository-key acme/payments --id att_pay
uv run speccircuit-program promote prj_pay --attachment att_pay --run <run-id> \
  --content-sha <comparison-content-sha> --item <comparison-item-id>
uv run speccircuit-program history prj_pay <behavior-id>
```

Every operation is also available over `/api/projects/...` and, for corrections, in the
DRAKON editor; see [Architecture: persistent program](architecture.md#persistent-program).
Publication additionally needs `SPECCIRCUIT_PUBLICATION_ENABLED=true`, a publish credential
(`SPECCIRCUIT_GITHUB_APP_ID` + `SPECCIRCUIT_GITHUB_APP_PRIVATE_KEY_PATH`, or
`SPECCIRCUIT_BITBUCKET_PUBLISH_TOKEN`, separate from the read token), and per-attachment
enablement; preview first with `speccircuit-program publish ... --dry-run`. To roll back, turn
both switches off: history stays readable and analysis continues.

With the API stopped, `uv run speccircuit-delete-project <project-id>` irreversibly removes one
project's history and lists provider-side comments and checks for manual cleanup.
