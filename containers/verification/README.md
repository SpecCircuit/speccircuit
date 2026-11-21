# Verification image

The verification kernel executes protected checks inside disposable rootless Podman
containers built from this directory. The adapter that drives them lives in
`packages/adapters/src/speccircuit_adapters/execution/podman.py`; the digest it accepts comes from
`image.lock.json`, never from a tag.

**Scope statement.** These containers are local internal isolation for a trusted pilot. They
are not cross-tenant protection, not a VM, and a check that passes inside one says nothing
about semantic behavior, defect absence, or mergeability.

## Build

Every production build pins three inputs: the base image by digest, the Debian package set
by a `snapshot.debian.org` timestamp, and the Node.js tarball by SHA-256. Replace every
`<...>` placeholder before running (zsh otherwise reads `<` as a redirection):

```sh
cd containers/verification
podman build --no-cache \
  --build-arg BASE_IMAGE=docker.io/library/python:3.12-slim@sha256:<base digest> \
  --build-arg DEBIAN_SNAPSHOT=<YYYYMMDDTHHMMSSZ> \
  --build-arg NODE_SHA256=<sha256 of node-v24.21.0-linux-x64.tar.xz from https://nodejs.org/dist/v24.21.0/SHASUMS256.txt> \
  --unsetenv GPG_KEY --unsetenv PYTHON_SHA256 \
  -t localhost/speccircuit-verification:build .
```

`<base digest>` is the multi-arch index digest of the `python:3.12-slim` tag as published on
Docker Hub (`skopeo inspect docker://docker.io/library/python:3.12-slim --format '{{.Digest}}'`,
or the `DIGEST` shown on the tag page). Resolve it immediately before building; the tag moves.

`DEBIAN_SNAPSHOT` is a `snapshot.debian.org` archive timestamp such as `20260915T000000Z`.
The build rewrites the image's apt sources to that snapshot and runs `apt-get upgrade`, so the
Debian package set is pinned by the timestamp and does not depend on when Docker Library last
rebuilt the `python` tag (which routinely lags Debian point releases by weeks). To pick up a
Debian security fix: choose a timestamp after the fix landed, rebuild, rescan, re-pin. Record
the timestamp in `image.lock.json` as `debianSnapshot`.

`DEBIAN_SNAPSHOT` must not be older than the base image. `apt-get upgrade` never downgrades,
so a package the base already ships at a newer version than the snapshot stays at that
version and `debianSnapshot` no longer describes the whole package set. When you re-resolve
`<base digest>`, check the image's creation date (`skopeo inspect --config docker://…@sha256:<base digest> --format '{{.Created}}'`) and move the snapshot to a timestamp on or after it.
The digest that identifies the built verification image (`podman image inspect --format
'{{.Digest}}'`, see below) is not a base digest; passing it as `BASE_IMAGE` fails with
`manifest unknown`.

The two `--unsetenv` flags strip build-time metadata the upstream Python image bakes in as
`ENV` (its release-signing key fingerprint and interpreter checksum). Neither is secret, but a
Containerfile cannot unset an inherited variable, and the adversarial fixture
`test_environment_carries_no_host_credentials_and_runs_unprivileged` treats any `*KEY*`
variable inside the container as a leak. Without the flags that fixture fails.

The image keeps only the `node` binary from the Node.js tarball. `npm`, `npx`, and `corepack`
are removed on the same principle as `pip`: no package-manager tooling stays in the image, and
npm's bundled dependencies carry unfixed HIGH findings that would block the scan gate below. A
future JavaScript profile that needs a package manager must add one deliberately and pin it.

A build without both `--build-arg` values is a development build and must stay `"pinned": false`.

## Record the digest

```sh
podman image inspect --format '{{.Digest}}' localhost/speccircuit-verification:build
```

Podman prints the image's manifest digest as `sha256:<64 hex>`. Record it verbatim in
`image.lock.json` as `imageDigest`, set `imageReference` to `localhost/speccircuit-verification`,
record `baseImageDigest`, `builtAt` (UTC ISO-8601), and set `"pinned": true`. The adapter
references the image as `localhost/speccircuit-verification@<digest>` with `--pull=never`, so
the image must already exist in the local store of the user that runs the API.

Do **not** record `{{.Id}}`. That is the image's config hash: it also looks like
`sha256:<64 hex>`, but `podman image exists localhost/speccircuit-verification@sha256:<id>` fails
with "image not known", and preflight then reports `image_missing`. Only the manifest
digest (`{{.Digest}}`, also listed under `{{.RepoDigests}}`) resolves through a
`name@digest` reference.

The installed pilot profile (`packages/verification/src/speccircuit_verification/profiles/`)
carries the all-zero placeholder digest. Operators provide a profile under the approved
protected root with the recorded digest; the environment refuses to construct from the
placeholder and the executor preflight refuses to start shadow or blocking mode without a
present, rootless, digest-matched image.

## SBOM and scan

```sh
syft localhost/speccircuit-verification:build -o cyclonedx-json > sbom.cdx.json
sha256sum sbom.cdx.json          # record as sbomDigest
trivy image --severity HIGH,CRITICAL --ignore-unfixed --exit-code 1 localhost/speccircuit-verification:build
```

Record the scanner name, HIGH and CRITICAL counts, and scan time under `scanSummary`. A
build with unfixed HIGH or CRITICAL findings does not become the pinned image.

On macOS the image lives inside the `podman machine` VM, where `syft` and `trivy` on the host
cannot read it. Export it once per format and scan the archives instead:

```sh
podman save --format oci-archive -o speccircuit-verification.oci.tar localhost/speccircuit-verification:build
podman save --format docker-archive -o speccircuit-verification.docker.tar localhost/speccircuit-verification:build
syft oci-archive:speccircuit-verification.oci.tar -o cyclonedx-json > sbom.cdx.json
trivy image --input speccircuit-verification.docker.tar --severity HIGH,CRITICAL --ignore-unfixed --exit-code 1
```

The archives are build evidence; nothing at runtime reads them, and the adapter still runs
the image from the local store by digest. Keep them, the SBOM, and the scanner output next to
the lock in the operator directory below so the recorded `sbomDigest` and `scanSummary` can be
re-checked later.

## Operator directory

Everything the API reads at runtime (lock, profile, policy) and everything it writes
(evidence, container markers) lives outside the checkout, under an absolute root owned by
the API user. A repository under verification, or an agent working in one, must never be
able to edit the checks, the policy, or the lock that judge it. The code enforces the shape
(absolute paths, no symlinks, not world-writable, `0700`/`0600` modes) but not the location;
the shipped defaults under the checkout (`.speccircuit/`, `containers/verification/image.lock.json`)
are development-only.

For a single-user pilot one tree is enough:

```sh
mkdir -p -m 700 ~/speccircuit/verification/{protected,artifacts,workspaces}
```

| Path | Setting | Contents |
|---|---|---|
| `protected/` | `SPECCIRCUIT_VERIFICATION_PROTECTED_ROOT` | `*.profile.json`, `*.policy.json`; read once at startup |
| `image.lock.json` | `SPECCIRCUIT_VERIFICATION_IMAGE_LOCK_PATH` | the pinned lock written below; read once at startup |
| `artifacts/` | `SPECCIRCUIT_VERIFICATION_ARTIFACT_ROOT` | `<run_id>/<sha256>` evidence, `0700` dirs and `0600` files |
| `workspaces/` | `SPECCIRCUIT_VERIFICATION_WORKSPACE_ROOT` | one marker file per live container; no repository bytes |
| `*.tar`, `sbom.cdx.json`, scanner output | none | build evidence behind `sbomDigest` and `scanSummary` |

| `dependencies/` | `SPECCIRCUIT_VERIFICATION_DEPENDENCY_ROOT` | optional installed-dependency archives, `<lockfile sha256>.tar[.gz]` |

`.env.example` shows the equivalent system layout (`/etc/speccircuit/verification`,
`/var/lib/speccircuit/…`, `/opt/speccircuit/…`) for a shared host; either layout works because only
the settings above are consulted.

## JavaScript dependencies

The `pilot.typescript` profile runs a repository's own test runner (node:test, Vitest,
Rstest) and `tsc` inside the same network-free container. Only `node:test` files that import
nothing outside the repository can run without help; everything else needs the
repository's installed `node_modules`, and the sandbox cannot install them. An operator
provides them instead, out of band, as one archive per lockfile:

```sh
# In a clean checkout of the reviewed revision, on a linux-amd64 host with the
# repository's own package manager and Node version. No install scripts run.
pnpm install --frozen-lockfile --ignore-scripts      # or: npm ci --ignore-scripts
digest=$(sha256sum pnpm-lock.yaml | cut -d' ' -f1)   # the ROOT lockfile the profile reads
find . -name node_modules -type d -prune -not -path './.git/*' -print0 \
  | tar --null -T - -czf "$SPECCIRCUIT_VERIFICATION_DEPENDENCY_ROOT/$digest.tar.gz"
```

After extracting a revision, the adapter hashes the first root lockfile it finds
(`pnpm-lock.yaml`, `package-lock.json`, `npm-shrinkwrap.json`, `yarn.lock`, `bun.lock`) and
streams the matching archive into the workspace through the same validating extractor as
the source (relative in-tree symlinks only, no hardlinks or devices, entry and byte bounds),
so pnpm's symlinked layout works and nothing can escape the workspace. A lockfile change
needs a new archive. Without a match nothing is added, the runner cannot start, no JUnit
report is written, and the check is `incomplete`: it never counts as a reproduction.

The archive is protected input like the image: it must come from the lockfile, never from
the reviewed branch's own scripts, and it lives in the operator directory with the same
modes. `--ignore-scripts` matters; a dependency whose tests need a postinstall step is out of
scope for this pilot.

To approve a repository, copy `pilot-typescript.v1.json` (profile) and its policy from
`packages/verification/src/speccircuit_verification/{profiles,policies}/` into
`SPECCIRCUIT_VERIFICATION_PROTECTED_ROOT` as `*.profile.json` / `*.policy.json`, add the
repository (`PROJECT/repo`) to `approvedRepositories`, give the copy a new `version`, and
set the matching `SPECCIRCUIT_VERIFICATION_PROFILE_ID`/`PROFILE_VERSION`/`POLICY_ID`. An approval
is a new profile version: no setting approves a repository, and `/api/health` reports the
selected version and its digest. Once a protected root is set, only the documents in it
are available; the installed ones are no longer a fallback.

Before each check the adapter removes any file already at the check's report path and
creates the report's directory. A report read afterwards was therefore written while that
check ran: not shipped with the reviewed revision, and not left by an earlier check of the
same run. If the path cannot be cleared the report is recorded as `unreadable`. Node's own
test runner needs the directory to exist; it does not create it.

## Ownership, patching, and offline behavior

- `owner` and `patchContact` in the lock file name who rebuilds the image when the base
  image, Python, pytest, or Node.js receive security fixes. Both are unassigned until the
  first production build is approved.
- The runtime never pulls: `--pull=never`, `--network=none`. Only the build step touches the
  network. An API host without the pinned image in its local store fails preflight with
  `image_missing` and cannot execute checks in shadow or blocking mode.
- Replacement: build the new image, record the new digest and SBOM/scan evidence in
  `image.lock.json`, update the operator profile's `environment.imageDigest` and
  `toolchainVersion`, and restart the API. The old digest keeps its historical evidence;
  every stored evidence record names the environment digest it ran in.
- Rollback: restore the previous `image.lock.json` and profile, restart. Nothing about the
  previous evidence is rewritten.

## Shipped lock file and what the API does with it

The committed `image.lock.json` is an **unpinned placeholder** (`"pinned": false`, all-zero
digests, `builtAt`/`sbomDigest`/`scanSummary` null, owner and patch contact unassigned).
`VerificationImageLock.require_pinned()` raises `image_unpinned` for it, and
`apps/api/src/speccircuit_api/verification_binding.py` therefore refuses to start the API in
`shadow` or `blocking` mode unless `SPECCIRCUIT_VERIFICATION_REQUIRE_SANDBOX=false` (unit-test
hosts) or demo mode is set; even then no check executes and every evidence record is an
explicit `infrastructure_error`/`policy_denied`, never `passed`. `disabled` mode never
constructs the environment. Point `SPECCIRCUIT_VERIFICATION_IMAGE_LOCK_PATH` at the operator's
pinned lock and use a profile under `SPECCIRCUIT_VERIFICATION_PROTECTED_ROOT` whose
`environment.imageDigest` matches it; a mismatch fails preflight with
`image_digest_profile_mismatch`.

## Provisioning checklist

1. Install rootless Podman for the API user and confirm
   `podman info --format '{{.Host.Security.Rootless}}'` prints `true`.
2. Create the operator directory above (`protected/`, `artifacts/`, `workspaces/`, mode
   `0700`) and point the four `SPECCIRCUIT_VERIFICATION_*` settings at it.
3. Build the image with the pinned `BASE_IMAGE`, `DEBIAN_SNAPSHOT`, and `NODE_SHA256`
   arguments above (snapshot no older than the base image).
4. Generate the SBOM and run the scanner (on macOS via `podman save` archives); do not
   proceed with unfixed HIGH/CRITICAL findings.
5. Write the pinned lock (digest, base digest, `debianSnapshot`, `builtAt`, `sbomDigest`,
   `scanSummary`, owner, patch contact) to the operator directory and the operator profile
   with the same digest under `protected/`.
6. Start the API in `shadow`; check `/api/health` → `verification.sandbox_ready`.
7. Review shadow evidence on approved repositories before adding any repository to
   `SPECCIRCUIT_VERIFICATION_BLOCKING_REPOSITORIES`.

## CI evidence lock

The CI `sandbox` job builds the image from repository variables `VERIFICATION_BASE_IMAGE`,
`VERIFICATION_DEBIAN_SNAPSHOT`, and `VERIFICATION_NODE_SHA256`, writes a run-scoped pinned lock under the runner's temp
directory (its `sbomDigest` is a structural placeholder for the empty document, and it is
labelled `ci-run-evidence-only`), and runs the podman-marked suites with
`VERIFICATION_REQUIRE_PODMAN=1`. That lock is CI evidence for the isolation fixtures only;
it is never the production lock and is never committed.

Until the image owner records all three repository variables, the `sandbox` job is skipped at
the job level (GitHub reports it as "skipped") and the `python` job's "Sandbox gate status"
step emits a warning annotation and a job summary saying the sandbox gate is open.
Recording the variables is what turns the job on; nothing inside the job may skip once it
runs, because `VERIFICATION_REQUIRE_PODMAN=1` converts every host-gated skip into a
failure. Make the job a required status check once it is green on the rootless runner.

## Runtime hardening applied by the adapter

Every container is created with `--pull=never`, image by digest, `--network=none`,
`--no-hosts`, `--ipc=none`, `--cap-drop=ALL`, `--security-opt=no-new-privileges`,
`--read-only`, no `--env` and no `--env-host` (the host environment is never passed; the flag is unavailable on remote clients), no host mounts or devices,
`--user=1000:1000`, `--pids-limit`, `--memory` with `--memory-swap` equal to memory (no swap),
`--cpus` derived from the CPU-seconds/wall-time ratio, tmpfs `/workspace` and `/tmp` bounded
by the writable limit, `--log-driver=none`, and a fixed hostname. The rootless default user
namespace is used: container uid 1000 maps to a subordinate uid of the API user, and the
API user's own uid is never root inside the container. Workspaces are destroyed with
`podman rm -f -v` and their absence is verified with `podman container exists`.
