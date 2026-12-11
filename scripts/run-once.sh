#!/usr/bin/env bash
# Run a release hook exactly once; add next-action diagnostics, never a retry.
# Output is buffered: content/status are unchanged, but stream interleaving is lost.
set -euo pipefail
if [[ $# -eq 0 ]]; then
  echo 'Usage: run-once.sh COMMAND ARGS...' >&2
  exit 2
fi
script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=cosign-errors.sh
source "$script_dir/cosign-errors.sh"
workdir="$(mktemp -d)"
trap 'rm -rf "$workdir"' EXIT
status=0
"$@" > "$workdir/stdout" 2> "$workdir/stderr" || status=$?
cat "$workdir/stdout"
cat "$workdir/stderr" >&2
if [[ $status -ne 0 ]]; then
  case "${1##*/}" in
    cosign|cosign.exe)
      if [[ $# -ge 2 ]] && cosign_identity_error "$workdir/stderr" "${@:2}"; then
        cosign_identity_action "$workdir/stderr"
      fi
      ;;
    gon|gon.exe)
      if grep -Fq 'A timestamp was expected but was not found' "$workdir/stdout" "$workdir/stderr"; then
        release_error "$workdir/stderr" "Apple's timestamp service did not respond; re-run failed jobs after a few minutes"
      else
        release_error "$workdir/stderr" 'fix the build or the Apple signing setup'
      fi
      ;;
  esac
fi
exit "$status"
