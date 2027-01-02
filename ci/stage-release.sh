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

log "compliance gate on release bundle"
python3 ci/compliance_check.py "$RELEASE"
log "release bundle ready in $RELEASE ($(du -sh "$RELEASE" | awk '{print $1}'))"
