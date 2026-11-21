# SpecCircuit documentation

| Document | Read it when |
|---|---|
| [Running SpecCircuit](running.md) | installing, configuring, and starting the API and web UI; choosing what to run without |
| [Configuring providers and reviews](configuration.md) | setting up GitHub, Bitbucket, or local Git review, PR-host admission, Foundry authentication, model routing, review profiles, or review-quality measurement |
| [Operating SpecCircuit](operations.md) | reading back prompts, deleting a run or project, or maintaining persistent project history and publication |
| [Project status and capabilities](status.md) | you want the full list of what is implemented, what is planned, and what has not been evidenced yet |
| [Database migration runbook](migration-runbook.md) | creating, upgrading, verifying, backing up, or restoring the database |
| [Troubleshooting](troubleshooting.md) | the service does not start, review is unavailable, a run is stuck, or a step failed |
| [Architecture](architecture.md) | you need the moving parts: components, the review flow, persistent history, verification |
| [Security and data handling](security.md) | issuing credentials, or deleting data |
| [Development](development.md) | changing the code, running the checks, working on `@mildford/ui`, releasing |
| [Review profile examples](examples/review-profiles/README.md) | tuning how pull requests are reviewed per team or repository |

The [README](../README.md) has the shortest path from a fresh clone to a running
instance, and [`.env.example`](../.env.example) documents every setting. Vulnerabilities
are reported as described in [SECURITY.md](../SECURITY.md).
