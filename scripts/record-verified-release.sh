#!/usr/bin/env bash
set -euo pipefail
late="$(jq -r 'if (.prerelease | type) == "boolean" then (.prerelease | tostring) else "unknown" end' "$GITHUB_WORKSPACE/_release_metadata/github-release.json")"
allow=false
if { [[ "$EARLY_GITHUB_PRERELEASE" == false ]] || [[ "$EARLY_GITHUB_PRERELEASE" == absent ]]; } && [[ "$late" == false ]]; then
  allow=true
elif [[ "$EARLY_GITHUB_PRERELEASE" != true && "$late" != true ]]; then
  echo '::warning::GitHub pre-release status could not be verified; skipping automatic channel promotion'
fi
options=()
if [[ -f _metadata/docs/connector.mdx ]]; then options+=(-docs _metadata/docs/connector.mdx); fi
if [[ -f _metadata/config_schema.json ]]; then options+=(-config-schema _metadata/config_schema.json); fi
if [[ -f _metadata/baton_capabilities.json ]]; then options+=(-capabilities _metadata/baton_capabilities.json); fi
if [[ -s "$CHANGELOG_FILE" ]]; then options+=(-changelog "$CHANGELOG_FILE"); fi
go run ./cmd/record-release -manifest _output/manifest.json -manifest-url "$MANIFEST_URL" \
  -org "$REPO_OWNER" -name "$REPO_NAME" -version "$RELEASE_TAG" \
  -repository-url "https://github.com/$GITHUB_REPOSITORY" -commit-sha "$VERIFIED_COMMIT" \
  -workflow-run-id "$GITHUB_RUN_ID" -registry-url https://dist.conductorone.com \
  -allow-auto-promotion="$allow" -released-at "$RELEASED_AT" "${options[@]}"
