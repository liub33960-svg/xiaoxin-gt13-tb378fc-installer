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
log "installer inputs ready in $OUT"
