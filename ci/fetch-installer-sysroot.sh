#!/usr/bin/env bash
# SPDX-License-Identifier: BSD-2-Clause-Patent
# Fetch the Ubuntu arm64 sysroot the TB378FC installer ramdisk is staged from:
#   busybox-static, python3.12-minimal (+stdlib), e2fsprogs (e2fsck/resize2fs/debugfs),
#   f2fs-tools (resize.f2fs), libssl3 / libc6 and their dependency closure.
#
# Usage: bash ci/fetch-installer-sysroot.sh [SYSROOT_DIR]
#   default SYSROOT_DIR = out/installer-sysroot
#   set INSTALLER_SYSROOT to reuse a pre-populated sysroot (skips the download)
#
# Runs on the ubuntu-24.04 CI runner (needs sudo for `dpkg --add-architecture arm64` + apt).
# Everything lands in the sysroot directory; nothing is committed.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${REPO_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
SYSROOT="${1:-${INSTALLER_SYSROOT:-$REPO_ROOT/out/installer-sysroot}}"

log()  { printf '\n==> %s\n' "$*"; }
fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

if [ -f "$SYSROOT/.sysroot-ok" ]; then
  log "reusing installer sysroot $SYSROOT"
  exit 0
fi

PACKAGES=(
  busybox-static:arm64
  python3.12-minimal:arm64
  libpython3.12-minimal:arm64
  libpython3.12-stdlib:arm64
  e2fsprogs:arm64
  f2fs-tools:arm64
  libssl3t64:arm64
  libc6:arm64
)

command -v apt-get >/dev/null || fail "apt-get required (run on the ubuntu-24.04 CI runner or pre-populate INSTALLER_SYSROOT)"
SUDO=""
[ "$(id -u)" -ne 0 ] && SUDO="sudo"

log "enable arm64 architecture + ports mirror"
$SUDO dpkg --add-architecture arm64
$SUDO tee /etc/apt/sources.list.d/ubuntu-ports.sources >/dev/null <<'EOF'
Types: deb
URIs: http://ports.ubuntu.com/ubuntu-ports
Suites: noble noble-updates noble-security
Components: main universe
Architectures: arm64
EOF
$SUDO apt-get update -qq

WORK="$(mktemp -d "${TMPDIR:-/tmp}/foxshuo_sysroot.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT
cd "$WORK"

log "resolve dependency closure for: ${PACKAGES[*]}"
# shellcheck disable=SC2046
apt-cache depends --recurse --no-recommends --no-suggests --no-conflicts --no-breaks \
  --no-replaces --no-enhances --no-pre-depends "${PACKAGES[@]}" \
  | grep -E '^[a-zA-Z0-9.+-]+:arm64$' | sort -u > packages.txt || true
echo "${PACKAGES[@]}" | tr ' ' '\n' >> packages.txt
sort -u -o packages.txt packages.txt
echo "  $(wc -l < packages.txt) packages"

log "download + unpack .debs"
mkdir -p "$SYSROOT"
while read -r pkg; do
  apt-get download -qq "$pkg" 2>/dev/null || { echo "  skip (not downloadable): $pkg"; continue; }
done < packages.txt
for deb in ./*.deb; do
  [ -f "$deb" ] || continue
  dpkg-deb -x "$deb" "$SYSROOT"
done

log "trim the sysroot to what the installer needs"
rm -rf "$SYSROOT/usr/share/doc" "$SYSROOT/usr/share/man" "$SYSROOT/usr/share/locale" "$SYSROOT/usr/share/info"
find "$SYSROOT" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true

missing=""
for f in usr/bin/busybox usr/bin/python3.12 usr/sbin/e2fsck usr/sbin/resize2fs usr/sbin/debugfs usr/sbin/resize.f2fs usr/lib/python3.12; do
  [ -e "$SYSROOT/$f" ] || missing="$missing $f"
done
[ -z "$missing" ] || fail "sysroot is missing:$missing
  Check that the arm64 ports mirror served the packages and that f2fs-tools ships resize.f2fs in this release."
date -u +%Y-%m-%dT%H:%M:%SZ > "$SYSROOT/.sysroot-ok" 2>/dev/null || touch "$SYSROOT/.sysroot-ok"
log "installer sysroot ready at $SYSROOT ($(du -sh "$SYSROOT" | awk '{print $1}'))"
