#!/usr/bin/env bash
# SPDX-License-Identifier: BSD-2-Clause-Patent
# Linux CI runner (ubuntu-24.04): build the TB378FC prebuilt packages with the REAL upstream
# interface, then stage them into the four public archives and run the compliance gate.
#
# Upstream interface used (verified against voiddel_26c91/tools/build and
# tools/build-support/prebuilt.py):
#
#   python3 tools/build prebuilt --inputs "$INPUTS" --output "$BUILD" --dist "$UPSTREAM_DIST"
#       -> prebuilt.py pack(output, inputs, dist, globals())
#
# That is the ONLY tools/build target that produces every upstream prebuilt product without calling
# collection().  Do NOT call:
#   * `tools/build drivers`   -> does not exist in tools/build (targets: kernel, collection, firmware,
#                                stage0, boot, volumes, graphics, desktop, wifi, rotate, krunkit,
#                                kernel-update, utilities, torch, virt, dp, camera, bundle, prebuilt)
#   * `tools/build boot|wifi|rotate|desktop|collection` -> invoke collection(), which needs Apple's
#     13 GiB desktop kernelcache (desktop_collection) and fails in this CI.
#
# `--output` and `--dist` MUST live outside REPO_ROOT (tools/build exits with "Build outside the
# source repository" otherwise).
#
# Staged product paths below are copied verbatim from tools/build-support/prebuilt.py pack() and the
# modules it calls; every `$BUILD/...` path is asserted by `require` before use.
#
# Our own boot pieces that upstream tools/build does NOT produce:
#   * boot/bento/stage0_bento_zhiyu.c -> compiled here for aarch64-none-elf and its .text section
#     extracted as stage0_bento_zhiyu.bin (upstream `tools/build stage0` only makes stage0.bin)
#   * boot/bento/zhiyu-xnu-shim.bin, boot/bento/zhiyu.hw.dtb -> prebuilt bare-metal artifacts
#     carried in the publish repo (upstream's boot archive carries different ESP parts:
#     erhai-esp.fd / UniXNU.efi / Ext4Dxe.efi / boot-inputs/esp-shim.bin / boot-inputs/erhai-hw.dtb)
#
# Environment:
#   REPO_ROOT       repository root (default: one level above this script / $GITHUB_WORKSPACE)
#   INPUTS          inputs tree: iPhoneOS26.5.sdk/, MacOSX26.1.sdk/, kdk/ (+ upstream product cache)
#   BUILD           upstream --output (default ${RUNNER_TEMP:-/tmp}/foxshuo-build/upstream)
#   UPSTREAM_DIST   upstream --dist   (default ${RUNNER_TEMP:-/tmp}/foxshuo-build/upstream-dist)
#   STAGE           staging tree for the four public packages (default $REPO_ROOT/out/stage)
#   DIST            final dist directory (default $REPO_ROOT/out/dist)
#   VERSION         version string (default: contents of $REPO_ROOT/VERSION)
#   PREBUILT_SKIP_BUILD=1  reuse an existing $BUILD / $UPSTREAM_DIST without running tools/build
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${REPO_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
INPUTS="${INPUTS:-$REPO_ROOT/inputs}"
RUN_TMP="${RUNNER_TEMP:-/tmp}"
BUILD="${BUILD:-$RUN_TMP/foxshuo-build/upstream}"
UPSTREAM_DIST="${UPSTREAM_DIST:-$RUN_TMP/foxshuo-build/upstream-dist}"
STAGE="${STAGE:-$REPO_ROOT/out/stage}"
DIST="${DIST:-$REPO_ROOT/out/dist}"
VERSION="${VERSION:-$(cat "$REPO_ROOT/VERSION" 2>/dev/null || echo 0.0.0-dev)}"
COMMIT="${GITHUB_SHA:-$(git -C "$REPO_ROOT" rev-parse HEAD 2>/dev/null || echo unknown)}"
JOBS="${JOBS:-$(nproc 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo 4)}"
BENTO_DIR="${BENTO_DIR:-$REPO_ROOT/boot/bento}"
export JOBS

log()  { printf '\n==> %s\n' "$*"; }
fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
require() { [ -e "$1" ] || fail "expected build product missing: $1"; }

check_outside_repo() { # check_outside_repo <path> <label>
  python3 - "$1" "$REPO_ROOT" "$2" <<'PY'
import sys
from pathlib import Path
path, repo = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
if path == repo or path.is_relative_to(repo):
    raise SystemExit(f"ERROR: {sys.argv[3]} ({path}) must be outside REPO_ROOT ({repo}); "
                     "tools/build refuses --output/--dist inside the source repository")
PY
}

cd "$REPO_ROOT"
[ -f tools/build ] || fail "tools/build not found in $REPO_ROOT (publish repo layout required)"
[ -f tools/installer-build ] || fail "tools/installer-build missing in $REPO_ROOT: tools/build prebuilt calls it to seal PREBUILT-SHA256SUMS. Re-run ci/assemble-publish-repo.sh (it keeps upstream tools/installer-build)."
if [ "${PREBUILT_SKIP_BUILD:-0}" != "1" ]; then
  check_outside_repo "$BUILD" "BUILD"
  check_outside_repo "$UPSTREAM_DIST" "UPSTREAM_DIST"
fi

for d in "$(python3 -c 'import tomllib;print(tomllib.load(open("pins/devkit.lock.toml","rb"))["sdk_ios"]["directory"])')" \
         "$(python3 -c 'import tomllib;print(tomllib.load(open("pins/devkit.lock.toml","rb"))["sdk_macos"]["directory"])')" \
         kdk; do
  [ -d "$INPUTS/$d" ] || fail "devkit input missing: $INPUTS/$d (restore the private cache first)"
done
# The publish repo's tools/build must carry the v2 overlay KDK hook (applied by
# ci/assemble-publish-repo.sh): reuse $INPUTS/kdk headers instead of downloading the Apple KDK dmg.
grep -q "inputs / 'kdk'" tools/build \
  || fail "tools/build lacks the v2 INPUTS/kdk reuse hook; rebuild the publish repo with ci/assemble-publish-repo.sh"

for f in stage0_bento_zhiyu.c zhiyu-xnu-shim.bin zhiyu.hw.dtb menu_macos.rgb565 menu_android.rgb565; do
  require "$BENTO_DIR/$f"
done

mkdir -p "$STAGE" "$DIST"
rm -rf "${STAGE:?}/kernel" "${STAGE:?}/kexts" "${STAGE:?}/userland" "${STAGE:?}/boot"
mkdir -p "$STAGE/kernel" "$STAGE/kexts" "$STAGE/userland" "$STAGE/boot"

# ---------------------------------------------------------------------------------------------
# 1. Upstream build: the real `tools/build prebuilt` entry point (all four erhai-prebuilt archives
#    + manifest + SUMS). It refuses to write inside the repository; both paths are outside.
# ---------------------------------------------------------------------------------------------
if [ "${PREBUILT_SKIP_BUILD:-0}" = "1" ]; then
  log "reuse existing upstream build (PREBUILT_SKIP_BUILD=1): $BUILD / $UPSTREAM_DIST"
else
  # Minimal extra compile inputs beyond the SDK/KDK devkit cache.  prebuilt.yml stages them from
  # secrets.BUILD_EXTRAS_URL (archive built locally by ci/pack-build-extras.sh); they live only on
  # the runner for the compile and are removed by the workflow's `if: always()` cleanup step:
  #   * inputs/apple/<build>/<member>: pinned Apple desktop_collection member (tools/build
  #     ensure_display_abi copies it to driver-inputs/apple and decompresses it)
  #   * firmware/vendor/zhiyu/*: board vendor firmware (boards/zhiyu/modules.toml sets
  #     firmware = ../../firmware/vendor/zhiyu; firmware()/wifi.py/drivers.py read it at build time)
  KC_REL="$(python3 -c 'import tomllib; d = tomllib.load(open("pins/kernel-build.lock.toml", "rb"))["desktop_collection"]; print(d["build"] + "/" + d["member"])')"
  [ -f "$INPUTS/apple/$KC_REL" ] || fail "Apple desktop_collection input missing: $INPUTS/apple/$KC_REL (staged from secrets.BUILD_EXTRAS_URL; build the archive locally with bash ci/pack-build-extras.sh)"
  [ -n "$(find "$REPO_ROOT/firmware/vendor/zhiyu" -type f ! -name README.md -print -quit 2>/dev/null || true)" ] \
    || fail "vendor firmware missing under $REPO_ROOT/firmware/vendor/zhiyu (staged from secrets.BUILD_EXTRAS_URL; build the archive locally with bash ci/pack-build-extras.sh)"
  log "tools/build prebuilt (zhiyu sources: kernel + KEXT objects + graphics/utilities/wifi/rotate)"
  rm -rf "${BUILD:?}" "${UPSTREAM_DIST:?}"
  mkdir -p "$BUILD" "$UPSTREAM_DIST"
  ERHAI_PULL_IMAGE="${ERHAI_PULL_IMAGE:-1}" FOXSHUO_ZHIYU_SOURCES_ONLY=1 python3 tools/build prebuilt --inputs "$INPUTS" --output "$BUILD" --dist "$UPSTREAM_DIST"
fi

require "$UPSTREAM_DIST/prebuilt-manifest.json"
if [ "${PREBUILT_SKIP_BUILD:-0}" = "1" ]; then
  for archive in erhai-prebuilt-kernel.tar.zst erhai-prebuilt-userland.tar.zst \
                 erhai-prebuilt-boot.tar.zst erhai-prebuilt-host-tools.tar.zst; do
    require "$UPSTREAM_DIST/$archive"
  done
fi

# ---------------------------------------------------------------------------------------------
# 2. Our bento Stage 0: compile boot/bento/stage0_bento_zhiyu.c for aarch64-none-elf and keep the
#    pure .text section (zero relocations, <= 8192 B). `tools/build stage0` only builds the
#    upstream stage0.bin, never this file.
# ---------------------------------------------------------------------------------------------
BENTO_CC="${BENTO_CC:-clang}"
command -v "$BENTO_CC" >/dev/null 2>&1 \
  || fail "clang not found (needed to compile $BENTO_DIR/stage0_bento_zhiyu.c for aarch64-none-elf; apt-get install clang)"
BENTO_WORK="$BUILD/bento-stage0"
mkdir -p "$BENTO_WORK"
log "compile boot/bento/stage0_bento_zhiyu.c (aarch64-none-elf, .text only, <= 8192 B)"
"$BENTO_CC" --target=aarch64-none-elf -Os -ffreestanding -fno-pic -fno-pie \
  -fno-stack-protector -fno-asynchronous-unwind-tables \
  -c "$BENTO_DIR/stage0_bento_zhiyu.c" -o "$BENTO_WORK/stage0_bento_zhiyu.o"
python3 - "$BENTO_WORK/stage0_bento_zhiyu.o" "$BENTO_WORK/stage0_bento_zhiyu.bin" <<'PY'
import struct
import sys
from pathlib import Path

data = Path(sys.argv[1]).read_bytes()
if data[:4] != b"\x7fELF" or data[4] != 2 or data[5] != 1:
    raise SystemExit("stage0_bento_zhiyu.o is not a 64-bit little-endian ELF object")
e_shoff, = struct.unpack_from("<Q", data, 0x28)
e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<HHH", data, 0x3A)
sections = []
for i in range(e_shnum):
    off = e_shoff + i * e_shentsize
    (name, typ, flags, addr, offset, size, link, info, align, entsize) = struct.unpack_from(
        "<IIQQQQIIQQ", data, off)
    sections.append((name, offset, size))
str_off = sections[e_shstrndx][1]
text = None
for name, offset, size in sections:
    end = data.index(b"\0", str_off + name)
    if data[str_off + name:end] == b".text":
        text = data[offset:offset + size]
        break
if text is None:
    raise SystemExit("stage0_bento_zhiyu.o has no .text section")
if not 1 <= len(text) <= 8192:
    raise SystemExit(f"stage0_bento_zhiyu.bin would be {len(text)} B (must be 1..8192 B)")
Path(sys.argv[2]).write_bytes(text)
print(f"stage0_bento_zhiyu.bin: {len(text)} B (pure .text)")
PY

# Swift apps (foxshuoControl / foxshuoCamera / ErhaiTouchKeyboard + erhai-osk) come either from the
# optional macOS job or from the private mac bundle built locally with ci/build-mac-bundle.sh
# (prebuilt.yml extracts both into $SWIFT_APPS_DIR on ubuntu-24.04).
SWIFT_APPS_DIR="${SWIFT_APPS_DIR:-$REPO_ROOT/out/swift-apps}"
[ -d "$SWIFT_APPS_DIR" ] || fail "Swift app artifacts missing: $SWIFT_APPS_DIR (provide secrets.MAC_BUNDLE_URL from ci/build-mac-bundle.sh, or run workflow_dispatch with run_macos_jobs=true)"

# ---------------------------------------------------------------------------------------------
# 3. Stage the four public packages from REAL upstream pack() paths
# ---------------------------------------------------------------------------------------------
log "stage: kernel"
# prebuilt.py pack(): ('builder/out/k27/kernel.macho', output / 'builder/out/k27/kernel.macho', ...)
require "$BUILD/builder/out/k27/kernel.macho"
cp "$BUILD/builder/out/k27/kernel.macho" "$STAGE/kernel/kernel.macho"

log "stage: kexts"
# prebuilt.py pack(): builder / _driver_artifacts(output, group, persistent=True) writes
# native-kexts/<Module>/... + native-kexts/<Module>.json and persistent-kexts/NativeUfs/... + .json
require "$BUILD/native-kexts"
require "$BUILD/persistent-kexts/NativeUfs"
mkdir -p "$STAGE/kexts/native-kexts" "$STAGE/kexts/persistent-kexts"
cp -R "$BUILD/native-kexts"/. "$STAGE/kexts/native-kexts/"
cp -R "$BUILD/persistent-kexts"/. "$STAGE/kexts/persistent-kexts/"
find "$STAGE/kexts" -type f -name '*.log' -delete

log "stage: userland (graphics + utilities + wifi + rotate + krunkit + Swift apps + host-tools)"
# Real pack() members (prebuilt.py pack()):
#   graphics/TurnipMetal.bundle/**, graphics/adreno-firmware, graphics/erhai-metal-probe
#   utilities/install/**, wifi/install/** (minus Library/Firmware vendor blobs),
#   rotate/install/**, krunkit/install/**
require "$BUILD/graphics/TurnipMetal.bundle"
require "$BUILD/graphics/adreno-firmware"
require "$BUILD/graphics/erhai-metal-probe"
require "$BUILD/utilities/install"
require "$BUILD/wifi/install"
require "$BUILD/rotate/install"
mkdir -p "$STAGE/userland/graphics" "$STAGE/userland/utilities/install" \
         "$STAGE/userland/wifi/install" "$STAGE/userland/rotate/install"
cp -R "$BUILD/graphics/TurnipMetal.bundle" "$STAGE/userland/graphics/TurnipMetal.bundle"
cp "$BUILD/graphics/adreno-firmware" "$STAGE/userland/graphics/adreno-firmware"
cp "$BUILD/graphics/erhai-metal-probe" "$STAGE/userland/graphics/erhai-metal-probe"
cp -R "$BUILD/utilities/install"/. "$STAGE/userland/utilities/install/"
rm -f "$STAGE/userland/utilities/install/usr/local/bin/erhai-bt-probe" \
      "$STAGE/userland/utilities/install/usr/local/bin/erhai-abi-probe"
cp -R "$BUILD/wifi/install"/. "$STAGE/userland/wifi/install/"
# pack() skips wifi/install/Library/Firmware/** (stock WCN7860 blobs, never in a public archive)
rm -rf "$STAGE/userland/wifi/install/Library/Firmware"
cp -R "$BUILD/rotate/install"/. "$STAGE/userland/rotate/install/"
if [ -d "$BUILD/krunkit/install" ]; then
  mkdir -p "$STAGE/userland/krunkit/install"
  cp -R "$BUILD/krunkit/install"/. "$STAGE/userland/krunkit/install/"
fi
cp -R "$SWIFT_APPS_DIR"/. "$STAGE/userland/"
# Host tools for Linux (apfsprogs, liblzfse, lz4) are REQUIRED from the ubuntu host-tools job
# (ci/build-host-tools.sh --platform linux-x86_64 -> artifact host-tools-linux-x86_64).
# The darwin-* directories are OPTIONAL: they come from the optional macOS host-tools job or from
# the private mac bundle (ci/build-mac-bundle.sh); copy whichever platform dirs are present.
HOST_TOOLS_DIR="${HOST_TOOLS_DIR:-$REPO_ROOT/out/host-tools}"
[ -d "$HOST_TOOLS_DIR/linux-x86_64" ] || fail "host tools missing: $HOST_TOOLS_DIR/linux-x86_64 (required linux-x86_64 host-tools job artifact)"
mkdir -p "$STAGE/userland/host-tools"
cp -R "$HOST_TOOLS_DIR"/. "$STAGE/userland/host-tools/"
for p in linux-x86_64 darwin-arm64 darwin-x86_64; do
  if [ -d "$HOST_TOOLS_DIR/$p" ]; then
    log "host-tools included: $p"
  else
    log "host-tools optional platform not provided: $p"
  fi
done
# Pad local boot_a updater: pure-Python foxshuo modules + minimal upstream tree + darwin-arm64 lz4 CLI.
# It ships both as userland/pad-updater/ (packaged as the standalone foxshuo-pad-updater Release asset)
# and inside the installed Project image at /usr/local/libexec/foxshuo-pad-update/.
PAD_LZ4="$HOST_TOOLS_DIR/darwin-arm64/lz4"
[ -f "$PAD_LZ4" ] || fail "missing darwin-arm64 lz4 CLI: $PAD_LZ4 (host-tools darwin-arm64 is required for the Pad updater)"
log "stage: pad-updater (foxshuo-pad-update + lz4)"
python3 ci/stage_pad_updater.py --repo "$REPO_ROOT" --out "$STAGE/userland/pad-updater" --lz4 "$PAD_LZ4"
mkdir -p "$STAGE/userland/utilities/install/usr/local/libexec"
rm -rf "$STAGE/userland/utilities/install/usr/local/libexec/foxshuo-pad-update"
cp -R "$STAGE/userland/pad-updater" "$STAGE/userland/utilities/install/usr/local/libexec/foxshuo-pad-update"
# config + board facts the installer needs at link time (plain TOML, no closed-source data)
mkdir -p "$STAGE/userland/config"
cp "$REPO_ROOT/resources/boards/tb378fc.toml" "$STAGE/userland/config/board.tb378fc.toml"
cp "$REPO_ROOT/resources/firmware/tb378fc.toml" "$STAGE/userland/config/firmware.tb378fc.toml"

log "stage: boot"
# stage0_bento_zhiyu.bin: compiled above from boot/bento/stage0_bento_zhiyu.c (not from tools/build)
cp "$BENTO_WORK/stage0_bento_zhiyu.bin" "$STAGE/boot/stage0_bento_zhiyu.bin"
# These two are our own bare-metal artifacts shipped in boot/bento/; upstream tools/build produces
# different ESP boot parts (boot-inputs/esp-shim.bin, boot-inputs/erhai-hw.dtb), not these files.
cp "$BENTO_DIR/zhiyu-xnu-shim.bin" "$STAGE/boot/zhiyu-xnu-shim.bin"
cp "$BENTO_DIR/zhiyu.hw.dtb" "$STAGE/boot/zhiyu.hw.dtb"
cp "$BENTO_DIR/menu_macos.rgb565" "$STAGE/boot/menu_macos.rgb565"
cp "$BENTO_DIR/menu_android.rgb565" "$STAGE/boot/menu_android.rgb565"
cp "$REPO_ROOT/tools/build-support/avbtool.py" "$STAGE/boot/avbtool.py"
cp "$REPO_ROOT/tools/build-support/avbtool.py.license" "$STAGE/boot/avbtool.py.license"
cp "$REPO_ROOT/resources/keys/avb_testkey_rsa4096.pem" "$STAGE/boot/avb_testkey_rsa4096.pem"
cp "$REPO_ROOT/resources/keys/NOTICE.txt" "$STAGE/boot/AVB_KEY_NOTICE.txt"

# ---------------------------------------------------------------------------------------------
# 4. Package + compliance gate (fails the job on any SDK/firmware/privacy violation)
# ---------------------------------------------------------------------------------------------
log "package + compliance gate"
rm -rf "$DIST"; mkdir -p "$DIST"
python3 ci/package_prebuilt.py package --stage "$STAGE" --dist "$DIST" \
  --version "$VERSION" --commit "$COMMIT"
python3 ci/compliance_check.py "$DIST"

log "prebuilt dist ready in $DIST"
ls -l "$DIST"
