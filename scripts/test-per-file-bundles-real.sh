#!/usr/bin/env bash
# Network-backed compatibility smoke using public, already signed release files.
# No signing credentials, new signatures, or disabled verification checks.
set -euo pipefail

cosign_bin="${COSIGN_BIN:-cosign}"
"$cosign_bin" version 2>&1 | grep -Eq 'GitVersion:[[:space:]]+v2\.6\.6$'
tmp_dir="$(mktemp -d)"
trap 'rm -rf "$tmp_dir"' EXIT
base="https://dist.conductorone.com/releases/ConductorOne/baton-okta/v0.7.1"
identity='^https://github\.com/ConductorOne/github-workflows/\.github/workflows/release\.yaml@refs/tags/v4$'

for name in baton-okta-v0.7.1-linux-amd64.tar.gz baton-okta_0.7.1_checksums.txt; do
  for suffix in '' .sig .cert; do
    curl -fsSL --retry 3 "$base/$name$suffix" -o "$tmp_dir/$name$suffix"
  done
  # Convert an existing detached signature to the new protobuf bundle. This
  # retrieves its existing Rekor entry; it does not sign or upload anything.
  "$cosign_bin" bundle create \
    --artifact "$tmp_dir/$name" \
    --signature "$tmp_dir/$name.sig" \
    --certificate "$tmp_dir/$name.cert" \
    --out "$tmp_dir/$name.sigstore.json"
  jq -e '.mediaType == "application/vnd.dev.sigstore.bundle+json;version=0.3"' "$tmp_dir/$name.sigstore.json" >/dev/null

  for form in detached bundle; do
    if [[ "$form" == bundle ]]; then
      signature_args=(--bundle "$tmp_dir/$name.sigstore.json")
    else
      signature_args=(--signature "$tmp_dir/$name.sig" --certificate "$tmp_dir/$name.cert")
    fi
    verify_args=(verify-blob "${signature_args[@]}"
      --certificate-oidc-issuer https://token.actions.githubusercontent.com
      --certificate-identity-regexp "$identity")
    "$cosign_bin" "${verify_args[@]}" \
      --certificate-github-workflow-repository ConductorOne/baton-okta "$tmp_dir/$name"
    if "$cosign_bin" "${verify_args[@]}" \
      --certificate-github-workflow-repository ConductorOne/not-baton-okta "$tmp_dir/$name" \
      >"$tmp_dir/wrong-repository.log" 2>&1; then
      echo "wrong repository accepted: $name ($form)" >&2
      exit 1
    fi
    # Prove this is a repository-policy rejection, not an unrelated failure.
    grep -Eiq 'repository.*(mismatch|expected|match)|expected.*repository' "$tmp_dir/wrong-repository.log"
    echo "Verified $name ($form); wrong source repository rejected"
  done
done
