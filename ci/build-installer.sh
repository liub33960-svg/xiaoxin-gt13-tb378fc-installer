#!/usr/bin/env bash
# SPDX-License-Identifier: BSD-2-Clause-Patent
# Build installer.img (<= 96 MiB, Android boot header v2 for `fastboot boot`, zero flash) with the
# PREBUILT-SHA256SUMS of the current prebuilt dist embedded, then append it to the SUMS and re-run
# the compliance gate.  Boot v2 is required: a boot v4 image makes TB378FC's ABL load the on-disk
# stock vendor_boot/init_boot and ignore our ramdisk (it boots stock Android instead).
#
# The builder lives in installer-build/ (build_installer.py + boot_v2.py + boot_v4.py + init):
#   * "hybrid"   (default): kernel taken from the stock .278 boot_a (--stock-boot-a), our slim
#                initramfs; DTB from INSTALLER_DTB or extracted from INSTALLER_VENDOR_BOOT, unless
#                INSTALLER_ALLOW_NO_DTB=1 (experiment only).
#   * "mainline": INSTALLER_KERNEL_IMAGE (arm64 Image, plain or gzip) + same DTB sources.
#
# Environment: REPO_ROOT, DIST, INSTALLER_OUT, INSTALLER_KERNEL (hybrid|mainline),
#              INSTALLER_SYSROOT, INSTALLER_KERNEL_IMAGE, INSTALLER_DTB, INSTALLER_VENDOR_BOOT,
#              STOCK_BOOT_A, INSTALLER_ALLOW_NO_DTB, INSTALLER_MODULES_DIR, VERSION
#              INSTALLER_MODULES_DIR  directory with the 57 vendor .ko (+ modules.load) built by
#                                     ci/extract-vendor-modules.py; default out/vendor-modules when
#                                     present (without modules the GKI kernel has no UDC driver and
#                                     /dev/ttyGS0 never appears)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${REPO_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
DIST="${DIST:-$REPO_ROOT/out/dist}"
INSTALLER_OUT="${INSTALLER_OUT:-$REPO_ROOT/out/installer}"
INSTALLER_KERNEL="${INSTALLER_KERNEL:-hybrid}"
SYSROOT="${INSTALLER_SYSROOT:-$REPO_ROOT/out/installer-sysroot}"
VERSION="${VERSION:-$(cat "$REPO_ROOT/VERSION" 2>/dev/null || echo 0.0.0-dev)}"
MAX_BYTES=$((96 * 1024 * 1024))

log()  { printf '\n==> %s\n' "$*"; }
fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
cd "$REPO_ROOT"

[ -f "$DIST/PREBUILT-SHA256SUMS" ] || fail "missing $DIST/PREBUILT-SHA256SUMS (run build-prebuilt.sh first)"
[ -f installer-build/build_installer.py ] || fail "installer-build/build_installer.py not found in $REPO_ROOT"
mkdir -p "$INSTALLER_OUT"

# SUMS without an installer.img line is what gets embedded into the initramfs.
python3 - "$DIST" "$INSTALLER_OUT/prebuilt.sha256" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, str(Path("ci").resolve()))
import package_prebuilt
Path(sys.argv[2]).write_text(package_prebuilt.embed_sums_text(Path(sys.argv[1])), encoding="utf-8")
PY

log "prepare Ubuntu arm64 installer sysroot"
if [ ! -f "$SYSROOT/usr/bin/busybox" ] && [ -z "${INSTALLER_SYSROOT:-}" ]; then
  bash ci/fetch-installer-sysroot.sh "$SYSROOT"
fi
[ -x "$SYSROOT/usr/bin/busybox" ] || fail "installer sysroot at $SYSROOT is missing usr/bin/busybox (run ci/fetch-installer-sysroot.sh or set INSTALLER_SYSROOT to a prepared sysroot)"

TABLET_TOOLS_DIR="${TABLET_TOOLS_DIR:-$REPO_ROOT/out/tablet-tools}"
if [ "$INSTALLER_KERNEL" = "mainline" ] && [ -z "${INSTALLER_KERNEL_IMAGE:-}" ] && [ -f "$TABLET_TOOLS_DIR/Image" ]; then
  INSTALLER_KERNEL_IMAGE="$TABLET_TOOLS_DIR/Image"
fi
if [ "$INSTALLER_KERNEL" = "mainline" ] && [ -z "${INSTALLER_DTB:-}" ] && [ -z "${INSTALLER_VENDOR_BOOT:-}" ] && [ -f "$TABLET_TOOLS_DIR/tb378fc.dtb" ]; then
  INSTALLER_DTB="$TABLET_TOOLS_DIR/tb378fc.dtb"
fi

ARGS=(--sysroot "$SYSROOT" --out "$INSTALLER_OUT" --version "$VERSION"
      --kernel-source "$INSTALLER_KERNEL" --prebuilt-sums "$INSTALLER_OUT/prebuilt.sha256")
[ -n "${INSTALLER_DTB:-}" ] && ARGS+=(--dtb "$INSTALLER_DTB")
[ -n "${INSTALLER_VENDOR_BOOT:-}" ] && ARGS+=(--vendor-boot "$INSTALLER_VENDOR_BOOT")
if [ -d "$TABLET_TOOLS_DIR/bin" ] && [ -f "$TABLET_TOOLS_DIR/bin/mkapfs" ]; then
  ARGS+=(--tablet-tools "$TABLET_TOOLS_DIR/bin")
  log "ship tablet APFS tools from $TABLET_TOOLS_DIR/bin"
fi
APFS_KO_PATH="${APFS_KO:-$TABLET_TOOLS_DIR/apfs.ko}"
if [ "$INSTALLER_KERNEL" = "mainline" ] && [ -f "$APFS_KO_PATH" ]; then
  ARGS+=(--apfs-ko "$APFS_KO_PATH")
  log "ship linux-apfs-rw module from $APFS_KO_PATH"
fi
if [ -f "$REPO_ROOT/image/system_disk.py" ] && [ -f "$REPO_ROOT/tools/board.py" ]; then
  ARGS+=(--upstream "$REPO_ROOT")
  log "ship upstream assembly runtime from $REPO_ROOT"
fi
if [ "$INSTALLER_KERNEL" = "hybrid" ]; then
  [ -n "${STOCK_BOOT_A:-}" ] || fail "hybrid route needs STOCK_BOOT_A=<stock .278 boot_a image> (never committed; see docs/GITHUB_CI_FIRST_RUN.md)"
  ARGS+=(--stock-boot-a "$STOCK_BOOT_A")
elif [ "$INSTALLER_KERNEL" = "mainline" ]; then
  [ -n "${INSTALLER_KERNEL_IMAGE:-}" ] || fail "mainline route needs INSTALLER_KERNEL_IMAGE=<arm64 Linux Image>"
  ARGS+=(--kernel "$INSTALLER_KERNEL_IMAGE")
else
  fail "unknown INSTALLER_KERNEL=$INSTALLER_KERNEL (hybrid|mainline)"
fi
[ -n "${INSTALLER_ALLOW_NO_DTB:-}" ] && ARGS+=(--allow-no-dtb)

# Vendor kernel modules (GKI hybrid kernel needs dwc3-msm.ko + its clock/PHY/regulator/IOMMU
# chain in initramfs; mainline 7.4 builds USB/UDC/UFS/FB in and skips GKI vendor .ko files).
MODULES_DIR="${INSTALLER_MODULES_DIR:-}"
SHIPPED_MODULES_DIR=""
if [ "$INSTALLER_KERNEL" = "mainline" ] && [ "${INSTALLER_MAINLINE_MODULES:-0}" != "1" ]; then
  log "mainline kernel: skipping GKI vendor modules (USB/UDC/UFS/FB drivers built-in)"
else
  if [ -z "$MODULES_DIR" ] && [ -d "$REPO_ROOT/out/vendor-modules" ]; then
    MODULES_DIR="$REPO_ROOT/out/vendor-modules"
  fi
  if [ -n "$MODULES_DIR" ]; then
    [ -d "$MODULES_DIR" ] || fail "INSTALLER_MODULES_DIR is not a directory: $MODULES_DIR"
    ko_count="$(find "$MODULES_DIR" -maxdepth 1 -type f -name '*.ko' | wc -l | tr -d ' ')"
    [ "$ko_count" -gt 0 ] || fail "no *.ko in INSTALLER_MODULES_DIR=$MODULES_DIR (run ci/extract-vendor-modules.py)"
    [ -f "$MODULES_DIR/modules.load" ] || printf 'warning: %s has no modules.load; init will use multi-pass insmod\n' "$MODULES_DIR" >&2
    ARGS+=(--modules "$MODULES_DIR")
    SHIPPED_MODULES_DIR="$MODULES_DIR"
    log "ship $ko_count vendor kernel modules from $MODULES_DIR"
  else
    printf 'warning: no vendor modules (INSTALLER_MODULES_DIR / out/vendor-modules missing): the GKI kernel has no UDC driver, /dev/ttyGS0 will NOT come up (run ci/extract-vendor-modules.py)\n' >&2
  fi
fi

log "build installer.img with installer-build/ (kernel mode: $INSTALLER_KERNEL)"
python3 installer-build/build_installer.py "${ARGS[@]}"

IMG="$INSTALLER_OUT/installer.img"
[ -f "$IMG" ] || fail "installer-build did not produce $IMG"
size=$(wc -c < "$IMG" | tr -d ' ')
log "installer.img size: $size bytes ($(awk -v s="$size" 'BEGIN{printf "%.2f", s/1048576}') MiB, limit 96.00 MiB)"
[ "$size" -le "$MAX_BYTES" ] || fail "installer.img exceeds the 96 MiB budget ($size > $MAX_BYTES)"

# The embedded SUMS recorded in build.json must be exactly the dist SUMS (minus installer.img).
python3 - "$INSTALLER_OUT/build.json" "$INSTALLER_OUT/prebuilt.sha256" "${SHIPPED_MODULES_DIR:-}" <<'PY'
import hashlib, json, sys
meta = json.load(open(sys.argv[1]))
if meta.get("boot_header") != "android-v2":
    raise SystemExit(f"installer.img is not Android boot v2: boot_header={meta.get('boot_header')!r} "
                     "(boot v4 makes TB378FC ABL fall back to stock vendor_boot)")
if meta.get("dtb_mode") == "embed" and not meta.get("dtb_section_bytes"):
    raise SystemExit("boot v2 dtb section is empty (DTB not embedded)")
want = hashlib.sha256(open(sys.argv[2], "rb").read()).hexdigest()
got = meta.get("embedded_sums_sha256")
if got != want:
    raise SystemExit(f"embedded SUMS mismatch: image has {got}, expected {want}")
rootfs = meta.get("rootfs", {})
modules = rootfs.get("modules", 0)
if sys.argv[3] and modules <= 0:
    raise SystemExit(f"--modules directory {sys.argv[3]!r} was given but build.json reports 0 modules")
print(f"embedded SUMS verified (sha256={got[:16]}...), boot_header=android-v2, "
      f"dtb_section={meta.get('dtb_section_bytes')} B, rootfs.modules={modules}, "
      f"rootfs.modules_load={rootfs.get('modules_load', 0)}")
PY

cp "$IMG" "$DIST/installer.img"
# Append installer.img (its own hash covers the image that embeds the other hashes).
if ! grep -q "  installer.img$" "$DIST/PREBUILT-SHA256SUMS"; then
  h=$(python3 -c 'import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$DIST/installer.img")
  printf '%s  installer.img\n' "$h" >> "$DIST/PREBUILT-SHA256SUMS"
fi
cp "$INSTALLER_OUT/build.json" "$DIST/installer-build.json"

log "compliance gate on final dist"
python3 ci/compliance_check.py "$DIST"
python3 ci/package_prebuilt.py selfcheck --dist "$DIST"
log "installer.img + dist ready in $DIST"
