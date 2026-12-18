# Release build/sign split acceptance

Run `make test` and `make docs`. `test-release-handoff.py` refuses tampering,
missing files (including omission from both payload/list), unknown/false fields,
duplicates, unsafe paths, links and mismatched enabled sets. Public OCI fixtures
also refuse missing, duplicated and misassociated per-platform attestations,
ordinary image layers posing as attestations, missing SPDX/SLSA predicates,
predicate annotation/type mismatches and conflicting statement subjects.
The positive fixture models BuildKit's OCI-subject binding with empty in-toto
subjects; fixture SBOM/provenance contents remain untrusted claims.
The signer fixture in `test-per-file-bundles.py` exercises actual pinned-tree
signing/finalization scripts with fake cosign/AWS, then checks every uploaded
manifest URL and the signed checksums set. This is fixture evidence, not
keyless/provider proof.

`test-release-boundary.py` executes the workflow's recovery gate with complete
pre-publication failures and explicit skipped signers, and refuses missing
steps/signers, truncated job lists, malformed responses, cancelled signers,
completed publication and API errors before artifact access. Its inventory
check keeps the recovery protocol aligned with the pinned signer steps.
`test-release-handoff.py` runs `verify-all` across all thirty-two enabled-option
combinations and checks that partial failures never emit trusted image results.
`test-release-publication.py` checks reuse of those results, refuses a mismatched
local OCI digest before any copy, retains pushed/registry digest mismatch
checks, and proves that AccessDenied from the Lambda `ecr:DescribeImages`
lookup also prevents copying. Tar transport fixtures refuse compression,
noncanonical path aliases and excessive entry counts, while allowing one
leading `./`. The recovery tests also load a sanitized real failed-attempt
Jobs API response from canary `.6`, retaining its actual step inventory and
post-action numbering; no compatibility relaxation was needed.
`test-sign-release-files.py` compiles the real provenance helper once, exercises
all four producer predicates, and stubs cosign for archive signing.

For live acceptance, use a throwaway branch off `main` in
`ConductorOne/baton-github-test`, point its reusable-workflow caller at the
implementation branch and push fresh `v0.0.1-test.gw6.N` tags. Do not move a tag.
Delete only the throwaway branch to restore the caller; retain tagged source,
run/artifact ids and published lane evidence. Never change `v4` in a rehearsal.

Record these outcomes separately:

1. Hidden catalog candidate recorded; original filenames and all enabled
   bundles verified under the branch identity. Decode provenance: all sixteen
   inputs, verified source commit, workflow SHA and signer attempt must match.
   GitHub's unsigned checksums cover exactly its enabled archives; signed dist
   checksums cover every enabled archive and installer.
2. Four build jobs' negative OIDC probes pass; signer positive control passes.
   Windows hook and Docker RUN execution stay only in non-OIDC build jobs.
3. Tamper/mismatch/false-field tests refuse before signing/publication.
   Exercise both enabled and disabled producer combinations. Negative controls
   for each isolation rule run in `make test-scripts` alongside the pin lint.
4. Fail the signer before `Publication started`, then re-run **failed jobs
   only** and compare successful build artifact ids, not signature bytes.
   Never use this experiment after the publication marker.
5. Compare Lambda's raw manifest/config/layer media types, arm64 architecture
   and entrypoint to a baseline. Labels must name the current version, source
   commit and build time. Compare the ECR digest with the signed manifest.

## macOS input acceptance (G-1)

Use fresh `v0.0.1-test.g1.N` tags on the throwaway caller branch.

- Set `lambda`, `docker`, `msi`, and `macos` false and omit all four
  Apple secrets and the retired `RELENG_GITHUB_TOKEN`. Confirm the binaries job
  runs on Linux with no gon or Apple steps; exactly two Linux archives reach
  GitHub and dist with checksums/evidence, and the registry records the release.
- Leave `macos` at its default true and retain the Apple secrets. Confirm the
  existing four-archive layout and Apple signing.
- With `macos: true`, omit Apple secrets: validation must fail before builds
  or publication.
- Leave `brew` at its compatibility default true and omit the retired token in
  both layouts. Neither Homebrew input nor the token may affect the release.
  GitHub releases use the publishing job's own `GITHUB_TOKEN`; Homebrew formulas
  are generated separately by `baton-admin`. No formula is rendered or handed
  off by this workflow, and an injected formula is rejected during verification.
- Decode binaries and checksums provenance in both successful layouts:
  all sixteen inputs and the actual binary runner must match the invocation.
- Offline `test-release-macos.py`, handoff, publication, provenance, isolation
  and token tests cover both layouts, missing credentials and false macOS claims.

## Archive SBOM regression

`python3 scripts/test-catalog-release-archive.py` executes the rendered Linux,
Darwin and Windows archive hooks from GoReleaser's `dist` working directory
with a stub Syft. It checks unchanged bytes, source names, document destinations,
file-metadata settings, cleanup and failure propagation.

For the real-tool smoke, put Go on `PATH` and run:

```bash
SYFT_ARCHIVE_SMOKE=/absolute/path/to/checksum-verified/syft \
  python3 scripts/test-catalog-release-archive.py
```

Use the locked Syft version (1.42.3). The test builds an offline Go executable
with a local module dependency, packages it in `.tar.gz` and `.zip` archives
whose names contain `.brew1`, then scans each rendered archive hook three times.
SPDX must retain the original archive name and checksum and include the Go
dependency and standard library. Remote license lookup is disabled only for the
synthetic fixture; production keeps `--enrich all`. This proves actual
archive-content discovery, not remote enrichment or merely a zero exit code.
Without `SYFT_ARCHIVE_SMOKE`, this real-tool test
is explicitly skipped; it is not provider or deployed release acceptance.
A fresh authorized canary is still needed to exercise hosted GoReleaser,
Apple/Windows tooling, handoffs and publication end to end.

## Needs-driver: live Lambda execution (merge gate)

Publishing an image and matching its registry digest does **not** prove it runs
in Lambda. An authorized human must create/invoke a Lambda function in a
non-customer account with c1's address form:

`<configured-account>.dkr.ecr.<region>.amazonaws.com/<repository>@sha256:<hex>`

The resolved Lambda image digest must equal the signed manifest's Lambda
digest. Retain create/configuration/invocation evidence without credentials or
customer data. If that account access is unavailable, report **needs-driver**;
this remains a merge gate, not a skipped-success test. The implementer must not
configure new credentials, expand role access or substitute a local Docker run.

## Recovery

Before publication, successful handoffs survive for seven days. If expired,
start a fresh release run only after inspecting whether any publication occurred.
After `Publication started`, inspect Lambda and Public ECR (candidate/version/
latest/signatures/attestations), S3 and GitHub before deciding recovery.
The signer refuses a rerun after any earlier attempt passed the marker or when
complete history cannot establish that publication did not begin. Only an
explicit skipped signer or a complete pre-publication failure can recover;
missing history and cancelled signers require inspection, not an automatic
retry. Nothing published may be signed again. There is no automatic signer rerun.
