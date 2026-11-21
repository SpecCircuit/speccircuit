# SpecCircuit documentation

| Document | Read it when |
|---|---|
| [Running SpecCircuit](running.md) | installing, configuring, and starting the API and web UI; choosing what to run without |
| [Database migration runbook](migration-runbook.md) | creating, upgrading, verifying, backing up, or restoring the database |
| [Troubleshooting](troubleshooting.md) | the service does not start, review is unavailable, a run is stuck, or a step failed |
| [Architecture](architecture.md) | you need the moving parts: components, the review flow, persistent history, verification |
| [Security and data handling](security.md) | issuing credentials, or deleting data |
| [Development](development.md) | changing the code, running the checks, working on `@mildford/ui`, releasing |
| [Review profile examples](examples/review-profiles/README.md) | tuning how pull requests are reviewed per team or repository |

The [README](../README.md) has the shortest path from a fresh clone to a running
instance, and [`.env.example`](../.env.example) documents every setting. Vulnerabilities
are reported as described in [SECURITY.md](../SECURITY.md).
