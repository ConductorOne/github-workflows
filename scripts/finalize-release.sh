#!/usr/bin/env bash
set -euo pipefail
: "${VERIFIED_ROOT:?}" "${REPO_NAME:?}" "${RELEASE_TAG:?}" "${S3_DIRECTORY:?}" "${RELEASED_AT:?}"
version="${RELEASE_TAG#v}"
checksums="${REPO_NAME}_${version}_checksums.txt"
# The signed dist checksums include every enabled archive and installer.
python3 - "$VERIFIED_ROOT" "_output/$checksums" <<'PY'
import hashlib, pathlib, sys
root = pathlib.Path(sys.argv[1])
files = sorted(path for producer in ('binaries', 'windows') for path in (root / producer).glob('*')
               if path.name.endswith(('.zip', '.tar.gz', '.msi')))
pathlib.Path(sys.argv[2]).write_text(''.join(f'{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n' for path in files))
PY
bash ./scripts/run-once.sh cosign sign-blob --yes \
  --fulcio-auth-flow=token --oidc-provider=github-actions \
  --bundle "_output/$checksums.sigstore.json" --new-bundle-format "_output/$checksums"
bash ./scripts/run-once.sh cosign attest-blob --yes \
  --fulcio-auth-flow=token --oidc-provider=github-actions \
  --predicate _output/predicates/checksums.json --type slsaprovenance1 \
  --bundle "_output/$checksums.provenance.sigstore.json" "_output/$checksums" > /dev/null
cp "_output/$checksums" "$VERIFIED_ROOT/binaries/$checksums"
cp "_output/$checksums.provenance.sigstore.json" "$VERIFIED_ROOT/binaries/$checksums.provenance.sigstore.json"
binaries="$(go run ./cmd/generate-manifest --asset-dir "$VERIFIED_ROOT/binaries" \
  --repo-name "$REPO_NAME" --org-name "$REPO_OWNER" --tag "$RELEASE_TAG" \
  --released-at "$RELEASED_AT" --base-url "$CDN_BASE_URL/$S3_DIRECTORY")"
rm "$VERIFIED_ROOT/binaries/$checksums" "$VERIFIED_ROOT/binaries/$checksums.provenance.sigstore.json"
windows='{}'
if [[ "$MSI_ENABLED" == true ]]; then
  windows="$(go run ./cmd/generate-windows-manifest --dist-dir "$VERIFIED_ROOT/windows" \
    --cdn-base-url "$CDN_BASE_URL" --s3-directory "$S3_DIRECTORY")"
fi
images='{}'
if [[ "$PUBLIC_IMAGE" == true || "$LAMBDA_IMAGE" == true ]]; then
  images="$(go run ./cmd/extract-images --repo-name "$REPO_NAME" --tag "$RELEASE_TAG" \
    --include-public="$PUBLIC_IMAGE" --include-lambda="$LAMBDA_IMAGE" \
    --digest-file "_output/images/${REPO_NAME}_${version}_digests.txt" \
    --lambda-digest-file "_output/images/${REPO_NAME}_${version}_lambda_digests.txt")"
fi
go run ./cmd/merge-manifests --binaries-manifest "$binaries" --windows-manifest "$windows" \
  --images-manifest "$images" > _output/manifest.json
# Refuse a generator regression: the signed image records must equal the
# digests measured from the registry immediately after each push/promotion.
if [[ "$PUBLIC_IMAGE" == true ]]; then
  jq -e --arg digest "$(cat _output/images/public.digest)" '.images.ecrPublic.digest == $digest' _output/manifest.json > /dev/null
fi
if [[ "$LAMBDA_IMAGE" == true ]]; then
  jq -e --arg digest "$(cat _output/images/lambda.digest)" '.images["lambda-arm64"].digest == $digest' _output/manifest.json > /dev/null
fi
bash ./scripts/run-once.sh cosign sign-blob --yes \
  --fulcio-auth-flow=token --oidc-provider=github-actions \
  --output-signature _output/manifest.json.sig --output-certificate _output/manifest.json.cert \
  --bundle _output/manifest.json.sigstore.json _output/manifest.json
bash ./scripts/upload-release-artifacts.sh --bucket "$S3_BUCKET" --directory "$S3_DIRECTORY" \
  --base-dir "$VERIFIED_ROOT/binaries"
if [[ "$MSI_ENABLED" == true ]]; then
  bash ./scripts/upload-release-artifacts.sh --bucket "$S3_BUCKET" --directory "$S3_DIRECTORY" \
    --base-dir "$VERIFIED_ROOT/windows" --include-sbom-documents
fi
for file in "$checksums" "$checksums.sigstore.json" "$checksums.provenance.sigstore.json" \
  manifest.json manifest.json.sig manifest.json.cert manifest.json.sigstore.json; do
  content_type=application/json
  case "$file" in
    *.txt) content_type=text/plain ;;
    *.sig|*.cert) content_type=application/octet-stream ;;
  esac
  bash ./scripts/s3-put-object-if-none-match.sh --bucket "$S3_BUCKET" --key "$S3_DIRECTORY/$file" \
    --body "_output/$file" --content-type "$content_type"
done
{
  echo "merged_manifest=$(jq -c . _output/manifest.json)"
  echo "manifest_url=$CDN_BASE_URL/$S3_DIRECTORY/manifest.json"
} >> "$GITHUB_OUTPUT"
