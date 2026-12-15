#!/usr/bin/env bash
# This script runs only in the unprivileged caller-code build job.
set -euo pipefail
: "${REPO_NAME:?}" "${RELEASE_TAG:?}" "${PUBLIC_IMAGE:?}" "${LAMBDA_IMAGE:?}"
workflows="$(cd "$(dirname "$0")/.." && pwd)"
caller="$(pwd)"
# Keep transport files outside the source tree. The second GoReleaser build
# must still validate a clean checkout after the first image export.
handoff="$caller/../_image-handoff"
mkdir -p "$handoff"
commit="$(git rev-parse HEAD)"
created="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
version="${RELEASE_TAG#v}"
labels=(--label "org.opencontainers.image.created=$created"
  --label "org.opencontainers.image.title=$REPO_NAME"
  --label "org.opencontainers.image.revision=$commit"
  --label "org.opencontainers.image.version=$version"
  --label "org.opencontainers.image.source=https://github.com/$GITHUB_REPOSITORY")
if [[ "$PUBLIC_IMAGE" == true ]]; then
  goreleaser build --clean --config "$workflows/_generated/.goreleaser.docker.yaml"
  context="$(mktemp -d)"
  for arch in amd64 arm64; do
    mkdir -p "$context/linux/$arch"
    binary="$(find dist/oci -type f -path "*/linux_linux_${arch}*/*" -name "$REPO_NAME" -print -quit)"
    test -n "$binary"
    cp "$binary" "$context/linux/$arch/$REPO_NAME"
  done
  if [[ -n "${DOCKER_EXTRA_FILES:-}" ]]; then
    IFS=',' read -ra files <<< "$DOCKER_EXTRA_FILES"
    for file in "${files[@]}"; do
      file="${file#"${file%%[![:space:]]*}"}"
      file="${file%"${file##*[![:space:]]}"}"
      bash "$workflows/scripts/validate-safe-relative-path.sh" "$file"
      mkdir -p "$context/$(dirname "$file")"
      cp -R "$file" "$context/$file"
    done
  fi
  docker buildx build --platform linux/amd64,linux/arm64 \
    "${labels[@]}" --label 'org.opencontainers.image.description=ConductorOne Baton connector' \
    --attest=type=sbom --attest=type=provenance,mode=min,version=v1 \
    --file "$workflows/_generated/Dockerfile" \
    --output "type=oci,oci-artifact=true,dest=$handoff/public.oci.tar" "$context"
  rm -rf "$context"
fi
if [[ "$LAMBDA_IMAGE" == true ]]; then
  goreleaser build --clean --config "$workflows/_generated/.goreleaser.lambda.yaml"
  context="$(mktemp -d)"
  binary="$(find dist/lambda -type f -path '*/linux_linux_arm64*/*' -name "$REPO_NAME" -print -quit)"
  test -n "$binary"
  cp "$binary" "$context/$REPO_NAME"
  docker buildx build --platform linux/arm64 "${labels[@]}" \
    --label "org.opencontainers.image.description=$REPO_NAME" \
    --provenance=false --sbom=false --file "$workflows/_generated/Dockerfile.lambda" \
    --output "type=docker,dest=$handoff/lambda.docker.tar" "$context"
  rm -rf "$context"
fi
