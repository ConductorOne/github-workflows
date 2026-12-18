# Release Workflow

The `release.yaml` workflow handles the complete release process for connector repositories, including building, signing, attestation, and publishing.

A release runs only for a pushed version tag; a final version (no pre-release component; the fleet workflow permits build metadata) runs only from a commit on the default branch.
The full rule, the pre-release exception and its reason are in the connector registry's Release Rules, `ductone/connector-registry-api`, `docs/RELEASE_RULES.md`.

## Overview

![Release Workflow](diagrams/release-workflow.png)

When a tag is pushed to a connector repository, the shared release workflow:

1. Builds Linux binaries, plus Apple-signed macOS binaries by default (`macos: true`)
2. Builds Windows zip and MSI installer (with WiX Toolset)
3. Builds multi-arch Docker images
4. Signs all artifacts with Sigstore (keyless)
5. Generates SLSA provenance attestations
6. Publishes to S3 and ECR Public
7. Records the release in the connector registry API

## Jobs

### validate-inputs

Validates workflow inputs before proceeding:

- Ensures tag is valid semver starting with 'v' (e.g., `v1.2.3`)
- Ensures `release_storage_name`, when set, matches
  `^[a-z][a-z0-9-]{0,99}$`
- Ensures `dockerfile_template` is only used when `lambda: false`
- Ensures `docker_extra_files` is only used when `dockerfile_template` is set
- Ensures `GORELEASER_PRO_KEY` is provided when `msi: true`
- Ensures all four Apple secrets are present when `macos: true`

`brew` and `brew_tap` are optional compatibility inputs, accepted but unused.
Neither Homebrew input is validated or forwarded, including for Linux-only
releases. `RELENG_GITHUB_TOKEN` is retired and no longer declared as a secret;
callers must not pass it. GitHub releases use the publishing job's own
`GITHUB_TOKEN`. Homebrew formulas are generated separately by `baton-admin`.

The Apple secrets are optional `workflow_call` declarations.
Validation receives only presence booleans, never secret values. Missing
credentials for an enabled feature fail before any build, rather than silently
omitting Apple signing. `DATADOG_API_KEY` remains required.

### determine-workflows-ref

Resolves the exact SHA of the shared workflow, then uses the pinned workflow source to normalize `go_main_package`. An omitted main package becomes `./cmd/<repository-name>`; a root package uses `./`. The workflow rejects non-relative package paths. The pinned reference is embedded in all provenance attestations, ensuring verifiability.

Before any publishing job can run, this job checks the runner-attested
`${{ job.workflow_ref }}` and caller `${{ github.repository }}`. Production
callers must use the shared release workflow at `refs/tags/v4`; only
`ConductorOne/baton-github-test` may use another branch, tag, or full commit SHA
of that same workflow. Artifact verification repeats this check.

Before option normalization, the pinned checkout validates `dockerfile_template`,
`msi_wxs_path`, `windows_pre_build_script`, and trimmed `docker_extra_files`
entries through `scripts/validate-safe-relative-path.sh`. The helper has the
single safe-path predicate; callers retain their existing diagnostics and
empty-input guards.
These guarded checks run after the existing pinned checkout rather than adding
an unpinned fetch or permissions to `validate-inputs`; all builds already depend
on `determine-workflows-ref`. The four caller-code jobs have only `contents: read`. Their negative OIDC
probes run before caller checkout; the signing job has a positive control.

### release-preflight

Runs opted-in source integrity checks against the exact tagged caller source before any build job:

- `go_source_hygiene` runs `go generate ./...` and `go mod tidy`, then rejects a changed tree.
- `go_vulnerability_scan` runs `govulncheck` for Linux, macOS, and Windows.

`verify_module_version` checks a generated binary after GoReleaser and before provenance or artifact upload. It requires the embedded Go module version to equal the release tag.

### goreleaser-binaries (macOS or Linux)

Builds the four Darwin/Linux archives and Syft SPDX documents with
`goreleaser release --clean --skip=publish,sign`. Gon still signs Darwin
executables before archiving: importing the four Apple signing secrets in this
caller-code job is the intentional, owner-approved GW-6.16 exception. Caller
code that compromises this build can use the Developer ID, but cannot obtain
the separate Sigstore provenance identity or publishing roles. This is not a
claim that build jobs have no signing authority at all.
Module-version verification stays after compilation. GoReleaser renders notes
without publishing them; it no longer renders Homebrew formulas.

With `macos: false`, the same read-only, non-OIDC job runs on `ubuntu-latest`
instead of `macos-latest-xlarge`. It installs no gon, renders no gon config,
runs no Apple step and references no Apple secret in an executed step.
A Linux-only GoReleaser template produces exactly the amd64/arm64 Linux
archives and SPDX documents. The signer derives this two-archive inventory
from trusted inputs; a handoff claiming a macOS archive is refused.
With the default `macos: true`, the original four-archive layout, runner,
Apple signing and job permissions are unchanged.

### goreleaser-windows (Windows)

Builds Windows zip and MSI, including the caller's optional
`windows_pre_build_script` and `msi_wxs_path`, with the same skip flags.
The GoReleaser Pro licence remains the named exception in this build job;
it is not a publishing or signing credential. Both artifacts require SPDX
documents. Windows signing here means neither Sigstore nor Authenticode.

### Archive SBOM scanning

Linux, Darwin and Windows archive hooks use
`scripts/catalog-release-archive.sh`. Syft 1.42.3's `mholt/archives` dependency
can misidentify a `.br` substring (for example, `.brew1` in a prerelease tag)
as Brotli and fail with `brotli: CL_SPACE`. Detection order can make this
intermittent; adding a `file:` prefix does not fix it.

The helper copies the unchanged archive into a private temporary directory and
scans a relative `archive.tar.gz` or `archive.zip` name with `--from local-file`.
Archive extraction and Go dependency discovery remain enabled, along with
GoReleaser's file metadata cataloger and `--enrich all`. The SPDX source name
remains the original archive name and its source checksum covers the same
bytes; source-path metadata refers to the temporary scan name. Output filenames,
handoff inventories and signing/verification are unchanged. A scan failure
propagates without retries or a replacement document, and temporary copies are
removed. MSI scanning is unchanged.

### goreleaser-docker (Linux)

`goreleaser build` compiles binaries; `scripts/build-release-images.sh`
assembles files without registry credentials. Public transport is a two-platform
OCI archive with explicit `oci-artifact=true`, SPDX SBOM attestation and
`type=provenance,mode=min,version=v1` build provenance; these are requested
rather than inherited from BuildKit defaults. Lambda transport is a single
linux/arm64 Docker archive with `baton_lambda_support`, no build provenance or
SBOM, the existing entrypoint and current version/commit/time labels.
QEMU image caching is disabled; BuildKit has no imported/exported cache.

### Verified handoffs

Each producer uploads one `gw6-<producer>-<originating-attempt>` artifact for
seven days and exports only its numeric artifact id and `handoff.json` SHA256.
The list contains only `name`, `sha256`, and `size` for each file. The signer
binds distinct ids to the current run/commit, expected producer and an attempt
no later than its own. Disabled producers cannot supply an id.

Downloads skip decompression. `scripts/verify-handoff.sh` runs the Python
`verify-all` mode, deriving the enabled producer inventory once. It rejects unsafe paths,
duplicates, links, special entries, extra declarations and missing files
(including omissions from both payload and list), checks every size/digest,
and requires the exact set derived from trusted repository/tag/inputs.
It accepts only uncompressed image tar transports, caps their entries at 4,096,
rejects noncanonical names (apart from one leading `./`) and traversal, and
checks OCI descriptors, platforms and blobs without extracting image tar files.
The public OCI index must have exactly one
attestation manifest per Linux amd64/arm64 image. Each attestation's reference
annotation and OCI subject descriptor must bind to that same image; duplicate,
missing and misassociated attestations fail. Every attestation must contain
one in-toto SPDX 2 SBOM and one SLSA v1 build-provenance statement, with matching
predicate annotations/types and no conflicting statement subject. BuildKit's
OCI-artifact statements have empty subjects because the OCI manifest subject
binds their layers. Ordinary image layers do not satisfy this requirement.
Archive SPDX documents must name their archive. Both archive and image SBOMs
remain **untrusted build claims**, not proof that dependencies are safe.
Only after every enabled handoff passes, verification writes
`_verified/image-descriptors.json` outside the producer directories. Publication
reuses its trusted public index and Lambda config digests instead of parsing
the image archives again; pushed/registry digest comparisons and public
`--preserve-digests` remain mandatory. Producer ZIPs cannot provide this result.
Before the public registry copy, Skopeo's raw local OCI manifest hash must also
match the trusted index digest. The pushed digest and both registry reads remain
checked afterward, so a local mismatch refuses publication rather than only
detecting it after a copy.

### publish-release-manifest (signing and publishing)

This is the only `contents: write` job. It verifies handoffs, checks out caller
source **as data**, verifies the source commit, then generates all predicates
using `cmd/release-provenance` from the pinned workflow tree. It signs archives
and installers and attests provenance/SPDX before `Publication started`.

After the marker it assumes the existing Lambda role, checks that the target
version is absent, publishes the Docker file to the version tag, returns to the
artifacts role and pushes the public
OCI file with `skopeo --all --preserve-digests`. The pushed public index must
equal the handed-over index descriptor; both image records use the registry
digest, not a tar hash. Lambda publication also requires Docker v2 manifest,
Docker config and gzip layer media types and the original exported config
digest (binding the built entrypoint, architecture and labels). These are
structural checks, not proof of a live Lambda invocation.

The existing `GitHubActionsECRPushRole-<repository>` Lambda push role must permit
`ecr:DescribeImages` on that repository as well as its existing push actions.
The no-overwrite preflight calls this action before `skopeo copy`; only
`ImageNotFoundException` permits an absent version. AccessDenied and other
lookup failures stop publication without copying. Owners must verify this
permission on every affected push role before production rollout; this change
does not add IAM permissions or bypass the lookup. The committed
[push-role policy source](https://github.com/ductone/ops/blob/b11c494255fe6b2491dfd33264ea2e8841704a40/projects/container-registry/50-ecr/ecr.go#L1387-L1415)
already grants `ecr:DescribeImages` on `repoArn`; source inspection is not proof
that every deployed role is current. Live canary `.6` already
exercised the lookup on `GitHubActionsECRPushRole-baton-github-test`; the new
post-review canary repeats that permission check on its unchanged role.
Public signing precedes promotion and provenance
attestation. The job then creates signed unified checksums, generates/merges
and signs the manifest and uploads the existing S3 filenames and keys.

GitHub publication uses `gh` and the caller job token: the two Linux archives
plus two Darwin archives when `macos: true`, and a separate unsigned checksums
file covering exactly those enabled archives.
An existing release gains assets; equal assets are skipped and different
assets fail. New releases use the tag as title, verified notes as a file and
the prerelease flag captured by `determine-workflows-ref` (absent means false).
Signed dist checksums also cover the enabled Windows zip/MSI.

GitHub publication is the final publishing step. Homebrew formulas are neither
rendered nor included in handoffs; a handoff containing a formula is rejected
as an unexpected file. No job consumes the retired `RELENG_GITHUB_TOKEN`.
Homebrew formulas are generated by `baton-admin`, separately from the fleet
release workflow.

### record-registry-api

Records release metadata in the connector registry API:

- Reuses the exact manifest uploaded to S3
- Includes documentation and changelog data when present; commit entries that
  repeat a subject within a heading section (routine automation sweeps) are
  folded into one line with a count before the changelog is recorded
- Includes `config_schema.json` and `baton_capabilities.json` when present
- Sends release timestamp, commit SHA, and workflow run metadata
- Retries the record up to five times with doubling waits (10s to 80s) on
  transport errors, 5xx responses, 429, or a 400 whose message reports an
  upstream 5xx from the CDN; other 4xx responses fail immediately

### verify-release

Post-release validation (non-blocking):

- Validates all artifacts are accessible
- Verifies all attestations with cosign
- Logs in to Public ECR with the pull-only `GHA-PublicECRPull` role when the
  release includes a Docker image, so the image attestation pull is not
  subject to the anonymous rate limit
- Triggers Datadog notification on failure

## Security Properties

### Job authority and shared state

| Jobs | Explicit grants | Stored-secret exceptions |
| --- | --- | --- |
| validate-inputs | contents: read | Only tests whether the Windows licence and enabled Apple secrets exist |
| determine-workflows-ref | contents: read, actions: read | None |
| release-preflight, goreleaser-binaries, goreleaser-windows, goreleaser-docker | contents: read | Four Apple secrets in binaries; GoReleaser licence in Windows |
| publish-release-manifest | contents: write, actions: read, id-token: write | None |
| verify-release, record-registry-api | contents: read, id-token: write | None |
| notify-release-failure | contents: read, actions: read, checks: read | Datadog key |

`scripts/test-release-isolation.py` enumerates all ten jobs, exact grants and
secret sets, and rejects caller-code execution in OIDC jobs. It includes a
negative control per rule. `make test-scripts` also runs the inherited pin lint.

Release reads have no untrusted cross-run write channel:

- Checkouts use the runner-attested workflow SHA and event commit; checkout
  credentials are not persisted. Local nested actions are the workflow tree's
  CA guard and locked-tools action. Locked-tools' gon source checkout is pinned;
  third-party actions and their bundled dependencies are covered by commit pins.
- Artifact ids are bound to the same run/commit/producer/attempt. Fresh hosted
  jobs and isolated raw/staging directories have no shared workspace. There is
  no Actions cache, BuildKit cache import/export or QEMU image cache.
- QEMU and BuildKit helper images and default base images use the digest pins
  listed below and in `tools/image-locks.txt`. Caller-provided Dockerfiles remain
  untrusted build inputs confined to the non-OIDC build job.
- The Go module proxy/checksum database and upstream locked-tool download URLs
  are remote read inputs, not caller-writable release storage. Tool hashes are
  checked before extraction; module downloads use Go checksum validation.
- Concurrency is `release-${github.repository}-${inputs.tag}`, without
  cancellation. Different tags can race on public `latest`; the existing
  promotion command updates it as convenience metadata only. Neither signing
  nor manifest identity reads `latest`. Candidate tags include run and attempt.
- S3 release keys and version identity are no-overwrite. GitHub release assets
  are compared before an existing asset is skipped.
- Artifacts are readable by repository readers, not run-private. The Lambda
  archive contains only the compiled connector and public base-image content,
  no credentials or runtime configuration; its code is already available to
  these repository readers. Its seven-day downloadability is intentional.

The job token remains available implicitly to actions according to job grants;
the negative probes prove that caller-code jobs cannot obtain OIDC, not that
read-only GitHub access is absent. Apple authority is the explicit exception.

### Pinned Container Images

The default Dockerfile templates select immutable multi-architecture base-image
indexes. Buildx selects the target platform from each index; the Lambda build
continues to select Linux arm64. `tools/image-locks.txt` records each image
reference, index digest, and UTC resolution date. QEMU and the docker-container
BuildKit driver use pinned helper-image locks. Renovate managers track these
image references and `.github/actions/locked-tools/tool-locks.txt`.

Committed image references and digests:

| Image reference / lock line or distroless platform | Index / platform manifest digest |
| --- | --- |
| `gcr.io/distroless/static-debian13:nonroot` | `sha256:d62067879de890a1def9da0e7766b7d20810a5e5555cef8506b752437d7a3e88` |
| ↳ `linux/amd64` | `sha256:d4df213e27178b79e05ee2bdf8a23d8c54baab3b5a0dc083b039ad9929fa4219` |
| ↳ `linux/arm64/v8` | `sha256:8a198f3cf5e9b249577c18010ec18382a3e9f94a6e5676d57b1ff8438ae113e9` |
| ↳ `linux/arm/v7` | `sha256:38489751a0d2feecbe3b7a840d979e6c4db380558f15c61ee025f378b84b2cf3` |
| ↳ `linux/s390x` | `sha256:c63ef2a68c5ffa9bd31feaa573d606208c10d54b1bee2caf3c168dc5ddec78d9` |
| ↳ `linux/ppc64le` | `sha256:be4a6d22e53c1118d0c026dc08be71ec3f1954ae75f6e5ff4a10ce97b837ff80` |
| ↳ `linux/riscv64` | `sha256:0b160fd367891825201f06378982d59900bf35992cfcc453daf7449892d91226` |
| `public.ecr.aws/lambda/provided:al2023` | `sha256:2dc0f1f26731018b369932201d1dac295edd1730d1280f194486ae093ac39798` |
| `tonistiigi/binfmt:latest` | `sha256:400a4873b838d1b89194d982c45e5fb3cda4593fbfd7e08a02e76b03b21166f0` |
| `moby/buildkit:buildx-stable-1` | `sha256:cec9f139f45e93c5c69c60f8b07cfad9f43f4ef6b6a6cd917527fea5ff2e3dea` |

Distroless image-config creation times use the Unix epoch for reproducibility;
registry manifest metadata identifies publication time. The runtime base uses
the pinned Distroless index. Lambda uses the pinned AL2023 base; its certificate
bundle is independent of the Go 1.27.3-or-newer runtime's incident-key distrust.
Helper-image digest pins identify the exact QEMU and BuildKit code used by builds.

`scripts/check-image-locks.sh` checks repository Dockerfile `FROM` declarations
(including documented examples), helper driver image assignments, and YAML image
inputs for complete SHA-256 pins. The repository's pull-request workflow runs the
check and its isolated positive/negative fixture tests without release secrets.
Custom Dockerfiles in caller repositories are still the caller's responsibility.
Test sources under `scripts/test-*` are excluded; `FROM scratch` and `FROM <stage>` multi-stage forms fail closed unless explicitly annotated with `# image-locks: ignore` on the immediately preceding line for Dockerfiles (trailing comments are not allowed); shell/YAML annotations may be inline.

#### Updating Locks

`renovate.json` adds Dockerfile-template discovery and regex managers for image
locks, helper workflow inputs and setup script, the README's Java example, and tool locks.
Enable the Renovate app for this repository to activate these rules; configuration
alone does not grant the app access. Digest refreshes are grouped into reviewable
PRs, with no automerge. Image tags are retained as readable update channels, not
trusted build identities.
Tagless QEMU and BuildKit execution references are tracked against explicit
`latest` and `buildx-stable-1` update channels, respectively; refreshes replace
their digests without adding mutable tags to the execution references.

Neither Dependabot nor Renovate refreshes this repository's artifact SHA256
values automatically. Regex managers open draft version proposals for the
locked tools; each artifact entry still requires a matching URL and checksum.
Gon's `# gon-release <tag>` marker and source commit are tracked together
against `ConductorOne/gon` tags.

Tool lock entries keep each platform's version, artifact URL and SHA256 together;
installers reject a version/URL mismatch. Gon identifies source by immutable
commit. Image lock entries, templates and helper inputs use the same immutable
index digest, and the lock table records each selected reference and digest.

### Immutable S3 Release Objects

Versioned release objects are uploaded through S3 `PutObject` with
`If-None-Match: *`. Existing objects under
`releases/{org}/{release_storage_name}/{tag}/...` cause the release to fail
instead of being overwritten. When `release_storage_name` is not set, the
workflow uses the repository name, preserving the existing connector path.

### Public ECR Version Tags

Public ECR image publication writes a temporary candidate tag first. The
workflow compares that candidate digest to any existing version tag before
publishing the version tag. A matching digest is allowed; a different digest is
rejected. The `latest` tag is updated after the version check and is not used
in release identity data.

### Release Source Identity

Release jobs check out caller code by the caller event's `${{ github.sha }}`,
not by a mutable tag reference. `scripts/verify-release-checkout.sh` requires
both HEAD and `refs/tags/<tag>^{commit}` to equal that event SHA before building
or recording metadata. Peeling supports lightweight and annotated tags; a
missing tag, a moved tag, or an event SHA that is a tag object fails closed.
The same event commit remains in the provenance's resolved Git dependency.

Every GoReleaser invocation receives `GORELEASER_CURRENT_TAG` from the workflow input. This pins archive names, release metadata, and image digest files to the requested tag when multiple tags identify the same commit.

### Release Job Bootstrap

Nine release jobs first check out `_workflows` at `${{ job.workflow_sha }}`
with a SHA-pinned checkout action and `persist-credentials: false`. This fetch
necessarily precedes the guard and, like the runner's own action downloads,
authenticates to github.com with the job-scoped `GITHUB_TOKEN`
(actions/checkout requires a token); the token is not persisted, the host is not
behind the incident intermediates, and content integrity is bound to
`job.workflow_sha`. This read-only infrastructure checkout provides the
workflow's own action implementations and canonical lock; it does not execute
caller code.
The job then runs `./_workflows/.github/actions/ca-trust-guard` with its default
`enforce`/`true`/`true`/`fail` inputs. Six tool-using jobs next run
`./_workflows/.github/actions/locked-tools` with `id: tools`, before caller
checkout, release-commit verification, module requirements, and credentials.
The workflow uses no remote self-action SHA references: its workflow, local
actions, and lock come from the same checkout commit. The guard's measurements
and residual-client limits are documented in
[CA Trust Guard](../.github/actions/ca-trust-guard/README.md).

`notify-release-failure` is deliberately exempt: guard errors must not prevent
failure reporting. The job remains failure-only and does not install build
tools. `validate-inputs`, `determine-workflows-ref`, and `verify-release` need
the guard but no locked-tools installation.

| Tool-using job | `locked-tools` input |
| --- | --- |
| release-preflight | `go` |
| goreleaser-binaries | `go,gon,syft,goreleaser` |
| goreleaser-windows | `go,syft,goreleaser-pro` |
| goreleaser-docker | `go,goreleaser` |
| publish-release-manifest | `go` |
| record-registry-api | `go` |

The preflight `_workflows` checkout and local guard always run. Its
`go_source_hygiene || go_vulnerability_scan` condition applies to locked-tools,
caller checkout, source verification, and the module gate, so disabling both
optional checks does not download a Go toolchain.

Artifact downloads make at most five attempts against the same locked URL, each
with a 10-second connect limit and a 90-second total transfer limit. Between
attempts they wait 10, 30, 60 and 120 seconds: the worst case is **670 seconds per
failing tool** (five 90-second transfers plus 220 seconds of waits), before
verification/extraction. Each install step is capped by `timeout-minutes: 15`.
A `timeout-minutes` kill produces no next-action annotation.
Every completed download is checked against the locked hash before extraction;
a checksum mismatch is never retried and must be reported, not re-run.

Signing adds no retries or waits. Gon hooks run once in the macOS build.
Every cosign signature/attestation in the signer uses `run-once.sh`,
`--fulcio-auth-flow=token --oidc-provider=github-actions`; the retry wrapper is
not used by the release path. Existing AWS role-assumption settings are
unchanged (including the action's own retries).

Before `Publication started`, re-run **failed jobs only**: successful builds'
artifact ids remain reusable within retention. After that marker a person
must inspect Lambda ECR, Public ECR (version, candidate, latest, signatures
and attestations), S3 and GitHub first; never re-sign published
bytes. The signer rejects a rerun unless every earlier attempt has a complete,
settled job list and either an explicit skipped signer with no steps or a
failed signer with the complete expected workflow step inventory, a failure
before the marker, and every publication step explicitly skipped. Missing
signers, steps or terminal runner records, truncated/malformed history,
cancelled signers, and unknown publication status all fail closed. An HTTP
error also refuses recovery. The distinct `Publication started` step remains
the boundary; success there always blocks recovery.
There is no automatic release rerun. A fresh run is not permission to bypass
this recovery rule.

Tool-using jobs set `GOTOOLCHAIN=local` at job scope. Caller builds do not override
`GOFLAGS`, `GOPROXY`, or `GOSUMDB` at workflow/job scope, preserving Go's default
vendor/readonly mode selection and caller proxy configuration. The trusted gon
build retains its separate step-local module and checksum requirements.
Cosign and bundled-buildx/QEMU setup run after trust/tool bootstrap and before
their signing or AWS credentials.

### Pinned Release Action Custody

Review and organization Actions policy own action drift. Custody below describes
explicit inputs; job-scoped credentials remain available according to permissions.

`scripts/test-action-pins.py`, run by `make test-scripts`, parses every workflow
and action manifest with YAML source positions. Other-repository job and step
references, including subpaths, require full commit pins and same-line exact
release comments. Only the three existing `get-baton@v4` composite-action sites
are exempt; local paths remain local. Review checks release age and tag truth,
not the lint. CI runs for every workflow and action-manifest change.

Direct `run:` downloads (`curl`, `wget`, `Invoke-WebRequest`, and
`gh release download`) fail closed without review bound to the file, step, and
entire command content. The existing release-metadata API read is a separate,
content-hashed exception, not permission to install a tool. This bounded check
does not follow scripts: the locked installer checks digests before extraction,
while `actions/get-baton/get-baton.sh` remains outside this lint's coverage.

| Action | SHA | Which job | Custody / why retained instead of `run:` |
| --- | --- | --- | --- |
| actions/checkout | `3d3c42e5aac5ba805825da76410c181273ba90b1` (v7.0.1) | All jobs except notify-release-failure; locked-tools gon checkout | Job-scoped `GITHUB_TOKEN`; `persist-credentials: false`. Retained for authenticated, cross-platform checkout and credential cleanup rather than duplicating that lifecycle in shell. |
| actions/github-script | `3a2844b7e9c422d3c10d287c895573f7108da1b3` (v9.0.0) | Build probes, signer, record-registry-api | Job OIDC credentials; masked registry-audience token output. Retained for the Actions OIDC toolkit and output masking rather than reimplementing token exchange in shell. |
| sigstore/cosign-installer | `881c63bd87e38389154debd8331404ce7ca8a3ab` (v4.1.4) | publish-release-manifest, verify-release | Tool bootstrap in OIDC-enabled jobs; no explicit secret input. Both steps explicitly request cosign v2.6.6, not the installer's default v3. Retained for verified cross-platform cosign installation rather than replacing its bootstrap trust checks with a download command. |
| apple-actions/import-codesign-certs | `288b8ec97b82c66b6f2a6baaf7acc8dfbcbe331c` (v7.2.0) | goreleaser-binaries | Step inputs `APPLE_SIGNING_KEY_P12` and `APPLE_SIGNING_KEY_P12_PASSWORD`. The v7 action grants the Apple signing tools access (not arbitrary applications) and deletes its temporary keychain in the post step, after signing. Retained for that setup and cleanup lifecycle, which a single `run:` step would not preserve. |
| aws-actions/configure-aws-credentials | `45666896f5d8e0f10ae255413f3a4cdd03bdc8f5` (v6.3.1) | publish-release-manifest, verify-release | Exchanges job OIDC for scoped AWS role credentials. Retained for OIDC role assumption, credential masking and cleanup rather than a shell-owned credential lifecycle. |
| aws-actions/amazon-ecr-login | `7290e214a610b32bc0eef81748948b6d466a8783` (v2.2.0) | publish-release-manifest, verify-release | Job AWS credentials; registry authentication for publishing or pulling. Retained for registry login and post-job logout rather than leaving shell-created Docker authentication behind. |
| docker/setup-qemu-action | `99012661954931238ded8c8b007157a8430204e1` (v4.4.0) | goreleaser-docker | Digest-pinned binfmt setup with `cache-image: false` in a read-only, non-OIDC build job; no explicit secret input. Retained for supported-platform discovery and binfmt setup rather than duplicating the action's host integration in shell. |
| masci/datadog | `aadd4fb98a29438db71fae50c698cad8bc782ad3` (v2.0.7) | notify-release-failure | `DATADOG_API_KEY` (Datadog org write key), only step `with: api-key`; non-signing, notification only. Event-only job gated by `if: failure()`: it runs only after a release has already failed, so a notification outage cannot fail a good release. The event step does not use `continue-on-error`; the five-minute job timeout bounds notification work and is a behavioral limit, not action pinning. Retained for the isolated failure-event integration rather than adding API-key handling and event serialization to a shell step. Re-pin review: diff the action's tag-to-SHA source; re-pinning is manual (no Renovate tracking exists for workflow SHAs). |

The [N12 installer smoke recorded in #178](https://github.com/ConductorOne/github-workflows/pull/178)
verified the requested v2.6.6 release signature and installed `GitVersion: v2.6.6`
on Linux/ARM64 using the previous v3 installer pin. The v4 follow-up repeated
that smoke with the unmodified install script from
[`action.yml` at v4.1.4](https://github.com/sigstore/cosign-installer/blob/881c63bd87e38389154debd8331404ce7ca8a3ab/action.yml),
using `input_cosign_release=v2.6.6`, `runner_os=Linux`, `runner_arch=ARM64`,
and a temporary install directory without sudo. The installer exited 0 after
its bootstrap SHA and release-key digest checks and printed `Verified OK` for
the requested binary's signature. The installed binary reported:

```text
GitVersion:    v2.6.6
GitCommit:     75f97a8b8b2e018b75b53bf7ecfa1afce63a0213
Platform:      linux/arm64
```

This is installer compatibility evidence, not a production keyless release or
a native macOS/Windows execution.

### Release Token Boundaries

The signing job creates the caller repository's GitHub release and uploads its
archives using `${{ github.token }}`, with `contents: write` granted on that job
only. Build jobs retain `contents: read` and pass no explicit token to
GoReleaser. Checkout and github-script use the default read-only job token;
checkout never persists credentials. Existing release metadata reads already use the job token and
remain read-only. Top-level workflow permissions stay empty. The job token is
scoped to the caller repository and expires with the job; `contents: write` is
not asset-only and can still modify repository contents and tags while valid.

Before rollout, inventory every caller workflow's effective permissions.
A reusable workflow cannot elevate a read-only caller grant. The Go caller
template explicitly grants the permissions below; source alone does not prove
fleet rollout. Releases created with the job token do not trigger caller
`on: release` workflows; inventory callers for such workflows as part of the
rollout. Callers must permit `contents: write` and `id-token: write` for the
release call, plus `actions: read` and `checks: read` for existing workflow-run
and failure-annotation reads; do not broaden unrelated jobs. For example:

```yaml
jobs:
  release:
    permissions:
      contents: write
      id-token: write
      actions: read
      checks: read
    uses: ConductorOne/github-workflows/.github/workflows/release.yaml@v4
```

`RELENG_GITHUB_TOKEN` is retired; the organization secret was deleted on
2026-12-18. Do not create or pass it. This change removes its declarations from
`release.yaml` and `verify.yaml`. No release job references it, including
presence validation. Homebrew formulas are generated by `baton-admin`; this
workflow does not alter the tap repository's rules.

Adoption is held until the `baton-admin` caller change has merged and regenerated
callers have reached the fleet: no active default-branch caller may pass the
token. A caller passing an undeclared secret fails workflow validation. The
owner holds the merge until that condition is shown and moves `v4` afterward.
Re-running a release at an old tag whose caller still passes the token fails
validation; old tags are not re-run, a new tag is cut.

Offline tests check job-local permission and token wiring, including negative
controls for a read-only publishing job and a legacy-token GoReleaser regression.
They do not prove caller defaults or live uploads. Before rollout, run a
pre-release canary without a Homebrew token, verify GitHub assets,
then confirm that a deliberately read-only publishing grant rejects the upload.
Recovery refuses historical attempts whose signer step inventory includes the
removed Homebrew step; it never infers safety from a different workflow layout.

### Locked Release Tools

`.github/actions/locked-tools/tool-locks.txt` identifies tool versions, artifact
URLs and committed SHA256 values. The action-local Bash and PowerShell installers
fetch the selected URL, verify its hash **before extraction**, and check the
expected executable leaf before publishing PATH. They do not execute downloaded
binaries during extraction. The action's Go assertion and native gon build run
after verified installation. Release credentials are configured only after
tool installation and checks. Helper code checkouts use `job.workflow_sha`.

Artifact downloads use five retries with a two-second delay; curl retries all
errors, including stream failures. PowerShell uses its native retry count and
interval parameters. The committed SHA256 is still checked before extraction.

Go is installed once per tool-using job, with `GOTOOLCHAIN=local`. Each of the
six module gates invokes the checked-out action-local `verify-locked-go.sh`
after source verification and receives the installed action's identity:

- `EXPECTED_GO_VERSION`: `${{ fromJSON(steps.tools.outputs.versions || '{}').go }}`
- `EXPECTED_LOCK_SHA256`: `${{ steps.tools.outputs.lock_sha256 }}`
- `LOCK_PATH`: `${{ steps.tools.outputs.lock_path }}`

The empty-JSON expression is safe when optional tools are skipped: step
environments are evaluated before step conditions. It supplies no version
fallback; an executing gate with incomplete outputs fails closed.
The gate hashes the referenced lock to check identity but never parses its
versions; prepare owns the single-version sanity. Version equality and
readonly/offline `GOTOOLCHAIN=local go list -m` checks reject incompatible module
requirements. The action asserts the installed Go version itself; the workflow
does not duplicate standalone version gates or cache Go modules.

Artifact hashes identify the archives at the upstream release URLs.
[Go release metadata](https://go.dev/dl/?mode=json) provides the toolchain
checksums. Checksums and artifacts share upstream TLS origins; release
integrity uses the committed lock rather than a checksum fetched during the job.

Node.js 26.12.1 uses platform-specific archive locks with checksums from [SHASUMS256.txt](https://nodejs.org/dist/v26.12.1/SHASUMS256.txt).

The local `./_workflows/.github/actions/locked-tools`
composite action accepts a comma-separated `tools` list, an optional reviewed
`locks` file (default: the action's canonical lock), and `dest` (default:
`${{ runner.temp }}/locked-tools`). Invoke it before configuring release
credentials. Supported tools are `go`, `node`, `syft`, `goreleaser`,
`goreleaser-pro`, `gon`, and `minisign`; missing platform locks and unknown or
duplicate tool names fail closed. Requesting `gon` automatically adds Go,
installs/verifies it first, then builds the SHA-checked-out gon source with the
existing readonly-module/proxy/checksum-database constraints.
Node is supported on Linux amd64, macOS arm64, and Windows amd64. The Windows
installer verifies the ZIP hash before extraction, checks the nested
`node-v26.12.1-win-x64/node.exe` leaf, and publishes that package directory to PATH.

An empty `locks` input selects the action-local canonical lock inside prepare.
`dest` keeps its `runner.temp` metadata default: that context is available in
the caller on Linux, macOS, and Windows.

Outputs include each installed tool's version (`gon` reports its source commit),
a `versions` JSON object, `lock_sha256`, and absolute `lock_path` for provenance.
The path identifies the action-local canonical lock by default, or the actual
reviewed override used. The action verifies that lock bytes have not changed
between preparation, installation, and output publication; internal Go gates
receive the same expected version/path/hash. Each phase is a one-line script
call in the composite. See the [action contract](../.github/actions/locked-tools/README.md).

The action-local Go gate is environment-only. It consumes the installed
action's version and lock-identity outputs, not a version re-read from a
checkout lock or positional lockfile arguments. Canonical implementations
and the single lock reside under `.github/actions/locked-tools/`; forwarding
wrappers under `scripts/` are not supported.

| Tool / version | Lock platform | SHA256 or source commit | Committed artifact/source |
| --- | --- | --- | --- |
| goreleaser v2.13.3 | linux/amd64 | `4b66f2f78f78561330350651ade557b70328664718490f37834749073af21d20` | [Linux archive](https://github.com/goreleaser/goreleaser/releases/download/v2.13.3/goreleaser_Linux_x86_64.tar.gz) |
| goreleaser v2.13.3 | darwin/arm64 | `5516c37779efb3935d5b213cda3b0b9025ae94ddbcb51df6919acbcdef4194b0` | [Universal Darwin archive](https://github.com/goreleaser/goreleaser/releases/download/v2.13.3/goreleaser_Darwin_all.tar.gz) |
| goreleaser-pro v2.13.3 | windows/amd64 | `8f65fca431ae6aa083805c9287d4b98b7937d54649712f1185b0590ae02001de` | [Windows archive](https://github.com/goreleaser/goreleaser-pro/releases/download/v2.13.3/goreleaser-pro_Windows_x86_64.zip) |
| gon v0.2.10 | darwin/* | `f4c3f2be10a2ee8d50067d2c8a8828a14c83977c` (Git commit, not SHA256) | [Pinned source](https://github.com/ConductorOne/gon/commit/f4c3f2be10a2ee8d50067d2c8a8828a14c83977c) |
| syft v1.42.3 | linux/amd64 | `0d6be741479eddd2c8644a288990c04f3df0d609bbc1599a005532a9dff63509` | [Linux archive](https://github.com/anchore/syft/releases/download/v1.42.3/syft_1.42.3_linux_amd64.tar.gz) |
| syft v1.42.3 | darwin/arm64 | `d71ee7db2be0fe2e96f679fd9d69ef04274cc86c8604707797080a21070b3f32` | [Darwin archive](https://github.com/anchore/syft/releases/download/v1.42.3/syft_1.42.3_darwin_arm64.tar.gz) |
| syft v1.42.3 | windows/amd64 | `e1b9f4945aa64c2b34970bec617623d7f803d0661b48a50b966768b363322e2d` | [Windows archive](https://github.com/anchore/syft/releases/download/v1.42.3/syft_1.42.3_windows_amd64.zip) |
| go go1.27.5 | linux/amd64 | `174b28eaedab04ef98bf14ee72d24122d14f66fcde618c76028b61d9f88fff91` | [Linux toolchain](https://go.dev/dl/go1.27.5.linux-amd64.tar.gz) |
| go go1.27.5 | linux/arm64 | `6646f0fca41f88090aef3ebbfc2b93a80b33c329f16f8a140302809eea0ebbdb` | [Linux arm64 toolchain](https://go.dev/dl/go1.27.5.linux-arm64.tar.gz) |
| go go1.27.5 | darwin/arm64 | `fc3e42ad253316ca380b8c79650e5949a2070035240bcba14020400eef19d2b0` | [Darwin toolchain](https://go.dev/dl/go1.27.5.darwin-arm64.tar.gz) |
| go go1.27.5 | windows/amd64 | `d32fac0b088b92c35df5c230fd5e8a71f3b68c5196c5c53dd349cbcb989e1847` | [Windows toolchain](https://go.dev/dl/go1.27.5.windows-amd64.zip) |
| node v26.12.1 | linux/amd64 | `0fd1eb7770598f52a21995edf6ed35fc690400fa437c2386af329519e9143132` | [Linux package](https://nodejs.org/dist/v26.12.1/node-v26.12.1-linux-x64.tar.gz) |
| node v26.12.1 | darwin/arm64 | `1901d539912c02afa10d1cc126943a8855a7eedebe830119463470db5e6c59e8` | [Darwin package](https://nodejs.org/dist/v26.12.1/node-v26.12.1-darwin-arm64.tar.gz) |
| node v26.12.1 | windows/amd64 | `b3efd5c70cba3308ed46e7e699a9b8aac075bbc6b027fcb39c84c31acc25e2b4` | [Windows package](https://nodejs.org/dist/v26.12.1/node-v26.12.1-win-x64.zip) |
| minisign 0.12 | darwin/arm64 | `89000b19535765f9cffc65a65d64a820f433ef6db8020667f7570e06bf6aac63` | [macOS ZIP](https://github.com/jedisct1/minisign/releases/download/0.12/minisign-0.12-macos.zip) |

Gon builds natively from a pinned source commit with the verified Go toolchain.
The action checks out the exact source object, checks its Go requirement, and
requires `GOFLAGS=-mod=readonly`, `GOPROXY=https://proxy.golang.org` and
`GOSUMDB=sum.golang.org`. It records the resulting binary's SHA256.

Cosign v2.6.6 is installed by
`sigstore/cosign-installer@881c63bd87e38389154debd8331404ce7ca8a3ab` (v4.1.4).
That action verifies its bootstrap binary against hashes embedded in the
pinned action and verifies other requested versions by signature. The
failure-only Datadog action is also commit-pinned.

Buildx is never downloaded: `scripts/setup-release-buildx.sh` prints the
runner-bundled plugin's version, fails if it is absent, and creates a builder
with `moby/buildkit@sha256:cec9f139f45e93c5c69c60f8b07cfad9f43f4ef6b6a6cd917527fea5ff2e3dea`.
QEMU uses `tonistiigi/binfmt@sha256:400a4873b838d1b89194d982c45e5fb3cda4593fbfd7e08a02e76b03b21166f0`
with image caching disabled.
The setup-buildx action was not retained because even `install: false` can
download a plugin when the runner's plugin is unavailable.


### Keyless Signing

All signatures use Sigstore's keyless signing:

- No long-lived keys to manage or rotate
- Identity based on GitHub Actions OIDC token
- Signatures recorded in Rekor transparency log
- Signing and attestation run once through `scripts/run-once.sh`; repeating
  a published signature/attestation is not harmless recovery

Each archive, MSI installer, and the unified checksums file is signed with
`cosign sign-blob --bundle <file>.sigstore.json --new-bundle-format`. The bundle
contains the signature, certificate, and transparency-log proof; new releases
do not produce per-file `.sig` or `.cert` sidecars. Each asset's `signatureHref`
names that bundle and `certificateHref` is unset. The manifest's own bundle
and detached pair, provenance/SBOM bundles, and image signing/attestation are
unchanged.

### Provenance Attestations

#### Build type v2

`cmd/release-provenance` generates all SLSA v1 predicates, including unified
checksums, before signing. Cosign binds the subject after computing its digest.

| Field | Trusted origin |
| --- | --- |
| `buildDefinition.buildType` | This document's `#build-type-v2` URL |
| `externalParameters` | All sixteen typed `inputs` (including boolean `macos`), plus `github.repository` and `github.ref` |
| Caller resolved dependency | `verify-release-checkout.sh`'s `commit_sha`, never a builder declaration |
| Workflow resolved dependency / builder id | `job.workflow_sha`; existing builder-id URI shape |
| `internalParameters.buildJobs` | Workflow constants: producer job id, runner label selected by trusted inputs, `identityToken: false`; binaries/checksums name the actual macOS or Linux runner; checksums list enabled archive producers |
| `runDetails.metadata.invocationId` | Signing job's run id and attempt |

There is no build-supplied source commit, timestamp, event name or runner OS.
The SBOM predicate is an untrusted build claim bound to its archive, not an
independent signer observation.

### SBOM Attestations

Software Bill of Materials (SPDX format) for each binary:

- Generated by Syft during build
- Signed as in-toto attestation
- Links SBOM to the specific artifact

### Windows MSI Installers

MSI installers are built using WiX Toolset with GoReleaser Pro:

- **UpgradeCode:** Deterministic UUID v5 generated from repository name, ensuring consistent upgrade behavior across versions
- **Default template:** Installs to `C:\Program Files\ConductorOne\<connector>` and adds to PATH
- **Custom templates:** Connectors can provide custom WXS via `msi_wxs_path` input for Windows Service, registry keys, etc.

The MSI uses a WiX-compatible version format (`x.x.x.0`) since WiX doesn't support semver prerelease suffixes.

Both Windows zip and MSI have:
- Cosign signature bundles (`.sigstore.json`)
- SLSA provenance attestations
- SBOM attestations

Windows artifacts have Sigstore signatures, not Windows Authenticode signatures.

### Verification

Anyone can verify artifacts using cosign:

```bash
# Expected caller/source repository (not the shared workflow repository)
REPOSITORY=ConductorOne/baton-foo

# Verify an archive (the same command verifies the checksums file)
cosign verify-blob \
  --bundle artifact.zip.sigstore.json \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity-regexp '^https://github\.com/ConductorOne/github-workflows/\.github/workflows/release\.yaml@refs/tags/v4$' \
  --certificate-github-workflow-repository "$REPOSITORY" \
  artifact.zip

# Verify binary provenance
cosign verify-blob-attestation \
  --bundle artifact.provenance.sigstore.json \
  --type https://slsa.dev/provenance/v1 \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity-regexp '^https://github\.com/ConductorOne/github-workflows/\.github/workflows/release\.yaml@refs/tags/v4$' \
  --certificate-github-workflow-repository "$REPOSITORY" \
  artifact.zip

# Verify image provenance
cosign verify-attestation \
  --type https://slsa.dev/provenance/v1 \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity-regexp '^https://github\.com/ConductorOne/github-workflows/\.github/workflows/release\.yaml@refs/tags/v4$' \
  --certificate-github-workflow-repository "$REPOSITORY" \
  public.ecr.aws/conductorone/baton-foo@sha256:abc123
```

### Certificate Identity

All attestations are signed with a certificate containing:

- **Issuer:** `https://token.actions.githubusercontent.com`
- **Identity:** `https://github.com/ConductorOne/github-workflows/.github/workflows/release.yaml@refs/tags/v4`
- **GitHub workflow repository:** the caller repository, e.g. `ConductorOne/baton-foo`

Verification requires the issuer, exact anchored workflow identity, and expected
caller/source repository. The workflow identity alone proves **"built by the
release workflow"**, not **"released by this repository"**: another repository can
invoke the same shared workflow. Every verification uses
`--certificate-github-workflow-repository <owner>/<repository>` to reject a
certificate from a different source repository. The release job passes the
trusted run context `${{ github.repository }}` as `EXPECTED_REPOSITORY`; the
validator never takes this expectation from the downloaded manifest or the
`release_storage_name` alias. CLI callers default to their `ORG/REPO` argument.

The `determine-workflows-ref` job enforces the workflow-ref and caller-repository
policy before any publishing job runs. The `verify-release` job also passes the
runner-attested `${{ job.workflow_ref }}` as `EXPECTED_WORKFLOW_REF` to the
artifact validator. Ordinary callers must use
`ConductorOne/github-workflows/.github/workflows/release.yaml@refs/tags/v4`;
the validator independently rejects branch, SHA, and other tag refs before
fetching the manifest or artifacts for post-publish verification.
Only the exact test-lane caller repository `ConductorOne/baton-github-test` may
use a different ref of that same shared release workflow. The validator
regex-escapes and anchors the expected identity for both lanes; a storage-name
alias, lookalike repository, or different owner cannot select the test lane.
CLI callers default to the production v4 ref; verifying a test-lane release
requires its `ORG/REPO` and an explicit `EXPECTED_WORKFLOW_REF` for the reviewed
workflow ref. Issuer and caller repository checks remain mandatory for every
verification, including test releases.

## Directory Structure

```
$GITHUB_WORKSPACE/
├── _caller/              # Connector repo checkout
│   └── dist/             # GoReleaser output, attestation bundles
└── _workflows/           # github-workflows repo checkout
    ├── _generated/       # Generated configs (goreleaser, gon, predicate)
    ├── _output/          # Final manifest and signatures
    ├── templates/        # Source templates
    └── cmd/              # Go commands
```

## S3 File Structure

```
releases/{org}/{release_storage_name}/{tag}/
├── manifest.json
├── manifest.json.sig
├── manifest.json.cert
├── manifest.json.sigstore.json
├── baton-foo_1.0.0_checksums.txt
├── baton-foo_1.0.0_checksums.txt.sigstore.json
├── baton-foo_1.0.0_checksums.txt.provenance.sigstore.json
├── baton-foo-v1.0.0-darwin-arm64.zip
├── baton-foo-v1.0.0-darwin-arm64.zip.sigstore.json
├── baton-foo-v1.0.0-darwin-arm64.zip.provenance.sigstore.json
├── baton-foo-v1.0.0-darwin-arm64.zip.sbom.sigstore.json
├── baton-foo-v1.0.0-linux-amd64.tar.gz
├── baton-foo-v1.0.0-linux-amd64.tar.gz.sigstore.json
├── baton-foo-v1.0.0-linux-amd64.tar.gz.provenance.sigstore.json
├── baton-foo-v1.0.0-linux-amd64.tar.gz.sbom.sigstore.json
├── baton-foo-v1.0.0-windows-amd64.zip
├── baton-foo-v1.0.0-windows-amd64.zip.sigstore.json
├── baton-foo-v1.0.0-windows-amd64.zip.provenance.sigstore.json
├── baton-foo-v1.0.0-windows-amd64.zip.sbom.sigstore.json
├── baton-foo_v1.0.0_windows_amd64.msi
├── baton-foo_v1.0.0_windows_amd64.msi.sigstore.json
├── baton-foo_v1.0.0_windows_amd64.msi.provenance.sigstore.json
├── baton-foo_v1.0.0_windows_amd64.msi.sbom.sigstore.json
└── ...
```

## Testing Changes

### Repository CI

`.github/workflows/ci.yaml` runs repository-owned Go vet/tests, `make test-scripts`,
and ShellCheck for relevant pull requests and pushes to `main`, with read-only
contents permission and no secrets. The reusable `verify.yaml` remains scoped
to connector callers. Real image-pin enforcement stays in the existing
`general-pr-review.yaml` image-locks job rather than adding a duplicate CI job.

CI installs ShellCheck and script-test dependencies through Ubuntu 24.04 apt.
The tests select apt's Python/jq `yq` ahead of the runner's different `yq`.
`bash scripts/lint-shell.sh` checks every repository Bash source, including
action implementations, guard scripts, tests and repository helper entrypoints.
Local lifecycle fixtures also verify connector failure propagation without
calling a live connector.

### Test Repositories

Use test connectors for validation:

- `ConductorOne/baton-github-test` - The only caller permitted to test branch,
  SHA, or non-v4 tag refs; supports default and custom WXS template testing
  (via `msi_wxs_path` at `ci/app.wxs`).
- `ConductorOne/baton-runner` - Custom WXS template testing on the production
  `refs/tags/v4` workflow only; it cannot test workflow branch or SHA refs.

### Testing Process

1. Make workflow changes on a branch
2. Point `ConductorOne/baton-github-test` at your branch:
   ```yaml
   uses: ConductorOne/github-workflows/.github/workflows/release.yaml@your-branch
   ```
3. Create a test release on `ConductorOne/baton-github-test` via UI
4. Wait for workflow to complete
5. Validate outputs:
   ```bash
   EXPECTED_WORKFLOW_REF='ConductorOne/github-workflows/.github/workflows/release.yaml@refs/heads/your-branch' \
     ./scripts/validate-release-artifacts.sh ConductorOne/baton-github-test v0.1.xxx
   ```

### Local Tool and Source Integrity Checks

`python3 scripts/test-tool-integrity.py` exercises verified archive extraction,
tampered hashes failing before extraction/PATH changes, stale version/URL and
duplicate locks, newer or malformed Go requirements, the source-locked gon
build gates, bundled-buildx failure, and event-SHA checks with both lightweight
and annotated tags. It also checks workflow credential ordering. These are
deterministic local fixtures, not deployed macOS or Windows proof.
Repository CI additionally runs the single Windows Node installer fixture on
`windows-latest`, using real ZIP/hash/extraction/leaf checks and a shadowed
download command, without release secrets. This is native fixture proof, not a
deployed Windows release or signing test.

Before release adoption, run canaries on `ConductorOne/baton-github-test`:
mutate one artifact hash at a time for GoReleaser and Syft and require the
installer to fail before credentials or binary invocation; mutate the gon
source commit and require checkout/verification to fail before certificates.
Run positive lightweight and annotated tag releases with correct locks and
validate the published artifacts with `scripts/validate-release-artifacts.sh`.
Real platform runs, including PowerShell extraction and native macOS gon
compilation/signing, remain mandatory integration evidence.

### Local Windows Hook Checks

`make test-scripts` includes `python3 scripts/test-windows-pre-build-script.py`.
It uses the real workflow Bash steps and `envsubst`, with `yq` for YAML queries:
empty input must match the frozen pre-hook config fixture byte-for-byte; opted-in
scripts must render the expected command; unsafe and missing paths must fail.
The fixture hook also checks the caller working directory, release-tag
forwarding, and command failure propagation without compiling or publishing.
These are local fixture checks, not a deployed Windows release proof.

`python3 scripts/test-safe-relative-path.py` additionally compares the shared
predicate and every workflow/render call site's exit status and diagnostic bytes
against the previous Bash rules, including extra-file trimming and empty guards.

### Validation Script

The `scripts/validate-release-artifacts.sh` script validates:

- Manifest structure and version match
- All binary assets are downloadable
- Provenance and SBOM attestations exist and verify
- ECR Public image attestations (if present)
- Manifest signature (if present)

```bash
./scripts/validate-release-artifacts.sh ORG/REPO VERSION
```

Exit codes: `0` = all passed, `1` = failures

Per-file verification follows the manifest: a `signatureHref` ending in
`.sigstore.json` requires bundle verification; detached `.sig` plus
`certificateHref` references still use detached verification. A declared bundle
that is missing or invalid fails without trying a detached pair. The same
workflow identity and repository checks apply to both forms and to the
manifest, provenance, SBOM, and image attestations.

`bash scripts/test-validate-release-artifacts.sh` covers both forms, missing
and invalid bundles without fallback, every verification's identity/repository
flags, and retry counts. `python3 scripts/test-per-file-bundles.py` exercises the
manifest generators and upload steps against a complete local release fixture.
For the real cosign v2.6.6 compatibility/repository-negative smoke, run
`COSIGN_BIN=/path/to/cosign bash scripts/test-per-file-bundles-real.sh`.

Each cosign verification is retried on failure, three attempts with a 10 s
then 20 s wait by default (`COSIGN_VERIFY_ATTEMPTS`, `COSIGN_VERIFY_DELAY`),
since Rekor and the certificate transparency log time out and rate-limit
under load. cosign's stderr from the final attempt is printed under a failed
check.

### Manual Verification

```bash
# Use a release built by the pinned v4 workflow.
VERSION=vX.Y.Z
ARTIFACT="baton-foo-${VERSION}-darwin-arm64.zip"
BASE="https://dist.conductorone.com/releases/ConductorOne/baton-foo/${VERSION}"
curl -fLO "$BASE/$ARTIFACT"
curl -fLO "$BASE/$ARTIFACT.provenance.sigstore.json"

cosign verify-blob-attestation \
  --bundle "$ARTIFACT.provenance.sigstore.json" \
  --type https://slsa.dev/provenance/v1 \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity-regexp '^https://github\.com/ConductorOne/github-workflows/\.github/workflows/release\.yaml@refs/tags/v4$' \
  --certificate-github-workflow-repository ConductorOne/baton-foo \
  "$ARTIFACT"
```

### MSI Installation Testing

Test the MSI installer on an actual Windows machine:

1. Download MSI from S3:
   ```powershell
   curl -LO "https://dist.conductorone.com/releases/ConductorOne/baton-runner/vX.Y.Z/baton-runner_vX.Y.Z_windows_amd64.msi"
   ```

2. Install and verify:
   - Double-click MSI or run `msiexec /i baton-runner_vX.Y.Z_windows_amd64.msi`
   - Check installation path: `C:\Program Files\ConductorOne\baton-runner\`
   - Verify PATH includes installation directory
   - Run `baton-runner --help` from new terminal

3. Test upgrade scenario:
   - Install older version first
   - Install newer version over it
   - Verify clean upgrade (no duplicate entries, old version removed)

4. Test uninstall:
   - Uninstall via Settings > Apps or `msiexec /x`
   - Verify files removed from Program Files
   - Verify PATH entry removed

5. Verify UpgradeCode consistency:
   - UpgradeCode is deterministic UUID v5 from repository name
   - Must be identical across all versions for upgrades to work

### Common Issues

- **Cosign version:** Ensure using latest cosign (`cosign version`)
- **MSI UpgradeCode:** If upgrades don't work, verify UpgradeCode is consistent across versions

## Platform Limitations

- Windows artifacts use Sigstore signatures and do not include Windows Authenticode signatures.
- Windows build and toolchain targets use amd64; Windows ARM64 is not supported.
- Windows Service installers require a caller-provided custom WXS template.
