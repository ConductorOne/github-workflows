#!/usr/bin/env bash
# Verified files are data, never shell/configuration. Run from the pinned workflow tree.
set -euo pipefail
: "${VERIFIED_ROOT:?}" "${RELEASE_INPUTS:?}" "${VERIFIED_COMMIT:?}" "${WORKFLOW_COMMIT:?}"
mkdir -p _output/predicates
for producer in binaries windows docker checksums; do
  go run ./cmd/release-provenance -producer "$producer" > "_output/predicates/$producer.json"
done
for producer in binaries windows; do
  if [[ "$producer" == windows && "$MSI_ENABLED" != true ]]; then continue; fi
  for artifact in "$VERIFIED_ROOT/$producer/"*.zip "$VERIFIED_ROOT/$producer/"*.tar.gz "$VERIFIED_ROOT/$producer/"*.msi; do
    [[ -f "$artifact" ]] || continue
    bash ./scripts/run-once.sh cosign sign-blob --yes \
      --fulcio-auth-flow=token --oidc-provider=github-actions \
      --bundle "$artifact.sigstore.json" --new-bundle-format "$artifact"
    bash ./scripts/run-once.sh cosign attest-blob --yes \
      --fulcio-auth-flow=token --oidc-provider=github-actions \
      --predicate "_output/predicates/$producer.json" --type slsaprovenance1 \
      --bundle "$artifact.provenance.sigstore.json" "$artifact" > /dev/null
    bash ./scripts/run-once.sh cosign attest-blob --yes \
      --fulcio-auth-flow=token --oidc-provider=github-actions \
      --predicate "$artifact.sbom.json" --type https://spdx.dev/Document \
      --bundle "$artifact.sbom.sigstore.json" "$artifact" > /dev/null
  done
done
