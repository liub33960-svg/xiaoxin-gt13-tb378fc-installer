#!/usr/bin/env bash
# SPDX-License-Identifier: BSD-2-Clause-Patent
# Linux CI runner (ubuntu-24.04): cross-compile kernel, KEXT objects, userland and boot artifacts
# with the pinned build container + restored devkit caches (NO Apple 13 GiB inputs required), then
# stage them into the four public packages and run the compliance gate.
#
# Environment:
#   REPO_ROOT   repository root (default: two levels above this script or $GITHUB_WORKSPACE)
#   INPUTS      inputs tree holding iPhoneOS26.5.sdk/, MacOSX26.1.sdk/, kdk/ (default $REPO_ROOT/inputs)
#   BUILD       build output directory (default $REPO_ROOT/out/build)
#   STAGE       staging tree for the four packages (default $REPO_ROOT/out/stage)
#   DIST        final dist directory (default $REPO_ROOT/out/dist)
#   VERSION     version string (default: contents of $REPO_ROOT/VERSION)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${REPO_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
INPUTS="${INPUTS:-$REPO_ROOT/inputs}"
BUILD="${BUILD:-$REPO_ROOT/out/build}"
STAGE="${STAGE:-$REPO_ROOT/out/stage}"
DIST="${DIST:-$REPO_ROOT/out/dist}"
VERSION="${VERSION:-$(cat "$REPO_ROOT/VERSION" 2>/dev/null || echo 0.0.0-dev)}"
COMMIT="${GITHUB_SHA:-$(git -C "$REPO_ROOT" rev-parse HEAD 2>/dev/null || echo unknown)}"
JOBS="${JOBS:-$(nproc 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo 4)}"
export JOBS

log()  { printf '\n==> %s\n' "$*"; }
fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
require() { [ -e "$1" ] || fail "expected build product missing: $1"; }

cd "$REPO_ROOT"
[ -f tools/build ] || fail "tools/build not found in $REPO_ROOT (publish repo layout required)"
for d in "$(python3 -c 'import tomllib;print(tomllib.load(open("pins/devkit.lock.toml","rb"))["sdk_ios"]["directory"])')" \
         "$(python3 -c 'import tomllib;print(tomllib.load(open("pins/devkit.lock.toml","rb"))["sdk_macos"]["directory"])')" \
         kdk; do
  [ -d "$INPUTS/$d" ] || fail "devkit input missing: $INPUTS/$d (restore the private cache first)"
done
mkdir -p "$BUILD" "$STAGE/kernel" "$STAGE/kexts" "$STAGE/userland" "$STAGE/boot" "$DIST"
rm -rf "${STAGE:?}/kernel"/* "${STAGE:?}/boot"/* "${STAGE:?}/userland"/* "${STAGE:?}/kexts"/*

# ---------------------------------------------------------------------------------------------
# 1. Cross-compile with the pinned tools/build (container image pinned by pins/devkit.lock.toml).
#    Driver objects / userland targets are the same entry points as upstream; the fork adds the
#    bento stage0 + menu frames to `stage0` and keeps everything free of Apple's desktop inputs.
# ---------------------------------------------------------------------------------------------
log "build: kernel (XNU 26C91)"
python3 tools/build kernel --inputs "$INPUTS" --output "$BUILD"

log "build: native drivers (KEXT objects, all board modules)"
python3 tools/build drivers --inputs "$INPUTS" --output "$BUILD"

log "build: stage0 bento + boot artifacts (shim, dtb)"
python3 tools/build stage0 --inputs "$INPUTS" --output "$BUILD"
python3 tools/build boot   --inputs "$INPUTS" --output "$BUILD"

for target in graphics utilities wifi rotate torch dp camera; do
  log "build: userland/$target"
  python3 tools/build "$target" --inputs "$INPUTS" --output "$BUILD"
done

# Swift apps (foxshuoControl / foxshuoCamera / ErhaiTouchKeyboard + erhai-osk) are built on a
# macos-26 runner (see the separate job in prebuilt.yml) and downloaded into $SWIFT_APPS_DIR.
SWIFT_APPS_DIR="${SWIFT_APPS_DIR:-$REPO_ROOT/out/swift-apps}"
[ -d "$SWIFT_APPS_DIR" ] || fail "Swift app artifacts missing: $SWIFT_APPS_DIR (macos-26 job downloads them)"

# ---------------------------------------------------------------------------------------------
# 2. Stage the four public packages
# ---------------------------------------------------------------------------------------------
log "stage: kernel"
require "$BUILD/builder/out/k27/kernel.macho"
cp "$BUILD/builder/out/k27/kernel.macho" "$STAGE/kernel/kernel.macho"

log "stage: kexts"
require "$BUILD/native-kexts"
cp -R "$BUILD/native-kexts" "$STAGE/kexts/native-kexts"
rm -f "$STAGE/kexts/native-kexts"/*.log

log "stage: userland"
mkdir -p "$STAGE/userland"
for sub in graphics utilities wifi rotate torch dsp; do
  [ -d "$BUILD/$sub" ] && cp -R "$BUILD/$sub" "$STAGE/userland/$sub"
done
cp -R "$SWIFT_APPS_DIR"/. "$STAGE/userland/"
# host tools for macOS/Linux (apfsprogs, liblzfse, lz4) built by the host-tools job
# (ci/build-host-tools.sh -> artifact host-tools-* -> out/host-tools/<platform>/)
HOST_TOOLS_DIR="${HOST_TOOLS_DIR:-$REPO_ROOT/out/host-tools}"
[ -d "$HOST_TOOLS_DIR/linux-x86_64" ] || fail "host tools missing: $HOST_TOOLS_DIR/linux-x86_64 (host-tools job artifact)"
mkdir -p "$STAGE/userland/host-tools"
cp -R "$HOST_TOOLS_DIR"/. "$STAGE/userland/host-tools/"

log "stage: boot"
require "$BUILD/builder/out/k27/kernel.macho"
cp "$BUILD/stage0_bento_zhiyu.bin" "$STAGE/boot/stage0_bento_zhiyu.bin"
cp "$BUILD/boot/zhiyu-xnu-shim.bin" "$STAGE/boot/zhiyu-xnu-shim.bin"
cp "$BUILD/boot/zhiyu.hw.dtb"       "$STAGE/boot/zhiyu.hw.dtb"
cp "$REPO_ROOT/boot/bento/menu_macos.rgb565"   "$STAGE/boot/menu_macos.rgb565"
cp "$REPO_ROOT/boot/bento/menu_android.rgb565" "$STAGE/boot/menu_android.rgb565"
cp "$REPO_ROOT/tools/build-support/avbtool.py" "$STAGE/boot/avbtool.py"
cp "$REPO_ROOT/tools/build-support/avbtool.py.license" "$STAGE/boot/avbtool.py.license"
cp "$REPO_ROOT/resources/keys/avb_testkey_rsa4096.pem" "$STAGE/boot/avb_testkey_rsa4096.pem"
cp "$REPO_ROOT/resources/keys/NOTICE.txt" "$STAGE/boot/AVB_KEY_NOTICE.txt"
# config + board facts the installer needs at link time (plain TOML, no closed-source data)
mkdir -p "$STAGE/userland/config"
cp "$REPO_ROOT/resources/boards/tb378fc.toml" "$STAGE/userland/config/board.tb378fc.toml"
cp "$REPO_ROOT/resources/firmware/tb378fc.toml" "$STAGE/userland/config/firmware.tb378fc.toml"

# ---------------------------------------------------------------------------------------------
# 3. Package + compliance gate (fails the job on any SDK/firmware/privacy violation)
# ---------------------------------------------------------------------------------------------
log "package + compliance gate"
rm -rf "$DIST"; mkdir -p "$DIST"
python3 ci/package_prebuilt.py package --stage "$STAGE" --dist "$DIST" \
  --version "$VERSION" --commit "$COMMIT"
python3 ci/compliance_check.py "$DIST"

log "prebuilt dist ready in $DIST"
ls -l "$DIST"
