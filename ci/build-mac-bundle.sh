#!/usr/bin/env bash
# SPDX-License-Identifier: BSD-2-Clause-Patent
# One-click local macOS helper: build the pieces that are awkward to build on free hosted Mac
# runners, stage them into a single private archive for the ubuntu-24.04 CI pipeline:
#
#   swift-apps/                      foxshuoControl, foxshuoCamera, ErhaiTouchKeyboard(.app/plist/osk)
#   host-tools/darwin-arm64/         lzfse, liblzfse.a, lzfse.h, lz4 + manifest.json
#   host-tools/darwin-x86_64/        lzfse, liblzfse.a, lzfse.h, lz4 + manifest.json
#   BUNDLE.json                      metadata (schema/version/platforms/utc)
#   SHA256SUMS                       per-file sha256 (verified by prebuilt.yml before use)
#
# Outputs:
#   $OUT/foxshuo-mac-bundle.tar.zst
#   $OUT/foxshuo-mac-bundle.tar.zst.sha256
#
# Upload foxshuo-mac-bundle.tar.zst to an asset on a PRIVATE GitHub Release, then set repository
# secrets: MAC_BUNDLE_URL = https://github.com/<owner>/<private-repo>/releases/download/<tag>/<asset>
# and PRIVATE_ASSET_TOKEN (Contents: read on that private repo). prebuilt.yml fetches it on
# ubuntu-24.04 with `gh release download` (see ci/private_download.sh).
#
# Usage:
#   bash ci/build-mac-bundle.sh [--out DIR] [--work DIR] [--apps-dir DIR]
#                               [--skip-swift-build] [--skip-host-tools-build]
# Environment: APPS_DIR, SWIFT_APPS_OUT, HOST_TOOLS_DIR, HOST_TOOLS_WORK, MAC_BUNDLE_PLATFORMS
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${REPO_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
OUT="${MAC_BUNDLE_OUT:-$REPO_ROOT/out/mac-bundle}"
WORK="${MAC_BUNDLE_WORK:-$REPO_ROOT/out/mac-bundle-work}"
APPS_DIR="${APPS_DIR:-$REPO_ROOT/apps}"
SWIFT_APPS_OUT="${SWIFT_APPS_OUT:-$REPO_ROOT/out/swift-apps}"
HOST_TOOLS_DIR="${HOST_TOOLS_DIR:-$REPO_ROOT/out/host-tools}"
HOST_TOOLS_WORK="${HOST_TOOLS_WORK:-$REPO_ROOT/out/host-tools-work}"
PLATFORMS="${MAC_BUNDLE_PLATFORMS:-darwin-arm64 darwin-x86_64}"
SKIP_SWIFT=0
SKIP_HOST_TOOLS=0

log()  { printf '\n==> %s\n' "$*"; }
fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --out)                    [ $# -ge 2 ] || fail "--out needs a value"; OUT="$2"; shift 2 ;;
    --work)                   [ $# -ge 2 ] || fail "--work needs a value"; WORK="$2"; shift 2 ;;
    --apps-dir)               [ $# -ge 2 ] || fail "--apps-dir needs a value"; APPS_DIR="$2"; shift 2 ;;
    --skip-swift-build)       SKIP_SWIFT=1; shift ;;
    --skip-host-tools-build)  SKIP_HOST_TOOLS=1; shift ;;
    -h|--help)                sed -n '2,28p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) fail "unknown argument: $1 (use --help)" ;;
  esac
done

[ "$(uname -s)" = "Darwin" ] || fail "build-mac-bundle.sh must run on macOS (needs Swift/Xcode + clang)"
command -v tar >/dev/null 2>&1 || fail "tar not found"
command -v zstd >/dev/null 2>&1 || fail "zstd not found (install with: brew install zstd)"
[ -f "$SCRIPT_DIR/host_tools.py" ] || fail "missing $SCRIPT_DIR/host_tools.py"
[ -f "$SCRIPT_DIR/build-swift-apps.sh" ] || fail "missing $SCRIPT_DIR/build-swift-apps.sh"
[ -f "$SCRIPT_DIR/build-host-tools.sh" ] || fail "missing $SCRIPT_DIR/build-host-tools.sh"

# ---------------------------------------------------------------------------------------------
# 1. Swift apps (foxshuoControl / foxshuoCamera / ErhaiTouchKeyboard)
# ---------------------------------------------------------------------------------------------
if [ "$SKIP_SWIFT" = "1" ]; then
  log "skip Swift apps build (--skip-swift-build); reusing $SWIFT_APPS_OUT"
else
  log "build Swift apps from $APPS_DIR"
  APPS_DIR="$APPS_DIR" SWIFT_APPS_OUT="$SWIFT_APPS_OUT" bash "$SCRIPT_DIR/build-swift-apps.sh"
fi
[ -d "$SWIFT_APPS_OUT" ] || fail "Swift apps output directory missing: $SWIFT_APPS_OUT"
swift_files="$(find "$SWIFT_APPS_OUT" -type f ! -name '.DS_Store' -print | wc -l | tr -d ' ')"
[ "$swift_files" -gt 0 ] || fail "Swift apps output is empty: $SWIFT_APPS_OUT"

# ---------------------------------------------------------------------------------------------
# 2. host-tools for both Darwin architectures (lzfse + liblzfse.a + lzfse.h + lz4)
# ---------------------------------------------------------------------------------------------
if [ "$SKIP_HOST_TOOLS" = "1" ]; then
  log "skip host-tools build (--skip-host-tools-build); reusing $HOST_TOOLS_DIR"
else
  for platform in $PLATFORMS; do
    case "$platform" in
      darwin-arm64|darwin-x86_64) ;;
      *) fail "platform '$platform' is not a Darwin host-tools platform (allowed: darwin-arm64 darwin-x86_64)" ;;
    esac
    log "build host tools: $platform"
    bash "$SCRIPT_DIR/build-host-tools.sh" --platform "$platform" --out "$HOST_TOOLS_DIR" --work "$HOST_TOOLS_WORK"
  done
fi
for platform in $PLATFORMS; do
  [ -d "$HOST_TOOLS_DIR/$platform" ] || fail "host-tools directory missing: $HOST_TOOLS_DIR/$platform"
  python3 "$SCRIPT_DIR/host_tools.py" verify-one "$HOST_TOOLS_DIR/$platform"
done

# ---------------------------------------------------------------------------------------------
# 3. Stage + manifest + SHA256SUMS + zstd archive
# ---------------------------------------------------------------------------------------------
STAGE="$WORK/stage"
log "stage mac bundle in $STAGE"
rm -rf "$STAGE"
mkdir -p "$STAGE/swift-apps" "$STAGE/host-tools"
cp -R "$SWIFT_APPS_OUT"/. "$STAGE/swift-apps/"
find "$STAGE/swift-apps" -name '.DS_Store' -delete
for platform in $PLATFORMS; do
  mkdir -p "$STAGE/host-tools/$platform"
  cp -R "$HOST_TOOLS_DIR/$platform"/. "$STAGE/host-tools/$platform/"
  find "$STAGE/host-tools/$platform" -name '.DS_Store' -delete
done
for required in darwin-arm64 darwin-x86_64; do
  [ -f "$STAGE/host-tools/$required/manifest.json" ] || fail "bundle requires both Darwin host-tools dirs; missing $required (MAC_BUNDLE_PLATFORMS='$PLATFORMS')"
done

VERSION="$(cat "$REPO_ROOT/VERSION" 2>/dev/null || echo 0.0.0-dev)"
python3 - "$STAGE/BUNDLE.json" "$VERSION" $PLATFORMS <<'PY'
import json, sys, time
out, version = sys.argv[1], sys.argv[2]
platforms = sys.argv[3:]
data = {
    "schema": 1,
    "version": version,
    "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    "platforms": platforms,
    "contents": ["swift-apps", "host-tools"],
}
with open(out, "w", encoding="utf-8") as fh:
    fh.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
PY

( cd "$STAGE" && find . -type f ! -name SHA256SUMS | sed 's|^\./||' | LC_ALL=C sort | while IFS= read -r f; do
    printf '%s  %s\n' "$(shasum -a 256 "$f" | awk '{print $1}')" "$f"
  done > SHA256SUMS )
[ -s "$STAGE/SHA256SUMS" ] || fail "failed to create SHA256SUMS"

mkdir -p "$OUT"
ARCHIVE="$OUT/foxshuo-mac-bundle.tar.zst"
rm -f "$ARCHIVE" "$ARCHIVE.sha256"
log "compress $ARCHIVE"
( cd "$STAGE" && COPYFILE_DISABLE=1 tar -cf - . ) | zstd -19 -T0 -q -f -o "$ARCHIVE" -
[ -s "$ARCHIVE" ] || fail "archive was not created: $ARCHIVE"
DIGEST="$(shasum -a 256 "$ARCHIVE" | awk '{print $1}')"
printf '%s  %s\n' "$DIGEST" "$(basename "$ARCHIVE")" > "$ARCHIVE.sha256"
BYTES="$(wc -c < "$ARCHIVE" | tr -d ' ')"
rm -rf "$STAGE"

log "mac bundle ready"
printf '  archive : %s (%s bytes)\n' "$ARCHIVE" "$BYTES"
printf '  sha256  : %s\n' "$DIGEST"
printf '  checksum: %s\n' "$ARCHIVE.sha256"
printf '  verified: swift-apps (%s files), host-tools (%s)\n' "$swift_files" "$PLATFORMS"
cat <<EOF
  next    :
    1. Upload $(basename "$ARCHIVE") to an asset of a PRIVATE GitHub Release.
    2. Set repository secret MAC_BUNDLE_URL to its private release download URL
       (https://github.com/<owner>/<private-repo>/releases/download/<tag>/<asset>) and
       PRIVATE_ASSET_TOKEN (Contents: read on that private repo).
    3. Run prebuilt.yml on ubuntu-24.04; leave run_macos_jobs=false.
EOF
