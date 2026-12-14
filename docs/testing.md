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

For live acceptance, use a throwaway branch off `main` in
`ConductorOne/baton-github-test`, point its reusable-workflow caller at the
implementation branch and push fresh `v0.0.1-test.gw6.N` tags. Do not move a tag.
Delete only the throwaway branch to restore the caller; retain tagged source,
run/artifact ids and published lane evidence. Never change `v4` in a rehearsal.

Record these outcomes separately:

1. Hidden catalog candidate recorded; original filenames and all enabled
   bundles verified under the branch identity. Decode provenance: all fifteen
   inputs, verified source commit, workflow SHA and signer attempt must match.
   GitHub's unsigned checksums cover exactly its four archives; signed dist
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
latest/signatures/attestations), S3, GitHub and Homebrew before deciding recovery.
The signer refuses a rerun after any earlier attempt passed the marker. Nothing
published may be signed again. There is no automatic signer rerun.
