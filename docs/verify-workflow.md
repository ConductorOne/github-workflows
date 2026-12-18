# Verify Workflow

The `verify.yaml` workflow runs linting, tests, and optional regression verification for connector repositories.

## Overview

When a pull request is opened or code is pushed to main, the shared verify workflow:

1. Runs `golangci-lint` on the connector code
2. Runs `go test` (optional, enabled by default)
3. Validates `docs/connector.mdx` when the file exists
4. Runs baton-regression verification (optional, when `connector` is provided)

## Jobs

### lint

Checks out the caller repo and runs `golangci-lint` with a 6-minute timeout.

### test

Runs `go test -v -covermode=count -json ./...` and annotates results. Skipped if `run_tests: false`.

### docs

Validates `docs/connector.mdx` when the file exists. The validator compiles MDX
without evaluating PR content and rejects unsupported JSX components.

For branch rules that need a standalone docs safety check, prefer the stricter
[`connector-docs-verify.yaml`](connector-docs-verify.md) workflow.

### regression

Runs the [baton-regression](https://github.com/ConductorOne/baton-regression)
verification when `connector` is non-empty. The regression job:

1. Reads `channels.latest` once from the public distribution site's
   [baton-regression index](https://dist.conductorone.com/releases/ConductorOne/baton-regression/index.json)
2. Requires an exact final `vX.Y.Z` version, then anonymously downloads its Linux
   amd64 archive and Sigstore bundle with bounded time-outs
3. Verifies the archive bytes with cosign v2.6.6, requiring GitHub's OIDC issuer,
   the shared release workflow at `v4`, repository `ConductorOne/baton-regression`,
   and the selected version tag; accepts only one regular file named
   `baton-regression` before checking out connector code
4. Checks out the connector without persisting credentials and builds only its binary
5. Runs axiom-based structural verification and static nil pointer analysis
6. Uploads verification reports and posts coverage metrics

The verifier uses its embedded configurations and axioms; no verifier source
checkout or build tags are needed. Its executable stays in fresh runner storage,
separate from the connector checkout, build output, and reports. The analysis
working directory is a sibling of the connector checkout, preserving relative
`repo_path` values such as Brex's `../baton-brex`; the executable stays outside
the workspace. The job creates the reports directory and runs with only
`contents: read`, including on fork pull requests. It receives no secrets.

The selected version is logged, written to the step summary, and exposed as
`regression.yaml`'s `verifier-version` output. Pointer, download, signature, and
archive failures fail the check with stage-specific messages. There is no cache,
older-version fallback, source build, or signature-verification retry.
An unavailable distribution site therefore fails the check. A malformed or
non-final `latest` requires a registry contributor to select a good final release;
the next export and cache refresh make it available. A verifier source change
reaches checks only after a person releases a final version from `main`.

`setup-go` selects Go from the connector's `go.mod`.
The connector build, verification, and nil pointer analysis steps set
`GOTOOLCHAIN=auto`, preserving automatic toolchain selection when the connector's
Go requirement is newer. The later analysis steps may also load or build the
connector module through the Go command. All other regression steps retain
setup-go's `local` setting; release builds remain governed by the locked toolchain.
Test branch adoption with both matching and newer connector Go requirements,
require equivalent static coverage, and retain both regression reports.

## Inputs

| Parameter | Required | Default | Description |
|-|-|-|-|
| `ref` | Yes | - | Git ref to check out |
| `run_tests` | No | `true` | Whether to run `go test` |
| `connector` | No | `""` | Connector name (e.g., `baton-okta`). Triggers regression when set |

## Secrets

| Secret | Required | Description |
|-|-|-|
| `RELENG_GITHUB_TOKEN` | No | Retired token; optional compatibility declaration for existing callers, not consumed or forwarded |

Do not create or pass `RELENG_GITHUB_TOKEN`; the organization secret was deleted
on 2026-12-18. Lint and test use the repository's normal dependency resolution
without configuring private-module credentials. Once all generated callers
have rolled out without the secret, its optional declaration can be removed.

## Usage

### Basic (lint + test only)

```yaml
name: Verify

on:
  pull_request:
    types: [opened, reopened, synchronize]
  push:
    branches:
      - main

jobs:
  verify:
    uses: ConductorOne/github-workflows/.github/workflows/verify.yaml@v4
    with:
      ref: ${{ github.event.pull_request.head.sha || github.sha }}
```

### With regression testing

```yaml
jobs:
  verify:
    uses: ConductorOne/github-workflows/.github/workflows/verify.yaml@v4
    with:
      ref: ${{ github.event.pull_request.head.sha || github.sha }}
      connector: baton-okta
```

### Skip tests

```yaml
jobs:
  verify:
    uses: ConductorOne/github-workflows/.github/workflows/verify.yaml@v4
    with:
      ref: ${{ github.event.pull_request.head.sha || github.sha }}
      run_tests: false
```

## Controlling Regression per Connector

Regression is enabled when the connector's `verify.yaml` includes a `connector:` parameter. This is controlled by baton-admin's `connectors.yaml`:

- `run_regression: false` in a connector's verify config omits the `connector:` parameter, disabling regression
- When `run_regression` is absent (default), the `connector:` parameter is included and regression runs

To add a connector to regression testing, ensure it passes baton-regression verification locally before removing the `run_regression: false` flag.

## Testing regression workflow changes

Run `python3 scripts/test-regression-workflow.py` and
`python3 scripts/test-action-pins.py` with the script-test dependencies installed
(the Python/jq `yq` and PyYAML). The fixtures execute the workflow's actual shell
scripts, covering pointer validation, bounded download arguments, certificate
policy and digest failures, archive shape, reports, outputs, and exit status.
The cosign fixture is not cryptographic or live-provider proof.

Before adopting the workflow at `v4`, require the first published verifier with
its configurations and axioms embedded, an anonymously readable final `latest`
pointer and archive, and the confirmed fork workflow settings. On a connector
test repository, run the branch workflow without secrets on both a normal and a
fork pull request; retain the version summary and both reports. With real cosign,
also reject altered archive bytes and bundles for another repository or tag
before any verifier execution.
