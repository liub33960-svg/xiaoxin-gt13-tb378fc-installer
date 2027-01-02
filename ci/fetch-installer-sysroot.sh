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
  busybox-static
  python3.12-minimal
  libpython3.12-minimal
  libpython3.12-stdlib
  python3-cryptography
  liblzfse1
  e2fsprogs
  f2fs-tools
  mount
  util-linux
  zstd
  lz4
  tar
  libssl3t64
  libc6
)

command -v apt-get >/dev/null || fail "apt-get required (run on the ubuntu-24.04 CI runner or pre-populate INSTALLER_SYSROOT)"

WORK="$(mktemp -d "${TMPDIR:-/tmp}/foxshuo_sysroot.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT
cd "$WORK"

log "configure isolated arm64 ubuntu-ports apt index (no host /etc/apt mutation)"
mkdir -p "$WORK/lists/partial" "$WORK/archives/partial"
: > "$WORK/status"
cat > "$WORK/ports.list" <<'EOF'
deb [arch=arm64] http://ports.ubuntu.com/ubuntu-ports noble main universe
deb [arch=arm64] http://ports.ubuntu.com/ubuntu-ports noble-updates main universe
deb [arch=arm64] http://ports.ubuntu.com/ubuntu-ports noble-security main universe
EOF

APT_OPTS=(
  -o "APT::Architecture=arm64"
  -o "APT::Architectures::=arm64"
  -o "Dir::Etc::sourcelist=$WORK/ports.list"
  -o "Dir::Etc::sourceparts=-"
  -o "Dir::State::lists=$WORK/lists"
  -o "Dir::Cache::archives=$WORK/archives"
  -o "Dir::State::status=$WORK/status"
)

apt-get "${APT_OPTS[@]}" update -qq

log "resolve dependency closure for: ${PACKAGES[*]}"
apt-cache "${APT_OPTS[@]}" depends --recurse --no-recommends --no-suggests --no-conflicts --no-breaks \
  --no-replaces --no-enhances "${PACKAGES[@]}" \
  | grep -E '^[a-zA-Z0-9.+-]+(:arm64)?$' | sed 's/:arm64$//' | sort -u > packages.txt || true
printf '%s\n' "${PACKAGES[@]}" >> packages.txt
sort -u -o packages.txt packages.txt
echo "  $(wc -l < packages.txt) packages"

log "download + unpack .debs"
mkdir -p "$SYSROOT"
while read -r pkg; do
  [ -n "$pkg" ] || continue
  apt-get "${APT_OPTS[@]}" download -qq "$pkg" 2>/dev/null || { echo "  skip (not downloadable): $pkg"; continue; }
done < packages.txt
for deb in ./*.deb; do
  [ -f "$deb" ] || continue
  dpkg-deb -x "$deb" "$SYSROOT"
done

# Ensure UsrMerge layout for busybox/e2fsprogs/f2fs-tools if any .deb unpacked under /bin or /sbin.
mkdir -p "$SYSROOT/usr/bin" "$SYSROOT/usr/sbin"
for b in busybox zstd lz4 tar unshare mount umount; do
  [ -e "$SYSROOT/usr/bin/$b" ] || [ ! -e "$SYSROOT/bin/$b" ] || ln -sf "../../bin/$b" "$SYSROOT/usr/bin/$b"
done
for s in e2fsck resize2fs debugfs mke2fs tune2fs dumpe2fs resize.f2fs dump.f2fs fsck.f2fs losetup blkid wipefs blockdev; do
  [ -e "$SYSROOT/usr/sbin/$s" ] || [ ! -e "$SYSROOT/sbin/$s" ] || ln -sf "../../sbin/$s" "$SYSROOT/usr/sbin/$s"
done

log "trim the sysroot to what the installer needs"
rm -rf "$SYSROOT/usr/share/doc" "$SYSROOT/usr/share/man" "$SYSROOT/usr/share/locale" "$SYSROOT/usr/share/info"
find "$SYSROOT" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true

missing=""
for f in usr/bin/busybox usr/bin/python3.12 usr/sbin/e2fsck usr/sbin/resize2fs usr/sbin/debugfs usr/sbin/mke2fs usr/sbin/resize.f2fs usr/sbin/dump.f2fs usr/sbin/losetup usr/bin/zstd usr/bin/lz4 usr/bin/tar usr/bin/unshare usr/lib/python3.12; do
  [ -e "$SYSROOT/$f" ] || missing="$missing $f"
done
[ -z "$missing" ] || fail "sysroot is missing:$missing
  Check that the arm64 ports mirror served the packages and that f2fs-tools ships resize.f2fs in this release."
date -u +%Y-%m-%dT%H:%M:%SZ > "$SYSROOT/.sysroot-ok" 2>/dev/null || touch "$SYSROOT/.sysroot-ok"
log "installer sysroot ready at $SYSROOT ($(du -sh "$SYSROOT" | awk '{print $1}'))"
