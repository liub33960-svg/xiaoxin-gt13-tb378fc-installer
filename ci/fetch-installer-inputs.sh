#!/usr/bin/env bash
# SPDX-License-Identifier: BSD-2-Clause-Patent
# Fetch the private kernel / DTB / stock boot inputs for installer.img into out/installer-inputs.
# None of these files may be committed or published: they come from private storage (or a local path).
#
# Environment (all optional, at least one kernel source is required):
#   INSTALLER_KERNEL_URL   arm64 Linux Image (plain or .gz)      -> INSTALLER_KERNEL_IMAGE
#   INSTALLER_DTB_URL      TB378FC arm64 DTB                      -> INSTALLER_DTB
#   INSTALLER_VENDOR_BOOT_URL  stock vendor_boot.img (carries the TB378FC Linux DTB)
#                          -> INSTALLER_VENDOR_BOOT (and, when no INSTALLER_DTB_URL is given,
#                             extracts + normalizes the DTB -> INSTALLER_DTB)
#   STOCK_BOOT_A_URL       stock .278 boot_a image (hybrid)       -> STOCK_BOOT_A
#   VENDOR_MODULES_URL     tb378fc-vendor-modules.tar.zst (ci/extract-vendor-modules.py output:
#                          the 53 vendor .ko + modules.load needed for the GKI USB/UDC chain)
#                          -> extracted to $OUT/vendor-modules (inner SHA256SUMS verified)
#                          -> INSTALLER_MODULES_DIR
#   VENDOR_MODULES_SHA256  expected SHA-256 of the vendor modules .tar.zst
#   INSTALLER_MODULES_DIR  pre-set local directory (already extracted .ko + modules.load):
#                          skips VENDOR_MODULES_URL entirely (must contain at least one *.ko)
#   *_SHA256               expected SHA-256 for each (recommended; mismatch aborts)
#   INSTALLER_INPUT_DIR    output directory (default out/installer-inputs)
#   PRIVATE_ASSET_TOKEN    optional token for assets hosted on a PRIVATE GitHub Release
#                          (https://github.com/<owner>/<repo>/releases/download/<tag>/<asset> is
#                          fetched with `gh release download`; https://api.github.com/... gets
#                          Authorization: Bearer + Accept: application/octet-stream).  Never logged.
# A URL may also be a plain local path (shell tooling checks it before curl).
# Exports are appended to $GITHUB_ENV when running in GitHub Actions, otherwise printed.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=ci/private_download.sh
[ -f "$SCRIPT_DIR/private_download.sh" ] || { printf 'ERROR: missing %s/private_download.sh\n' "$SCRIPT_DIR" >&2; exit 1; }
. "$SCRIPT_DIR/private_download.sh"
REPO_ROOT="${REPO_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
OUT="${INSTALLER_INPUT_DIR:-$REPO_ROOT/out/installer-inputs}"
mkdir -p "$OUT"

log()  { printf '==> %s\n' "$*"; }
fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

emit() {  # emit KEY VALUE
  if [ -n "${GITHUB_ENV:-}" ]; then
    printf '%s=%s\n' "$1" "$2" >> "$GITHUB_ENV"
  else
    printf 'export %s=%q\n' "$1" "$2"
  fi
}

fetch() {  # fetch <label> <source> <dest> <sha256 or empty>
  local label="$1" src="${2:-}" dest="$3" want="${4:-}"
  [ -n "$src" ] || return 1
  if [ -f "$src" ]; then
    cp -f "$src" "$dest"
  else
    log "download $label"
    private_download "$src" "$dest.part" 2 || {
      rm -f "$dest.part"
      fail "$label download failed: $src (private GitHub Release assets need PRIVATE_ASSET_TOKEN)"
    }
    mv "$dest.part" "$dest"
  fi
  if [ -n "$want" ]; then
    local got
    got="$(python3 -c 'import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$dest")"
    [ "$got" = "$want" ] || { rm -f "$dest"; fail "$label SHA-256 mismatch: $got != $want"; }
    log "$label verified ($got)"
  fi
  return 0
}

found_kernel=0
if fetch "kernel Image" "${INSTALLER_KERNEL_URL:-}" "$OUT/Image" "${INSTALLER_KERNEL_SHA256:-}"; then
  emit INSTALLER_KERNEL_IMAGE "$OUT/Image"
  found_kernel=1
fi
if fetch "stock boot_a (hybrid)" "${STOCK_BOOT_A_URL:-}" "$OUT/boot_a_stock.img" "${STOCK_BOOT_A_SHA256:-}"; then
  emit STOCK_BOOT_A "$OUT/boot_a_stock.img"
  found_kernel=1
fi
if [ "$found_kernel" = 0 ] && [ -f "$REPO_ROOT/out/tablet-tools/Image" ]; then
  emit INSTALLER_KERNEL_IMAGE "$REPO_ROOT/out/tablet-tools/Image"
  [ ! -f "$REPO_ROOT/out/tablet-tools/tb378fc.dtb" ] || emit INSTALLER_DTB "$REPO_ROOT/out/tablet-tools/tb378fc.dtb"
  found_kernel=1
fi
[ "$found_kernel" = 1 ] || fail "no kernel source: set INSTALLER_KERNEL_URL (mainline Image) or STOCK_BOOT_A_URL (stock .278 boot_a for the hybrid route) as repository secrets"
found_dtb=0
if fetch "TB378FC DTB" "${INSTALLER_DTB_URL:-}" "$OUT/tb378fc.dtb" "${INSTALLER_DTB_SHA256:-}"; then
  emit INSTALLER_DTB "$OUT/tb378fc.dtb"
  found_dtb=1
fi
if fetch "stock vendor_boot (TB378FC DTB source)" "${INSTALLER_VENDOR_BOOT_URL:-}" \
     "$OUT/vendor_boot.img" "${INSTALLER_VENDOR_BOOT_SHA256:-}"; then
  emit INSTALLER_VENDOR_BOOT "$OUT/vendor_boot.img"
  if [ "$found_dtb" = 0 ] && [ -f "$REPO_ROOT/installer-build/build_installer.py" ]; then
    log "extract TB378FC DTB from vendor_boot.img (SunP tree, qcom,msm-id normalized)"
    if python3 "$REPO_ROOT/installer-build/build_installer.py" \
         --extract-dtb-from-vendor-boot "$OUT/vendor_boot.img" --dtb-out "$OUT/tb378fc.dtb" \
         > "$OUT/extract-dtb.log" 2>&1; then
      emit INSTALLER_DTB "$OUT/tb378fc.dtb"
      found_dtb=1
      dtb_sha="$(python3 -c 'import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$OUT/tb378fc.dtb")"
      log "TB378FC DTB extracted ($dtb_sha)"
    else
      echo "warning: could not extract DTB from vendor_boot.img (see $OUT/extract-dtb.log); build-installer.sh can still pass INSTALLER_VENDOR_BOOT directly" >&2
    fi
  fi
fi
if [ "$found_dtb" = 0 ]; then
  echo "warning: no INSTALLER_DTB_URL / INSTALLER_VENDOR_BOOT_URL; build-installer.sh will require INSTALLER_ALLOW_NO_DTB=1 to proceed (boot v2 needs a DTB on real hardware)" >&2
fi

# Vendor kernel modules for the GKI USB/UDC chain (dwc3-msm.ko + its dependency closure).
if [ -n "${INSTALLER_MODULES_DIR:-}" ] && [ -d "$INSTALLER_MODULES_DIR" ]; then
  ko_count="$(find "$INSTALLER_MODULES_DIR" -maxdepth 1 -type f -name '*.ko' | wc -l | tr -d ' ')"
  if [ "$ko_count" -gt 0 ]; then
    log "using pre-set INSTALLER_MODULES_DIR=$INSTALLER_MODULES_DIR ($ko_count modules)"
  else
    fail "INSTALLER_MODULES_DIR=$INSTALLER_MODULES_DIR has no *.ko files"
  fi
elif fetch "vendor modules (GKI USB chain)" "${VENDOR_MODULES_URL:-}" \
     "$OUT/vendor-modules.tar.zst" "${VENDOR_MODULES_SHA256:-}"; then
  command -v zstd >/dev/null 2>&1 || fail "zstd is required to unpack $OUT/vendor-modules.tar.zst"
  MOD_DIR="$OUT/vendor-modules"
  rm -rf "$MOD_DIR"
  mkdir -p "$MOD_DIR"
  if ! zstd -dc "$OUT/vendor-modules.tar.zst" | tar -xf - -C "$MOD_DIR"; then
    rm -rf "$MOD_DIR"
    fail "cannot unpack vendor modules archive $OUT/vendor-modules.tar.zst"
  fi
  python3 - "$MOD_DIR" <<'PY'
import hashlib, sys
from pathlib import Path
root = Path(sys.argv[1])
sums = root / "SHA256SUMS"
if not sums.is_file():
    raise SystemExit("vendor modules archive is missing SHA256SUMS")
count = 0
for raw in sums.read_text(encoding="utf-8").splitlines():
    line = raw.strip()
    if not line:
        continue
    digest, _, name = line.partition("  ")
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        raise SystemExit(f"unsafe SHA256SUMS entry: {raw!r}")
    target = root / name
    if not target.is_file():
        raise SystemExit(f"SHA256SUMS lists missing file: {name}")
    got = hashlib.sha256(target.read_bytes()).hexdigest()
    if got != digest:
        raise SystemExit(f"vendor module checksum mismatch for {name}: {got} != {digest}")
    if name.endswith(".ko"):
        count += 1
if count == 0:
    raise SystemExit("vendor modules archive contains no *.ko files")
if not (root / "modules.load").is_file():
    print("warning: vendor modules archive has no modules.load (init will use multi-pass insmod)", file=sys.stderr)
print(f"vendor modules verified: {count} .ko")
PY
  emit INSTALLER_MODULES_DIR "$MOD_DIR"
  log "vendor modules ready in $MOD_DIR"
else
  echo "warning: no VENDOR_MODULES_URL / INSTALLER_MODULES_DIR; installer.img will ship 0 modules and /dev/ttyGS0 will NOT come up on the GKI kernel (run ci/extract-vendor-modules.py)" >&2
fi
log "installer inputs ready in $OUT"
