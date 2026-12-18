#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
script="${script_dir}/normalize-release-options.sh"

assert_output() {
  local want="$1"
  shift
  local got
  got="$(bash "$script" "$@")"
  if [ "$got" != "$want" ]; then
    echo "got:  $got" >&2
    echo "want: $want" >&2
    exit 1
  fi
}

assert_failure() {
  if bash "$script" "$@" >/dev/null 2>&1; then
    echo "expected failure: $script $*" >&2
    exit 1
  fi
}

assert_output 'go_main_package=./cmd/bridge-client' bridge-client ""
assert_output 'go_main_package=./' c1i ./
assert_output 'go_main_package=./cmd/release' c1i ./cmd/release

assert_failure c1i /cmd/c1i
assert_failure c1i ../cmd/c1i
assert_failure c1i ./cmd/../c1i
assert_failure c1i ./cmd//c1i
assert_failure c1i ./cmd/
