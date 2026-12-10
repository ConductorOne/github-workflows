#!/usr/bin/env bash
# Exercises validate-release-artifacts.sh's cosign retry against stubbed
# cosign and curl binaries placed ahead of the real ones on PATH.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

tmp_dir="$(mktemp -d)"
trap 'rm -rf "$tmp_dir"' EXIT

stub_dir="${tmp_dir}/bin"
mkdir -p "$stub_dir"

# Archive, checksums, and image: seven cosign verifications per run (two
# signatures, two provenance, one SBOM, one image attestation, one manifest).
manifest="${tmp_dir}/manifest.json"
cat > "$manifest" <<'MANIFEST'
{
  "semver": "v1.2.3",
  "assets": {
    "linux-amd64": {
      "href": "https://dist.conductorone.com/releases/ConductorOne/example/v1.2.3/example-v1.2.3-linux-amd64.tar.gz",
      "signatureHref": "https://dist.conductorone.com/releases/ConductorOne/example/v1.2.3/example-v1.2.3-linux-amd64.tar.gz.sigstore.json"
    },
    "checksums": {
      "href": "https://dist.conductorone.com/releases/ConductorOne/example/v1.2.3/example_1.2.3_checksums.txt",
      "signatureHref": "https://dist.conductorone.com/releases/ConductorOne/example/v1.2.3/example_1.2.3_checksums.txt.sigstore.json"
    }
  },
  "images": {"ecrPublic": {"uri": "public.ecr.aws/conductorone/example@sha256:fixture"}}
}
MANIFEST

# curl stub: every fetch succeeds; -o writes the manifest for manifest.json
# and a placeholder for everything else.
cat > "${stub_dir}/curl" <<'FAKE_CURL'
#!/usr/bin/env bash
out=""
url=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    -o) out="$2"; shift 2 ;;
    -*) shift ;;
    *) url="$1"; shift ;;
  esac
done
printf '%s\n' "$url" >> "$FAKE_CURL_URLS"
if [[ -n "${FAKE_MISSING_SUFFIX:-}" && "$url" == *"$FAKE_MISSING_SUFFIX" ]]; then
  exit 22
fi
if [[ -n "$out" ]]; then
  case "$url" in
    *manifest.json) cat "$FAKE_MANIFEST" > "$out" ;;
    *) printf 'stub\n' > "$out" ;;
  esac
fi
exit 0
FAKE_CURL

# cosign stub: counts calls, fails the first FAKE_COSIGN_FAIL_FIRST of them
# with a Rekor-style error on stderr, succeeds afterwards.
cat > "${stub_dir}/cosign" <<'FAKE_COSIGN'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$FAKE_COSIGN_ARGS"
args=("$@")
for ((i=0; i<${#args[@]}; i++)); do
  if [[ "${args[i]}" == "--certificate-github-workflow-repository" ]]; then
    [[ "${args[i+1]}" == "${FAKE_CERT_REPOSITORY:-ConductorOne/example}" ]] || exit 2
    repository_found=true
  fi
  if [[ "${args[i]}" == "--certificate-identity-regexp" ]]; then
    identity="${FAKE_CERT_IDENTITY:-https://github.com/ConductorOne/github-workflows/.github/workflows/release.yaml@refs/tags/v4}"
    [[ "$identity" =~ ${args[i+1]} ]] || exit 2
    identity_found=true
  fi
done
[[ "${repository_found:-false}" == true && "${identity_found:-false}" == true ]] || exit 2
n=0
if [[ -f "$FAKE_COSIGN_CALLS" ]]; then
  n="$(cat "$FAKE_COSIGN_CALLS")"
fi
n=$((n + 1))
printf '%s\n' "$n" > "$FAKE_COSIGN_CALLS"
if [[ -n "${FAKE_INVALID_BUNDLE:-}" && "$*" == *"$FAKE_INVALID_BUNDLE"* ]]; then
  echo "Error: invalid bundle" >&2
  exit 1
fi
if [[ "$n" -le "${FAKE_COSIGN_FAIL_FIRST:-0}" ]]; then
  echo "Error: verifying blob: rekor: 429 Too Many Requests" >&2
  exit 1
fi
echo "Verified OK" >&2
exit 0
FAKE_COSIGN
chmod +x "${stub_dir}/curl" "${stub_dir}/cosign"

calls="${tmp_dir}/cosign-calls"
sleep_calls="${tmp_dir}/sleep-calls"
cosign_args="${tmp_dir}/cosign-args"
curl_urls="${tmp_dir}/curl-urls"
cat > "${stub_dir}/sleep" <<'FAKE_SLEEP'
#!/usr/bin/env bash
printf '%s\n' "$1" >> "$FAKE_SLEEP_CALLS"
FAKE_SLEEP
chmod +x "${stub_dir}/sleep"

# run_validate FAIL_FIRST ATTEMPTS [DELAY [REPOSITORY [STORAGE_NAME]]]:
# records its exit status in $status, output in $output, and cosign calls in $count.
run_validate() {
  rm -f "$calls" "$sleep_calls" "$cosign_args" "$curl_urls"
  set +e
  output="$(PATH="${stub_dir}:${PATH}" FAKE_MANIFEST="$manifest" FAKE_COSIGN_CALLS="$calls" \
    FAKE_COSIGN_FAIL_FIRST="$1" COSIGN_VERIFY_ATTEMPTS="$2" COSIGN_VERIFY_DELAY="${3:-0}" FAKE_SLEEP_CALLS="$sleep_calls" \
    FAKE_COSIGN_ARGS="$cosign_args" FAKE_CURL_URLS="$curl_urls" \
    "${ROOT_DIR}/scripts/validate-release-artifacts.sh" "${4:-ConductorOne/example}" v1.2.3 "${5:-example}" 2>&1)"
  status=$?
  set -e
  count="$(cat "$calls" 2>/dev/null || echo 0)"
}

expect() {
  if ! grep -Fq -- "$1" <<< "$output"; then
    echo "expected output to contain: $1" >&2
    echo "$output" >&2
    exit 1
  fi
}

# Exercise the lane boundary for both bundle and legacy detached signatures.
test_workflow_ref_lanes() {
  local repository ref identity
  for repository in ConductorOne/example ConductorOne/baton-github-test OtherOwner/baton-github-test ConductorOne/baton-github-test-extra ConductorOne/baton-axiomatic-test; do
    for ref in refs/tags/v4 refs/tags/v5 refs/heads/test.branch refs/heads/test+branch 0123456789012345678901234567890123456789; do
      export EXPECTED_WORKFLOW_REF="ConductorOne/github-workflows/.github/workflows/release.yaml@$ref"
      export FAKE_CERT_IDENTITY="https://github.com/$EXPECTED_WORKFLOW_REF"
      export FAKE_CERT_REPOSITORY="$repository"
      run_validate 0 1 0 "$repository"
      if [[ "$repository" != ConductorOne/baton-github-test && "$ref" != refs/tags/v4 ]]; then
        [[ $status -ne 0 && "$count" -eq 0 && ! -e "$curl_urls" ]]
        expect "Only ConductorOne/baton-github-test may use a workflow ref other than refs/tags/v4"
        continue
      fi
      [[ $status -eq 0 && "$count" -eq 7 ]]
      for identity in "${FAKE_CERT_IDENTITY}.extra" "${FAKE_CERT_IDENTITY/github.com/githubXcom}" "${FAKE_CERT_IDENTITY/test.branch/testXbranch}"; do
        [[ "$identity" == "$FAKE_CERT_IDENTITY" ]] && continue
        FAKE_CERT_IDENTITY="$identity" run_validate 0 1 0 "$repository"
        [[ $status -ne 0 ]]
      done
    done
  done
  # A storage alias cannot opt an ordinary caller into the lane.
  run_validate 0 1 0 ConductorOne/example baton-github-test
  [[ $status -ne 0 && "$count" -eq 0 && ! -e "$curl_urls" ]]
  # Even the test lane rejects another source repository's certificate.
  EXPECTED_WORKFLOW_REF="ConductorOne/github-workflows/.github/workflows/release.yaml@refs/heads/test.branch"
  FAKE_CERT_IDENTITY="https://github.com/$EXPECTED_WORKFLOW_REF"
  FAKE_CERT_REPOSITORY=ConductorOne/example
  run_validate 0 1 0 ConductorOne/baton-github-test
  [[ $status -ne 0 ]]
  unset EXPECTED_WORKFLOW_REF FAKE_CERT_IDENTITY FAKE_CERT_REPOSITORY
}

# A transient failure on the first verification passes on its retry.
run_validate 1 3
if [[ $status -ne 0 ]]; then
  echo "one transient cosign failure should not fail validation (status $status)" >&2
  echo "$output" >&2
  exit 1
fi
expect "binary signature checksums: attempt 1 of 3 failed (Error: verifying blob: rekor: 429 Too Many Requests); retrying in 0s"
expect "binary signature checksums: verified on attempt 2 of 3"
expect "All validations passed"
if [[ "$count" -ne 8 ]]; then
  echo "expected 8 cosign calls (7 verifications + 1 retry), got $count" >&2
  exit 1
fi

# The same transient failure with retries disabled fails, which is what
# proves the retry above did the work.
run_validate 1 1
if [[ $status -eq 0 ]]; then
  echo "a cosign failure with one attempt should fail validation" >&2
  exit 1
fi
expect "Binary signature verification failed: checksums"
if [[ "$count" -ne 7 ]]; then
  echo "expected 7 cosign calls with retries disabled, got $count" >&2
  exit 1
fi

# A persistent failure exhausts every attempt on every verification and
# surfaces cosign's stderr under each failure line.
run_validate 1000 3
if [[ $status -eq 0 ]]; then
  echo "persistent cosign failures should fail validation" >&2
  exit 1
fi
expect "Provenance verification failed: linux-amd64"
expect "     Error: verifying blob: rekor: 429 Too Many Requests"
expect "Failed: 7"
if [[ "$count" -ne 21 ]]; then
  echo "expected 21 cosign calls (7 verifications x 3 attempts), got $count" >&2
  exit 1
fi

# A non-numeric attempt count is rejected up front instead of looping.
run_validate 0 abc
if [[ $status -eq 0 ]]; then
  echo "a non-numeric COSIGN_VERIFY_ATTEMPTS should fail validation" >&2
  exit 1
fi
expect "COSIGN_VERIFY_ATTEMPTS must be a positive integer"
if [[ "$count" -ne 0 ]]; then
  echo "expected no cosign calls with an invalid attempt count, got $count" >&2
  exit 1
fi

for delay in 08 010 10; do
  run_validate 2 3 "$delay"
  if [[ $status -ne 0 || "$count" -ne 9 ]]; then
    echo "decimal delay $delay should recover on the third attempt (status $status, calls $count)" >&2
    echo "$output" >&2
    exit 1
  fi
  decimal=$((10#$delay))
  expected=$(printf '%s\n%s' "$decimal" "$((decimal * 2))")
  if [[ "$(cat "$sleep_calls")" != "$expected" ]]; then
    echo "wrong backoff for delay $delay: $(cat "$sleep_calls")" >&2
    exit 1
  fi
done

# A declared bundle never fetches or verifies a detached pair, even though
# the curl stub would serve one successfully.
for failure in missing invalid; do
  export FAKE_MISSING_SUFFIX="" FAKE_INVALID_BUNDLE=""
  if [[ "$failure" == missing ]]; then
    FAKE_MISSING_SUFFIX=".tar.gz.sigstore.json"
  else
    FAKE_INVALID_BUNDLE=".tar.gz.sigstore.json"
  fi
  run_validate 0 1
  [[ $status -ne 0 ]]
  if grep -Eq '\.tar\.gz\.(sig|cert)$' "$curl_urls"; then
    echo "declared bundle must not fall back to detached files" >&2
    exit 1
  fi
done
unset FAKE_MISSING_SUFFIX FAKE_INVALID_BUNDLE

test_workflow_ref_lanes

# Legacy releases declare detached pairs. Exercise those for both files
# and the manifest, retaining the same repository and identity checks.
jq '.assets |= with_entries(.value.signatureHref = (.value.href + ".sig") |
  .value.certificateHref = (.value.href + ".cert"))' "$manifest" > "${manifest}.tmp"
mv "${manifest}.tmp" "$manifest"
export FAKE_MISSING_SUFFIX="manifest.json.sigstore.json"
run_validate 0 1
[[ $status -eq 0 && "$count" -eq 7 ]]
expect "Manifest signature verified"
[[ "$(grep -c -- '--signature' "$cosign_args")" -eq 3 ]]
unset FAKE_MISSING_SUFFIX

test_workflow_ref_lanes
FAKE_CERT_IDENTITY="https://github.com/ConductorOne/github-workflows/.github/workflows/release.yaml@refs/heads/main" run_validate 0 1
[[ $status -ne 0 ]]
for ref in 'OtherOrg/github-workflows/.github/workflows/release.yaml@refs/tags/v4' 'ConductorOne/github-workflows/.github/workflows/other.yaml@refs/tags/v4' 'ConductorOne/github-workflows/.github/workflows/release.yaml@.*'; do
  EXPECTED_WORKFLOW_REF="$ref" run_validate 0 1 0 ConductorOne/baton-github-test
  [[ $status -ne 0 && "$count" -eq 0 ]]
done

echo "validate-release-artifacts retry tests passed"
