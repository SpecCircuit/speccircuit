# Database migration runbook

SpecCircuit keeps its state in one SQLite file (`SPECCIRCUIT_DATABASE_URL`, default
`./speccircuit.db`). The schema is created and changed only by hand-written migrations,
run with `speccircuit-db`. Every command prints one JSON object with non-sensitive fields
(revisions, fingerprints, digests, row counts), never row content. `--database PATH`
selects a file explicitly.

| Exit code | Meaning |
|---|---|
| 0 | Success |
| 1 | Verification or integrity failure (bad backup, failed post-upgrade check, failed `verify`) |
| 2 | Refused: unknown, newer, drifted, or partial schema; tampered stored data; migration lock held |
| 3 | Invalid arguments or configuration |

## Rules

- **Stop the service** for `upgrade` and `restore`. The API refuses to start on a database
  that is not exactly at the current schema, and never upgrades on its own.
- **Forward only.** There are no downgrade scripts; rolling back means restoring the
  verified backup that `upgrade` took.
- **No hand edits.** A schema that differs from its revision's recorded fingerprint is
  `drifted` and refused. Do not add indexes, tables, or triggers yourself.
- **Backups are sensitive.** A backup is a full copy of every table, including source
  snapshots and runs deleted after it was taken. Keep the backup directory private and
  delete backups you no longer need; run deletion does not reach them.

## Status

```bash
uv run speccircuit-db status
```

| `schema.status` | Meaning | Action |
|---|---|---|
| `empty` | no file, or no objects | `upgrade` creates the schema |
| `unmanaged_baseline` | an early database matching the first revision exactly | `upgrade` adopts it, then migrates |
| `unmanaged_partial_baseline` | an early database with only some first-revision tables, each exact | see [partial databases](#partial-early-databases) |
| `unmanaged_unknown` | an early database with any other shape | unsupported; see [recovery](#unsupported-shapes-and-recovery) |
| `at_revision` | managed, below the current schema | `upgrade` |
| `at_head` | managed and current | nothing to do |
| `drifted` | managed, but changed by hand | restore a backup |
| `ahead_unknown` | written by a newer release | run that release, or restore its pre-upgrade backup |

## Upgrade

```bash
# stop the API and any speccircuit-review-local or maintenance command first
uv run speccircuit-db upgrade --backup-dir /secure/speccircuit/db-backups
uv run speccircuit-db verify
# start the API again
```

`upgrade` takes an exclusive lock, refuses unsupported shapes, re-checks the digest of
every hash-carrying stored record, takes a verified online backup (with a SHA-256
sidecar), applies each revision in its own transaction, and then checks the resulting
schema fingerprint, foreign keys, unchanged pre-existing rows, and every stored digest.
Running it on a current database does nothing. Keep the JSON report: it names the backup.

## Verify

```bash
uv run speccircuit-db verify
```

Read-only. Exits 0 only when the schema is current with the recorded fingerprint, SQLite's
integrity and foreign-key checks pass, and every stored digest verifies.

## Back up

```bash
uv run speccircuit-db backup --backup-dir /secure/speccircuit/db-backups
```

Safe while the API runs; the copy is one consistent point in time. It covers the database
only: back up the knowledge vault (`SPECCIRCUIT_KNOWLEDGE_VAULT_PATH`) and the verification
artifact root separately if you need them.

## Restore

```bash
# stop the API first
uv run speccircuit-db restore /secure/speccircuit/db-backups/<file>.sqlite3 \
  --pre-restore-backup-dir /secure/speccircuit/db-backups/pre-restore
uv run speccircuit-db status
```

`restore` verifies the backup against its `.json` sidecar (SHA-256, integrity, schema,
row counts, content digests) before replacing anything; a backup without its sidecar is
refused, so keep both files together. A restored pre-upgrade backup is at its old
revision: run the previous release, or `upgrade` again after fixing the cause. Restoring
brings back runs deleted after the backup was taken; delete them again if you must.

## Partial early databases

A database created before migrations existed may lack tables it never needed. `upgrade`
refuses it unless asked:

```bash
uv run speccircuit-db upgrade --backup-dir /secure/speccircuit/db-backups --adopt-partial-baseline
```

This is allowed only when every existing object matches the first revision exactly and
nothing extra exists; the missing objects are created and the result is checked.

## Unsupported shapes and recovery

- **`unmanaged_unknown`**: no automatic repair. Start from an empty database, exporting
  anything you need first.
- **`drifted`**: restore the most recent `speccircuit-db` backup taken before the change.
- **Interrupted upgrade**: each revision is one transaction, so the database stays at the
  last complete revision. Run `upgrade` again; it resumes.
- **Post-upgrade integrity failure** (`post_migration_integrity_failed`): do not start the
  API. Restore the backup named in the report and keep the failed file for investigation.

Not supported: engines other than SQLite, downgrades, migrating while the API or another
writer runs, more than one API worker, and partial restores of individual tables.
