#!/usr/bin/env bash
# Shared diagnostics only; callers must first check the command's exit status.
cosign_identity_error() {
  local diagnostics="$1" command="$2" line prefix arg candidate=''
  shift 2
  # Earlier log lines (and stdout) are not cosign's final diagnostic.
  line="$(awk '/^Error: / { last = $0 } END { print last }' "$diagnostics")"
  case "$command" in
    sign-blob|sign|attest)
      # Match the literal input argument, not a wildcard filename: filenames
      # themselves can contain an entire error chain. Prefer the longest match.
      for arg in "$@"; do
        if [[ "$command" = sign ]]; then
          prefix="Error: signing [$arg]: "
        else
          prefix="Error: signing $arg: "
        fi
        if [[ "$line" = "$prefix"* && ${#prefix} -gt ${#candidate} ]]; then
          candidate="$prefix"
        fi
      done
      if [[ -n "$candidate" ]]; then
        line="${line#"$candidate"}"
      elif [[ "$command" = attest && "$line" = 'Error: getting '* ]]; then
        line="${line#'Error: '}"
      else
        return 1
      fi
      # v2.6.6 signs image digests and wraps keyless signer creation.
      if [[ "$command" = sign ]]; then
        line="${line#'signing digest: '}"
      fi
      if [[ "$command" = attest ]]; then
        case "$line" in
          'getting signer: '*|'getting Fulcio signer: '*) ;;
          *) return 1 ;;
        esac
      fi
      line="${line#'getting signer: '}"
      line="${line#'getting Fulcio signer: '}"
      ;;
    attest-blob)
      case "$line" in
        'Error: getting signer: '*) line="${line#'Error: getting signer: '}" ;;
        'Error: getting Fulcio signer: '*) line="${line#'Error: getting Fulcio signer: '}" ;;
        *) return 1 ;;
      esac
      ;;
    *) return 1 ;;
  esac
  case "$line" in
    'getting key from Fulcio: reading id token: fetching ambient OIDC credentials: '*|\
    'getting key from Fulcio: fetching ambient OIDC credentials: '*|\
    'getting key from Fulcio: retrieving cert: error obtaining token: '*) return 0 ;;
    'getting key from Fulcio: retrieving cert: go-jose/go-jose: compact JWS format must have three parts') return 0 ;;
    *) return 1 ;;
  esac
}

release_error() {
  # Keep the tool's bytes intact, but start the annotation on its own line.
  if [[ -s "$1" && -n "$(tail -c 1 "$1")" ]]; then
    printf '\n' >&2
  fi
  printf '::error::%s\n' "$2" >&2
}

cosign_identity_action() {
  release_error "$1" 'the identity-token service returned an invalid response; re-run failed jobs after a few minutes; do not re-run all jobs'
}
