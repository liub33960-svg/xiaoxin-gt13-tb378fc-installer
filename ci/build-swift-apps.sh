#!/usr/bin/env bash
# SPDX-License-Identifier: BSD-2-Clause-Patent
# Runs on a macos-26 runner: builds the Swift userland apps (foxshuoControl, foxshuoCamera,
# ErhaiTouchKeyboard + erhai-osk) from source into $SWIFT_APPS_OUT for the userland package.
# The app sources live under apps/<name>/ in the published repository; each app provides its own
# build script.  Only our own Swift sources are used (no Apple SDK files are shipped).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${REPO_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
APPS_DIR="${APPS_DIR:-$REPO_ROOT/apps}"
OUT="${SWIFT_APPS_OUT:-$REPO_ROOT/out/swift-apps}"
log()  { printf '\n==> %s\n' "$*"; }
fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

[ -d "$APPS_DIR" ] || fail "apps source directory not found: $APPS_DIR"
rm -rf "$OUT"; mkdir -p "$OUT"
built=0

run_app() { # run_app <dir-name> <script-name> <expected-artifact...>
  local name="$1" script_name="$2"
  local dir="$APPS_DIR/$name" script="$APPS_DIR/$name/$script_name"; shift 2
  [ -f "$script" ] || { log "skip $dir (no $script_name)"; return 0; }
  log "build $dir via $script_name"
  ( cd "$dir" && bash "$script_name" )
  local want
  for want in "$@"; do
    find "$dir" -maxdepth 6 -name "$want" -print -quit | grep -q . \
      || fail "$dir did not produce $want"
  done
  built=$((built + 1))
}

run_app foxshuoControl build_foxshuo_control.sh "foxshuoControl.app" "org.foxshuo.control.plist"
run_app foxshuoCamera  build.sh                    "foxshuoCamera.app"
run_app ErhaiTouchKeyboard build_local.sh         "ErhaiTouchKeyboard.app"
run_app zhiyuDsp       build.sh                    "zhiyu-dsp" "org.foxshuo.zhiyu-dsp.plist" "zhiyu-dsp.conf"

[ "$built" -ge 1 ] || fail "no Swift app was built from $APPS_DIR"

# Collect .app bundles + plists, strip Finder metadata / nested build dirs, ad-hoc sign is done by
# each app's own script.  Mach-O binaries are collected as-is (cdhash is computed at link time).
log "collect apps into $OUT"
for dir in "$APPS_DIR"/*/; do
  find "$dir" -maxdepth 6 \( -name '*.app' -o -name '*.plist' -o -name 'erhai-osk' -o -name 'zhiyu-dsp' -o -name 'zhiyu-dsp.conf' \) -print0 \
    | while IFS= read -r -d '' item; do
        rel="${item#"$APPS_DIR"/}"
        mkdir -p "$OUT/$(dirname "$rel")"
        cp -R "$item" "$OUT/$rel"
      done
done
find "$OUT" -name '.DS_Store' -delete
du -sh "$OUT"
log "swift apps ready in $OUT"
