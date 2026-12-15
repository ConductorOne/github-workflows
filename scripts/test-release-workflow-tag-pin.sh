#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
workflow="${script_dir}/../.github/workflows/release.yaml"
# Compare the literal GitHub expression, not a Bash expansion.
# shellcheck disable=SC2016
expected='${{ inputs.tag }}'

assert_tag_pin() {
  local job="$1"
  local step="$2"
  local got
  got="$(yq -r ".jobs.\"${job}\".steps[] | select(.name == \"${step}\").env.GORELEASER_CURRENT_TAG" "$workflow")"
  if [ "$got" != "$expected" ]; then
    echo "${job}/${step}: GORELEASER_CURRENT_TAG = ${got@Q}, want ${expected@Q}" >&2
    exit 1
  fi
}

assert_tag_pin goreleaser-binaries "Run GoReleaser"
assert_tag_pin goreleaser-windows "Run GoReleaser for Windows"
# One checked-in transport script invokes both GoReleaser builds in this env.
assert_tag_pin goreleaser-docker "Build image files without publishing"
