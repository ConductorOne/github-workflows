#!/usr/bin/env bash
set -euo pipefail
: "${REPO_NAME:?}" "${RELEASE_TAG:?}" "${VERIFIED_ROOT:?}"
exec python3 "$(dirname "$0")/release-handoff.py" verify-all \
  --repo "$REPO_NAME" --tag "$RELEASE_TAG" --source _raw --target "$VERIFIED_ROOT"
