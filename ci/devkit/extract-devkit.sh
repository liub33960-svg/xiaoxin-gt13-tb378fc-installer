#!/usr/bin/env bash
# SPDX-License-Identifier: BSD-2-Clause-Patent
# Runs on a macOS runner (macos-26) OR on an ubuntu-24.04 runner (archive-only mode, no Xcode):
#   * macOS: extracts the pinned iPhoneOS / MacOSX SDKs from the preinstalled Xcode and the
#     headers-only KDK from secrets.KDK_URL (or DEVKIT_ARCHIVE_URL), checks every pin, and leaves the
#     results in $OUT_DIR/<sdk dir>, $OUT_DIR/kdk so actions/cache/save can store them privately.
#   * Linux (DEVKIT_ARCHIVE_ONLY=1 is automatic off Darwin): downloads DEVKIT_ARCHIVE_URL (tar.zst
#     or tar holding iPhoneOS*.sdk/, MacOSX*.sdk/, kdk/), unpacks it and checks every pin.  No Xcode,
#     no KDK dmg/hdiutil and no macOS runner are required.
# Nothing from Apple is ever uploaded as a workflow artifact or attached to a Release.
#
# PRIVATE_ASSET_TOKEN (optional, never logged): when KDK_URL / DEVKIT_ARCHIVE_URL point at a
# private GitHub Release asset (https://github.com/<owner>/<repo>/releases/download/<tag>/<asset>)
# or an https://api.github.com/... endpoint, the download goes through ci/private_download.sh
# (gh release download / curl + Bearer + octet-stream) instead of a plain curl that would 404.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=ci/private_download.sh
[ -f "$SCRIPT_DIR/../private_download.sh" ] || { printf '[devkit] ERROR: missing %s\n' "$SCRIPT_DIR/../private_download.sh" >&2; exit 1; }
. "$SCRIPT_DIR/../private_download.sh"
REPO_ROOT="${REPO_ROOT:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
PIN_FILE="${PIN_FILE:-$REPO_ROOT/pins/devkit.lock.toml}"
OUT_DIR="${OUT_DIR:-$REPO_ROOT/inputs}"
NEED_IOS="${NEED_IOS:-false}"
NEED_MACOS="${NEED_MACOS:-false}"
NEED_KDK="${NEED_KDK:-false}"
KDK_URL="${KDK_URL:-}"
DEVKIT_ARCHIVE_URL="${DEVKIT_ARCHIVE_URL:-}"
# archive-only: never look at the local Xcode / KDK dmg; only unpack DEVKIT_ARCHIVE_URL.
# Forced automatically on non-Darwin hosts (e.g. the ubuntu-24.04 CI runner).
if [ "$(uname -s)" != "Darwin" ]; then
  ARCHIVE_ONLY=1
else
  ARCHIVE_ONLY="${DEVKIT_ARCHIVE_ONLY:-0}"
fi
TMP_DIR="$(mktemp -d "${RUNNER_TEMP:-/tmp}/zhiyu-devkit.XXXXXX")"
trap 'rm -rf "$TMP_DIR"' EXIT

log()  { printf '[devkit] %s\n' "$*"; }
fail() { printf '[devkit] ERROR: %s\n' "$*" >&2; exit 1; }

pin_get() { # pin_get <section> <key>
  python3 - "$PIN_FILE" "$1" "$2" <<'PY'
import sys, tomllib
data = tomllib.load(open(sys.argv[1], "rb"))
print(data[sys.argv[2]][sys.argv[3]])
PY
}
sha256_of() { # portable across macOS (shasum) and Linux runners (sha256sum)
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{print $1}'
  elif command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  else
    python3 -c 'import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$1"
  fi
}
mkdir -p "$OUT_DIR"

# --- optional private pre-packed archive (accelerator): expects iPhoneOS*.sdk/, MacOSX*.sdk/, kdk/ ---
unpack_private_archive() {
  [ -n "$DEVKIT_ARCHIVE_URL" ] || return 1
  log "downloading private DEVKIT_ARCHIVE_URL into a temp dir"
  local arc="$TMP_DIR/devkit.tar.zst"
  private_download "$DEVKIT_ARCHIVE_URL" "$arc" 5 \
    || { log "DEVKIT_ARCHIVE_URL download failed (private GitHub Release asset needs PRIVATE_ASSET_TOKEN); falling back to local extraction"; return 1; }
  mkdir -p "$TMP_DIR/archive"
  if command -v zstd >/dev/null 2>&1; then
    zstd -dc "$arc" | tar -C "$TMP_DIR/archive" -xf -
  else
    tar -C "$TMP_DIR/archive" -xf "$arc"
  fi
  return 0
}

fetch_sdk_from_runner() { # fetch_sdk_from_runner <platform_dir> <sdk_dir> ; prints path on success
  local platform="$1" want="$2" cand
  local dev_dir
  dev_dir="$(xcode-select -p 2>/dev/null || true)"
  local candidates=(
    "${dev_dir:-/nonexistent}/Platforms/$platform.platform/Developer/SDKs/$want"
    "/Applications/Xcode.app/Contents/Developer/Platforms/$platform.platform/Developer/SDKs/$want"
    /Applications/Xcode*.app/Contents/Developer/Platforms/$platform.platform/Developer/SDKs/"$want"
    "/Library/Developer/CommandLineTools/SDKs/$want"
  )
  for cand in "${candidates[@]}"; do
    if [ -f "$cand/SDKSettings.json" ]; then
      printf '%s\n' "$cand"
      return 0
    fi
  done
  # last resort: xcrun default SDK (only if its directory name matches the pin)
  local current
  case "$platform" in
    iPhoneOS) current="$(xcrun --sdk iphoneos --show-sdk-path 2>/dev/null || true)" ;;
    MacOSX)   current="$(xcrun --sdk macosx  --show-sdk-path 2>/dev/null || true)" ;;
    *) current="" ;;
  esac
  if [ -n "$current" ] && [ "$(basename "$current")" = "$want" ] && [ -f "$current/SDKSettings.json" ]; then
    printf '%s\n' "$current"
    return 0
  fi
  return 1
}

ensure_sdk() { # ensure_sdk <platform_dir> <pin_section> <label> <need_flag>
  local platform="$1" section="$2" label="$3" need="$4"
  [ "$need" = "true" ] || return 0
  local want sha dst src
  want="$(pin_get "$section" directory)"
  sha="$(pin_get "$section" settings_sha256)"
  dst="$OUT_DIR/$want"
  if [ -f "$dst/SDKSettings.json" ] && [ "$(sha256_of "$dst/SDKSettings.json")" = "$sha" ]; then
    log "$label SDK already present and pinned: $want"
    return 0
  fi
  rm -rf "$dst"
  src=""
  if [ "$ARCHIVE_ONLY" != "1" ]; then
    if src="$(fetch_sdk_from_runner "$platform" "$want")"; then
      log "$label SDK found in local Xcode: $src"
    fi
  fi
  if [ -z "$src" ] && { [ -d "$TMP_DIR/archive/$want" ] || unpack_private_archive; }; then
    if [ -d "$TMP_DIR/archive/$want" ]; then
      log "$label SDK taken from DEVKIT_ARCHIVE_URL"
      src="$TMP_DIR/archive/$want"
    fi
  fi
  [ -n "$src" ] || fail "$label SDK $want not found. On Linux set secrets.DEVKIT_ARCHIVE_URL (archive holding iPhoneOS*.sdk/, MacOSX*.sdk/, kdk/), or run the workflow with run_macos_jobs=true; on macOS also Xcode 26.x works. (APPLE_ID sign-in is intentionally not supported: 2FA is unreliable on CI.)"
  local got
  got="$(sha256_of "$src/SDKSettings.json")"
  [ "$got" = "$sha" ] || fail "$label SDK SDKSettings.json sha256 $got != pinned $sha (wrong Xcode/SDK version)"
  mkdir -p "$OUT_DIR"
  cp -R "$src" "$dst"
  log "$label SDK pinned OK: $want ($(du -sh "$dst" | awk '{print $1}'))"
}

ensure_kdk() {
  [ "$NEED_KDK" = "true" ] || return 0
  local want_sha dst dmg=""
  want_sha="$(pin_get kdk sha256)"
  dst="$OUT_DIR/kdk"
  if [ -d "$dst" ] && [ -n "$(find "$dst" -name '*.h' -print -quit 2>/dev/null)" ] \
     && [ "$(find "$dst" -type f ! -name '*.h' ! -name '*.modulemap' -print -quit | head -1)" = "" ]; then
    log "KDK headers already present in $dst"
    return 0
  fi
  rm -rf "$dst"
  if [ "$ARCHIVE_ONLY" != "1" ] && [ -n "$KDK_URL" ]; then
    dmg="$TMP_DIR/$(pin_get kdk filename)"
    log "downloading pinned KDK ($(basename "$dmg")) from secrets.KDK_URL"
    private_download "$KDK_URL" "$dmg" 10 \
      || fail "KDK download failed (if KDK_URL is a private GitHub Release asset, set repository secret PRIVATE_ASSET_TOKEN)"
  elif [ -f "$TMP_DIR/archive/kdk/CoreEntitlements" ] || unpack_private_archive; then
    if [ -d "$TMP_DIR/archive/kdk" ]; then
      log "KDK headers taken from DEVKIT_ARCHIVE_URL"
      cp -R "$TMP_DIR/archive/kdk" "$dst"
      ensure_kdk_headers_ok "$dst"
      return 0
    fi
  fi
  [ -n "$dmg" ] || fail "KDK missing: set secrets.DEVKIT_ARCHIVE_URL (archive holding kdk/ headers; required on ubuntu), or on macOS set secrets.KDK_URL (direct .dmg URL), or run workflow_dispatch with run_macos_jobs=true"
  local got
  got="$(sha256_of "$dmg")"
  [ "$got" = "$want_sha" ] || fail "KDK dmg sha256 $got != pinned $want_sha"
  local extractor="$REPO_ROOT/tools/build-support/kdk-headers.py"
  [ -f "$extractor" ] || fail "missing $extractor (tools/ must be checked out in the repository)"
  python3 "$extractor" --dmg "$dmg" "$dst" || fail "kdk-headers.py failed"
  rm -f "$dmg"
  ensure_kdk_headers_ok "$dst"
  log "KDK headers extracted OK: $dst ($(du -sh "$dst" | awk '{print $1}'))"
}

ensure_kdk_headers_ok() { # headers only: never cache or ship KDK binaries/libs
  local dir="$1" bad
  [ -d "$dir" ] || fail "KDK header dir missing: $dir"
  [ -n "$(find "$dir" -name '*.h' -print -quit)" ] || fail "KDK header dir has no headers: $dir"
  bad="$(find "$dir" -type f \( -name '*.a' -o -name '*.dylib' -o -name '*.o' -o -name '*.dmg' \) -print -quit)"
  [ -z "$bad" ] || fail "KDK cache must stay headers-only, found $bad"
}

if [ "$NEED_IOS" != "true" ] && [ "$NEED_MACOS" != "true" ] && [ "$NEED_KDK" != "true" ]; then
  log "nothing to extract"
  exit 0
fi

ensure_sdk iPhoneOS sdk_ios "iPhoneOS" "$NEED_IOS"
ensure_sdk MacOSX  sdk_macos "MacOSX"   "$NEED_MACOS"
ensure_kdk

# Final structure check (never uploads anything from here)
bash "$SCRIPT_DIR/verify-cache.sh" "$OUT_DIR" "$PIN_FILE" \
  "$([ "$NEED_IOS" = true ] && echo 1 || echo 0)" \
  "$([ "$NEED_MACOS" = true ] && echo 1 || echo 0)" \
  "$([ "$NEED_KDK" = true ] && echo 1 || echo 0)"
log "devkit extraction complete"
