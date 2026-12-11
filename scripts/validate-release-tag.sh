#!/usr/bin/env bash
# Validate the caller's push context before requesting release credentials.
set -euo pipefail

error() {
  local message="$1"
  message="${message//'%'/'%25'}"
  message="${message//$'\r'/'%0D'}"
  message="${message//$'\n'/'%0A'}"
  printf '::error::%s\n' "$message"
  exit 1
}

if [[ "$GITHUB_REF_TYPE" != tag || "$GITHUB_EVENT_NAME" != push ]]; then
  error "Releases run only from a pushed tag (got \`$GITHUB_EVENT_NAME\` on \`$GITHUB_REF_TYPE\` \`$GITHUB_REF_NAME\`). Push a new version tag."
fi
if [[ "$GITHUB_REF_NAME" != "$TAG" ]]; then
  error "Tag input \`$TAG\` does not match the pushed tag \`$GITHUB_REF_NAME\`."
fi

# Strict semver regex with 'v' prefix (per https://semver.org)
# Supports: v1.2.3, v1.2.3-alpha, v1.2.3-alpha.1, v1.2.3+build, v1.2.3-rc.1+build.123
SEMVER_REGEX='^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-((0|[1-9][0-9]*|[0-9]*[a-zA-Z-][0-9a-zA-Z-]*)(\.(0|[1-9][0-9]*|[0-9]*[a-zA-Z-][0-9a-zA-Z-]*))*))?(\+([0-9a-zA-Z-]+(\.[0-9a-zA-Z-]+)*))?$'
if [[ ! "$TAG" =~ $SEMVER_REGEX ]]; then
  error "Tag must be valid semver starting with 'v' (e.g., v1.2.3, v1.0.0-rc.1). Got: $TAG"
fi

# A hyphen in build metadata does not make a version a pre-release.
if [[ "${TAG%%+*}" == *-* ]]; then
  echo "✅ Pre-release tag valid: $TAG"
  exit 0
fi

api_error() {
  error "Could not compare \`$GITHUB_SHA\` with \`$DEFAULT_BRANCH\` (\`$1\`). This is an API error, not a verdict. Re-run the failed job."
}

if [[ -z "$DEFAULT_BRANCH" ]]; then
  api_error 'default branch is empty'
fi
# Encode branch names such as release/main as a single compare base parameter.
base=$(jq -rn --arg branch "$DEFAULT_BRANCH" '$branch | @uri')
if ! comparison=$(curl --fail --silent --show-error \
  --connect-timeout 10 --max-time 30 \
  --header "Authorization: Bearer $GH_TOKEN" \
  --header 'Accept: application/vnd.github+json' \
  --header 'X-GitHub-Api-Version: 2022-11-28' \
  "${GITHUB_API_URL}/repos/${GITHUB_REPOSITORY}/compare/${base}...${GITHUB_SHA}"); then
  api_error 'compare request failed'
fi
if ! jq -e -s 'length == 1 and (.[0] | type == "object" and (.ahead_by | type == "number") and
  (.status == "ahead" or .status == "behind" or .status == "identical" or .status == "diverged"))' \
  <<< "$comparison" >/dev/null 2>&1; then
  api_error 'invalid compare response'
fi
if ! jq -e '.ahead_by == 0' <<< "$comparison" >/dev/null; then
  error "\`$TAG\` is a final version but commit \`$GITHUB_SHA\` is not on \`$DEFAULT_BRANCH\`. Merge the change and tag the merge commit with the next version. Do not move this tag."
fi
echo "✅ Final release tag valid on $DEFAULT_BRANCH at comparison time: $TAG"
