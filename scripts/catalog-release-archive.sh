#!/usr/bin/env bash
# Avoid mholt/archives matching a .br substring in a release name as Brotli.
# Keep archive extraction enabled: file: is not a format-selection workaround.
set -euo pipefail
if [[ $# -ne 2 ]]; then
  echo 'Usage: catalog-release-archive.sh ARCHIVE DOCUMENT' >&2
  exit 2
fi
archive="$1"
document="$2"
case "$archive" in
  *.tar.gz) scan_name=archive.tar.gz ;;
  *.zip) scan_name=archive.zip ;;
  *) echo "Unsupported release archive: $archive" >&2; exit 2 ;;
esac
workdir="$(mktemp -d)"
trap 'rm -rf "$workdir"' EXIT
cp "$archive" "$workdir/$scan_name"
(
  # A relative, neutral name also avoids .br in any parent directory.
  cd "$workdir"
  syft scan --from local-file "$scan_name" --source-name "$(basename "$archive")" \
    --output spdx-json=sbom.json --enrich all
)
cp "$workdir/sbom.json" "$document"
