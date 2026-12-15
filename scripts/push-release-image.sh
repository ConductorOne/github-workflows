#!/usr/bin/env bash
set -euo pipefail
: "${VERIFIED_ROOT:?}" "${REPO_NAME:?}" "${RELEASE_TAG:?}"
kind="${1:?public or lambda}"
version="${RELEASE_TAG#v}"
mkdir -p _output/images
# Only verify-all writes this trusted result, outside every producer directory.
descriptor_file="$VERIFIED_ROOT/image-descriptors.json"
if [[ "$kind" == lambda ]]; then
  config_digest="$(jq -er '."lambda.docker.tar" | select(type == "string" and test("^sha256:[0-9a-f]{64}$"))' "$descriptor_file")"
  ref="168442440833.dkr.ecr.us-west-2.amazonaws.com/$REPO_NAME:$version-arm64"
  # Do not replace an already published private version, even on a manual rerun.
  existing="$(aws ecr describe-images --repository-name "$REPO_NAME" --image-ids "imageTag=$version-arm64" 2> _output/lambda-lookup.err)" || {
    if ! grep -q ImageNotFoundException _output/lambda-lookup.err; then cat _output/lambda-lookup.err >&2; exit 1; fi
    existing=''
  }
  if [[ -n "$existing" ]]; then echo '::error::Lambda version already exists; inspect publication surfaces before recovery'; exit 1; fi
  skopeo copy --authfile "$HOME/.docker/config.json" \
    --digestfile _output/images/lambda.digest \
    "docker-archive:$VERIFIED_ROOT/docker/lambda.docker.tar" "docker://$ref"
  pushed="$(cat _output/images/lambda.digest)"
  skopeo inspect --authfile "$HOME/.docker/config.json" --raw "docker://$ref" > _output/images/lambda.registry-manifest.json
  registry="$(sha256sum _output/images/lambda.registry-manifest.json | cut -d' ' -f1)"
  [[ "$pushed" == "sha256:$registry" ]]
  jq -e --arg config "$config_digest" '
    .schemaVersion == 2 and
    .mediaType == "application/vnd.docker.distribution.manifest.v2+json" and
    .config.mediaType == "application/vnd.docker.container.image.v1+json" and
    .config.digest == $config and
    (.layers | length > 0) and
    all(.layers[]; .mediaType == "application/vnd.docker.image.rootfs.diff.tar.gzip")
  ' _output/images/lambda.registry-manifest.json > /dev/null
  # Structural evidence only: the driver's live Lambda execution still gates merge.
  jq -c '{mediaType, configMediaType: .config.mediaType, layerMediaTypes: [.layers[].mediaType], configDigest: .config.digest}' _output/images/lambda.registry-manifest.json
  printf '%s  %s\n' "$pushed" "$ref" > "_output/images/${REPO_NAME}_${version}_lambda_digests.txt"
elif [[ "$kind" == public ]]; then
  ref="public.ecr.aws/conductorone/$REPO_NAME:$CANDIDATE_TAG"
  expected="$(jq -er '."public.oci.tar" | select(type == "string" and test("^sha256:[0-9a-f]{64}$"))' "$descriptor_file")"
  skopeo inspect --raw "oci-archive:$VERIFIED_ROOT/docker/public.oci.tar" > _output/images/public.local-manifest.json
  local_digest="$(sha256sum _output/images/public.local-manifest.json | cut -d' ' -f1)"
  [[ "$expected" == "sha256:$local_digest" ]]
  skopeo copy --all --preserve-digests --authfile "$HOME/.docker/config.json" \
    --digestfile _output/images/public.digest \
    "oci-archive:$VERIFIED_ROOT/docker/public.oci.tar" "docker://$ref"
  pushed="$(cat _output/images/public.digest)"
  [[ "$pushed" == "$expected" ]]
  registry="$(skopeo inspect --authfile "$HOME/.docker/config.json" --raw "docker://$ref" | sha256sum | cut -d' ' -f1)"
  [[ "$pushed" == "sha256:$registry" ]]
  uri="public.ecr.aws/conductorone/$REPO_NAME@$pushed"
  bash ./scripts/run-once.sh cosign sign --yes \
    --fulcio-auth-flow=token --oidc-provider=github-actions "$uri"
  printf '%s  %s\n' "$pushed" "$ref" > "_output/images/${REPO_NAME}_${version}_digests.txt"
  go run ./cmd/publish-public-ecr-release-tags --repository-name "$REPO_NAME" \
    --version-tag "$version" --candidate-tag "$CANDIDATE_TAG" \
    --digest-file "_output/images/${REPO_NAME}_${version}_digests.txt"
  registry="$(skopeo inspect --authfile "$HOME/.docker/config.json" --raw "docker://public.ecr.aws/conductorone/$REPO_NAME:$version" | sha256sum | cut -d' ' -f1)"
  [[ "$pushed" == "sha256:$registry" ]]
  bash ./scripts/run-once.sh cosign attest --yes \
    --fulcio-auth-flow=token --oidc-provider=github-actions \
    --type https://slsa.dev/provenance/v1 --predicate _output/predicates/docker.json "$uri"
else
  echo 'Unknown image kind' >&2; exit 2
fi
