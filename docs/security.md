# Security and data handling

To report a vulnerability, follow [SECURITY.md](../SECURITY.md); never open a public issue.

SpecCircuit is self-hosted and single-operator. It has no authentication:
`SPECCIRCUIT_OPERATOR_ID` attributes human writes but does not control access. Run it on a
host and network only trusted people can reach.

## Credentials

Use dedicated, revocable, least-privilege credentials. Keep them only in the process
environment, an uncommitted `.env` with owner-only permissions, or the selected Azure CLI
profile; never in URLs, command arguments, commits, logs, screenshots, or issues. The PR URL
validator refuses URLs with embedded credentials.

- **Bitbucket Data Center/Server (read):** a token restricted to the reviewed repositories
  and to reading PR metadata, diffs, the file tree, and file contents. No write, comment,
  merge, or admin permission.
- **GitHub / GitHub Enterprise Server (read):** a fine-grained token restricted to the
  reviewed repositories with read-only **Contents** and **Pull requests**.
- **Foundry, `api_key` mode:** a dedicated key for the deployment, sent only over HTTPS
  (except to a loopback proxy).
- **Foundry, `azure_cli` mode:** run the backend under a dedicated OS identity, set
  `AZURE_CONFIG_DIR` before `az login` and before starting the API, protect that directory,
  and select the intended tenant and subscription. The adapter does not validate which
  identity is logged in; it keeps tokens in memory only.

Publication (posting results to pull requests) is off by default, enabled per repository
attachment, and uses credentials separate from the read token:

- **GitHub App** (`SPECCIRCUIT_GITHUB_APP_ID`, `SPECCIRCUIT_GITHUB_APP_PRIVATE_KEY_PATH`): the
  key file must be a regular file readable only by the service owner (`0600`), RSA-2048 or
  stronger; anything else is refused at startup. Installation tokens are scoped to one
  repository and kept in memory. To rotate, generate a new key in the App settings, replace
  the file, restart, and delete the old key; to revoke, delete the key or uninstall the App.
- **Bitbucket publish token:** a repository-scoped HTTP access token with pull-request
  comment and Code Insights write access. To rotate or revoke, create a new token, update
  the configuration, restart, and revoke the old one in the repository settings.

The product never deletes what it published (comments, check runs, Code Insights reports);
`speccircuit-delete-project` lists them for manual cleanup.

Rotate credentials after testing with them and immediately after a suspected disclosure or
a change of owner or scope. Revoke first, investigate second.

## The verification sandbox

Verification containers receive no credentials and no host environment: no `--env`, no host
mounts, `--network=none`, a non-root user, a read-only root, and resource limits. The
revision archive is fetched on the host with the read token, which never enters the
container or any stored artifact. The image is built ahead of time from a digest-pinned base
and never pulled at runtime. The Podman executable path and the protected profile root must
not be writable by others; the API refuses a symlinked or world-writable protected root.
This is local isolation for a trusted deployment, not multi-tenant isolation.

## What is stored

- **SQLite database:** the append-only event log, review results and behavior comparisons,
  source and graph snapshots of the reviewed revisions, verification records, project
  history, a response cache (one-hour TTL), and, only if enabled, retained prompts (seven-day
  TTL).
- **Verification artifact root:** revision archives and bounded command output per run.
- **Knowledge vault:** Markdown review notes.

All of it can contain source code and review content from the repositories you review.
`.env`, `*.db` files, and `knowledge/review-context/` are ignored by Git.

## Retention and deletion

Everything is kept until deleted; there is no age-based expiry other than the cache and
prompt TTLs. Deletion is an offline maintenance command (stop the API first):

- `uv run speccircuit-delete-run RUN_ID` hard-deletes one whole run: its events, run-scoped
  tables, snapshots, review artifacts, prompts, its vault notes, and its verification
  artifacts. There is no partial deletion, because removing individual events would leave
  a misleading audit history. Promoted project history survives; evidence pinned from the
  run becomes a `withdrawn` tombstone. Expired cache rows are swept.
- `uv run speccircuit-delete-project PROJECT_ID` (needs `SPECCIRCUIT_OPERATOR_ID` or
  `--operator`) removes a project's whole history in one transaction, keeps a minimal audit
  entry, and lists provider-side objects to clean up by hand.

Deletion is logical, not secure erasure. It does not reach database backups taken earlier
(restoring one brings deleted runs back), filesystem snapshots, SQLite free pages, or data
held by the providers.
