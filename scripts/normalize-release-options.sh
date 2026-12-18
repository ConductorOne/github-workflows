#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -ne 2 ]; then
  echo "usage: $0 <repository-name> <go-main-package>" >&2
  exit 2
fi

repository_name="$1"
go_main_package="$2"

if [ -z "$go_main_package" ]; then
  go_main_package="./cmd/${repository_name}"
fi
relative_package_pattern='^\./([A-Za-z0-9][A-Za-z0-9._-]*/)*[A-Za-z0-9][A-Za-z0-9._-]*$'
if [[ "$go_main_package" != "./" && ! "$go_main_package" =~ $relative_package_pattern ]]; then
  echo "go_main_package must be ./ or a relative package path without empty, . or .. components: $go_main_package" >&2
  exit 1
fi

printf 'go_main_package=%s\n' "$go_main_package"
