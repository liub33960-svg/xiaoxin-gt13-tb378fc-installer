#!/usr/bin/env bash
# SPDX-License-Identifier: BSD-2-Clause-Patent
# Assemble the user-facing release bundle:
#   out/release/
#     installer.img, zhiyu-prebuilt-{kernel,kexts,userland,boot}.tar.zst, prebuilt-manifest.json,
#     PREBUILT-SHA256SUMS                                  (from dist)
#     install.sh, install.cmd                              (entries for macOS/Linux and Windows)
#     installer/foxshuo/*.py                               (shared pure-stdlib core, all platforms)
#     python-embed/                                        (pinned official embeddable Python, Windows)
#     udev/70-foxshuo-tb378fc.rules                        (Linux serial permissions)
#     pad-update-manifest.json, foxshuoControl.app.zip, foxshuoCamera.app.zip,  (lightweight Pad local-update
#     ErhaiTouchKeyboard.tar.gz, zhiyu-dsp.tar.gz, foxshuo-defaults.tar.gz,     assets, also standalone Release assets)
#     foxshuo-pad-updater.tar.gz
#
# Usage: bash ci/stage-release.sh [DIST_DIR] [RELEASE_DIR]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${REPO_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
DIST="${1:-${DIST:-$REPO_ROOT/out/dist}}"
RELEASE="${2:-${RELEASE:-$REPO_ROOT/out/release}}"

fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
log()  { printf '\n==> %s\n' "$*"; }

cd "$REPO_ROOT"
[ -f "$DIST/PREBUILT-SHA256SUMS" ] || fail "missing $DIST/PREBUILT-SHA256SUMS"
[ -f "$DIST/installer.img" ] || fail "missing $DIST/installer.img"
[ -f src/scripts/install.sh ] || fail "missing src/scripts/install.sh"
[ -f src/scripts/install.cmd ] || fail "missing src/scripts/install.cmd"

log "reset $RELEASE"
rm -rf "${RELEASE:?}"
mkdir -p "$RELEASE"

log "copy dist assets"
cp "$DIST"/. "$RELEASE"/ -R

log "copy entries + shared Python core"
install -m 755 src/scripts/install.sh "$RELEASE/install.sh"
install -m 644 src/scripts/install.cmd "$RELEASE/install.cmd"
install -m 755 src/scripts/点我打开图形安装界面.command "$RELEASE/点我打开图形安装界面.command"
install -m 644 src/scripts/双击打开图形安装界面.bat "$RELEASE/双击打开图形安装界面.bat"
mkdir -p "$RELEASE/installer"
cp -R src/installer/foxshuo "$RELEASE/installer/foxshuo"
find "$RELEASE/installer" -name '__pycache__' -type d -prune -exec rm -rf {} +
find "$RELEASE/installer" -name '*.pyc' -delete

log "copy resources + pinned apple lock"
mkdir -p "$RELEASE/resources" "$RELEASE/pins"
for sub in boards firmware keys; do
  if [ -d "resources/$sub" ]; then
    cp -R "resources/$sub" "$RELEASE/resources/$sub"
  fi
done
[ -f pins/apple.lock.toml ] && cp pins/apple.lock.toml "$RELEASE/pins/apple.lock.toml"

log "copy Linux udev rule"
mkdir -p "$RELEASE/udev"
cp resources/udev/70-foxshuo-tb378fc.rules "$RELEASE/udev/"

log "build Pad local-update packages + manifest"
pad_version="${RELEASE_VERSION:-}"
if [ -z "$pad_version" ] && [ -f "$REPO_ROOT/VERSION" ]; then
  pad_version="$(tr -d '\r\n' < "$REPO_ROOT/VERSION")"
fi
pad_tag="${RELEASE_TAG:-${GITHUB_REF_NAME:-}}"
pad_args=(--dist "$DIST" --release "$RELEASE" --repo "$REPO_ROOT" --version "$pad_version" --tag "$pad_tag")
pad_commit="${RELEASE_COMMIT:-${GITHUB_SHA:-}}"
if [ -n "$pad_commit" ]; then
  pad_args+=(--commit "$pad_commit")
fi
if [ -n "${PAD_UPDATE_PUBLISHED_AT:-}" ]; then
  pad_args+=(--published-at "$PAD_UPDATE_PUBLISHED_AT")
elif [ -z "${SOURCE_DATE_EPOCH:-}" ]; then
  pad_args+=(--published-at "$(date -u +%Y-%m-%dT%H:%M:%SZ)")
fi
if [ -n "${RELEASE_SUMMARY:-}" ]; then
  pad_args+=(--summary "$RELEASE_SUMMARY")
fi
if [ -n "${PAD_UPDATER_LZ4:-}" ]; then
  pad_args+=(--lz4 "$PAD_UPDATER_LZ4")
fi
python3 ci/pad_update.py build "${pad_args[@]}"

log "fetch + verify + unpack bundled python-embed (Windows)"
bash ci/fetch-python-embed.sh "$RELEASE"

log "verify release invariants"
[ -f "$RELEASE/python-embed/python.exe" ] || fail "python-embed/python.exe missing"
python3 - "$RELEASE" <<'PY' || fail "release invariants failed"
import sys
from pathlib import Path
root = Path(sys.argv[1])
cmd = (root / "install.cmd").read_text(encoding="utf-8")
assert "python-embed" in cmd and "host-run" in cmd, "install.cmd does not reference python-embed/host-run"
assert (root / "installer" / "foxshuo" / "__init__.py").is_file(), "shared core missing"
assert (root / "python-embed" / "python312._pth").is_file(), "python312._pth missing"
pth = (root / "python-embed" / "python312._pth").read_text(encoding="utf-8")
assert "..\\installer" in pth.replace("/", "\\"), pth
sh = (root / "install.sh").read_text(encoding="utf-8")
assert "host-run" in sh and "find_python_pkg" in sh
print("release tree ok:", sorted(p.name for p in root.iterdir()))
PY

[ ! -e "$RELEASE/foxshuo-backup" ] || fail "release dir contains stray foxshuo-backup"
[ -z "$(find "$RELEASE" -name '__pycache__' -print -quit)" ] || fail "release dir contains __pycache__"
for pad_asset in pad-update-manifest.json foxshuoControl.app.zip foxshuoCamera.app.zip \
                 ErhaiTouchKeyboard.tar.gz zhiyu-dsp.tar.gz foxshuo-defaults.tar.gz \
                 foxshuo-pad-updater.tar.gz; do
  [ -f "$RELEASE/$pad_asset" ] || fail "missing Pad update asset: $pad_asset"
done
for prebuilt_asset in zhiyu-prebuilt-kernel.tar.zst zhiyu-prebuilt-kexts.tar.zst \
                      zhiyu-prebuilt-userland.tar.zst zhiyu-prebuilt-boot.tar.zst \
                      PREBUILT-SHA256SUMS prebuilt-manifest.json; do
  [ -f "$RELEASE/$prebuilt_asset" ] || fail "missing Mode C / prebuilt release asset: $prebuilt_asset"
done

log "compliance gate on release bundle"
python3 ci/compliance_check.py "$RELEASE"
log "release bundle ready in $RELEASE ($(du -sh "$RELEASE" | awk '{print $1}'))"
