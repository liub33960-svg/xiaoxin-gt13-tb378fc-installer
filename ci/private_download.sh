#!/usr/bin/env bash
# SPDX-License-Identifier: BSD-2-Clause-Patent
# Private-asset aware download helper, sourced by:
#   ci/fetch-installer-inputs.sh
#   ci/devkit/extract-devkit.sh
#   prebuilt.yml build-prebuilt (MAC_BUNDLE_URL and BUILD_EXTRAS_URL recovery steps)
#
# Why: Apple SDK/KDK, stock boot images and kernels may be hosted as assets on a PRIVATE GitHub
# Release.  A plain `curl` against a private Release download URL returns 404 without credentials,
# and the signed redirect target is not accessible either.  When PRIVATE_ASSET_TOKEN is set:
#   https://github.com/<owner>/<repo>/releases/download/<tag>/<asset>  -> gh release download
#   https://api.github.com/...                                          -> curl + Bearer + octet-stream
#   anything else                                                       -> plain curl (unchanged)
# PRIVATE_ASSET_TOKEN is NEVER printed, traced or passed on a command line other than GH_TOKEN.
#
# Functions (all echo/return, no global state):
#   private_url_kind <url>            -> release | api | plain
#   private_release_parts <url>       -> "<owner>\t<repo>\t<tag>\t<asset>" (rc 0) or rc 1
#   private_download <url> <dest> [retry_delay]
#       downloads <url> to <dest> (caller passes "<dest>.part" for atomicity); returns curl/gh rc.
# bash 3.2 compatible (macOS default /bin/bash).

private_release_parts() {  # private_release_parts <url>
  local url="$1"
  local re='^https://github\.com/([^/]+)/([^/]+)/releases/download/([^/]+)/(.+)$'
  if [[ "$url" =~ $re ]]; then
    printf '%s\t%s\t%s\t%s\n' "${BASH_REMATCH[1]}" "${BASH_REMATCH[2]}" "${BASH_REMATCH[3]}" "${BASH_REMATCH[4]}"
    return 0
  fi
  return 1
}

private_url_kind() {  # private_url_kind <url> ; echoes release | api | plain
  local url="$1"
  if private_release_parts "$url" >/dev/null 2>&1; then
    printf 'release\n'
    return 0
  fi
  case "$url" in
    https://api.github.com/*) printf 'api\n'; return 0 ;;
    *)                        printf 'plain\n'; return 0 ;;
  esac
}

# Internal: performs the actual transfer.  Callers go through private_download (xtrace guard).
_private_download_impl() {  # _private_download_impl <url> <dest> <retry_delay>
  local url="$1" dest="$2" delay="$3"
  local token="${PRIVATE_ASSET_TOKEN:-}"
  local kind owner repo tag asset
  kind="$(private_url_kind "$url")"
  case "$kind" in
    release)
      if [ -n "$token" ]; then
        # shellcheck disable=SC2046
        IFS=$'\t' read -r owner repo tag asset <<< "$(private_release_parts "$url")"
        if ! command -v gh >/dev/null 2>&1; then
          printf 'ERROR: gh CLI is required to download private GitHub Release assets (set PRIVATE_ASSET_TOKEN only on runners with gh)\n' >&2
          return 127
        fi
        GH_TOKEN="$token" gh release download "$tag" -R "$owner/$repo" -p "$asset" -O "$dest" --clobber >/dev/null
        return $?
      fi
      ;;
    api)
      if [ -n "$token" ]; then
        curl -fsSL --retry 3 --retry-delay "$delay" \
          -H "Authorization: Bearer $token" \
          -H "Accept: application/octet-stream" \
          -o "$dest" "$url"
        return $?
      fi
      ;;
    *)
      ;;
  esac
  curl -fsSL --retry 3 --retry-delay "$delay" -o "$dest" "$url"
}

private_download() {  # private_download <url> <dest> [retry_delay]
  local url="$1" dest="$2" delay="${3:-2}"
  local hint="" xtrace=0 rc=0
  # Disable xtrace BEFORE anything expands $PRIVATE_ASSET_TOKEN, otherwise `set -x` would echo it.
  case "$-" in *x*) xtrace=1; set +x ;; esac
  case "$url" in
    https://github.com/*/releases/download/*|https://api.github.com/*)
      if [ -z "${PRIVATE_ASSET_TOKEN:-}" ]; then
        hint="hint: for a private GitHub Release/API asset, set PRIVATE_ASSET_TOKEN"
      fi
      ;;
  esac
  _private_download_impl "$url" "$dest" "$delay" || rc=$?
  if [ "$xtrace" = 1 ]; then set -x; fi
  if [ "$rc" -ne 0 ]; then
    if [ -n "$hint" ]; then printf '%s\n' "$hint" >&2; fi
    return "$rc"
  fi
  return 0
}
