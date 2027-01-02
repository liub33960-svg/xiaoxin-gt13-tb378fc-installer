#!/usr/bin/env bash
# SPDX-License-Identifier: BSD-2-Clause-Patent
# Cross-compile tablet-side arm64 tools for in-place APFS assembly inside installer.img:
#   - out/tablet-tools/bin/mkapfs          (apfsprogs static arm64)
#   - out/tablet-tools/bin/apfsck          (apfsprogs static arm64)
#   - out/tablet-tools/bin/macho-inventory (static arm64 Mach-O CodeDirectory scanner)
# With --with-kernel (or --kbuild DIR): also builds mainline 7.4 TB378FC Image + DTB + apfs.ko.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${REPO_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
LOCK="$REPO_ROOT/pins/image-tools.lock.toml"
OUT="$REPO_ROOT/out/tablet-tools"
WORK="${TABLET_TOOLS_WORK:-$REPO_ROOT/out/tablet-tools-work}"
CC="${CC_ARM64:-aarch64-linux-gnu-gcc}"
CROSS="${CROSS_COMPILE:-aarch64-linux-gnu-}"
WITH_KERNEL=0
KBUILD_DIR=""
JOBS="${JOBS:-$(nproc 2>/dev/null || echo 4)}"

while [ $# -gt 0 ]; do
  case "$1" in
    --out) OUT="$2"; shift 2 ;;
    --work) WORK="$2"; shift 2 ;;
    --with-kernel) WITH_KERNEL=1; shift ;;
    --kbuild) KBUILD_DIR="$2"; shift 2 ;;
    -h|--help) sed -n '2,9p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) printf 'ERROR: unknown argument: %s\n' "$1" >&2; exit 2 ;;
  esac
done

log()  { printf '\n==> %s\n' "$*"; }
fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

[ -f "$LOCK" ] || fail "missing lock file: $LOCK"
command -v "$CC" >/dev/null || fail "cross-compiler $CC not found (install gcc-aarch64-linux-gnu)"
command -v git >/dev/null || fail "git required"

mkdir -p "$OUT/bin" "$WORK"

read_lock() {
  python3 - "$LOCK" "$1" <<'PY'
import json, sys, tomllib
data = tomllib.loads(open(sys.argv[1], encoding="utf-8").read())
print(json.dumps(data[sys.argv[2]]))
PY
}

ensure_repo() { # ensure_repo <url> <commit> <dest>
  local url="$1" commit="$2" dest="$3"
  if [ ! -d "$dest/.git" ]; then
    rm -rf "$dest"
    git clone --quiet "$url" "$dest"
  fi
  git -C "$dest" fetch --quiet origin "$commit" 2>/dev/null || true
  git -C "$dest" checkout --quiet --force "$commit"
  git -C "$dest" reset --quiet --hard "$commit"
  git -C "$dest" clean --quiet -fdx
}

log "compile static arm64 macho-inventory"
"$CC" -O2 -Wall -Wextra -Werror -static \
  "$REPO_ROOT/installer-build/apfs-tools/macho_inventory.c" \
  -o "$OUT/bin/macho-inventory"

log "compile static arm64 mkapfs + apfsck (pinned apfsprogs)"
APFSPROGS_JSON="$(read_lock apfsprogs)"
APFSPROGS_URL="$(python3 -c 'import json,sys;print(json.loads(sys.argv[1])["git"])' "$APFSPROGS_JSON")"
APFSPROGS_REV="$(python3 -c 'import json,sys;print(json.loads(sys.argv[1])["commit"])' "$APFSPROGS_JSON")"
APFSPROGS_DIR="$WORK/apfsprogs"
ensure_repo "$APFSPROGS_URL" "$APFSPROGS_REV" "$APFSPROGS_DIR"
python3 - "$LOCK" "$REPO_ROOT" "$APFSPROGS_DIR" <<'PY'
import subprocess, sys, tomllib
from pathlib import Path
lock = tomllib.loads(Path(sys.argv[1]).read_text())
repo = Path(sys.argv[2])
dst = Path(sys.argv[3])
for rel in lock["apfsprogs"]["patches"]:
    subprocess.run(["git", "-C", str(dst), "apply", str(repo / rel)], check=True)
PY
# apfsprogs build writes version.h from git; ensure static link on arm64
make -C "$APFSPROGS_DIR/mkapfs" CC="$CC" CFLAGS="-O2 -Wall -I$APFSPROGS_DIR/include" LDFLAGS="-static" -j"$JOBS"
make -C "$APFSPROGS_DIR/apfsck" CC="$CC" CFLAGS="-O2 -Wall -I$APFSPROGS_DIR/include" LDFLAGS="-static" -j"$JOBS"
install -m 755 "$APFSPROGS_DIR/mkapfs/mkapfs" "$OUT/bin/mkapfs"
install -m 755 "$APFSPROGS_DIR/apfsck/apfsck" "$OUT/bin/apfsck"

if [ "$WITH_KERNEL" = 1 ]; then
  log "build pinned TB378FC mainline 7.4 Image + DTB"
  TB_JSON="$(read_lock tb378fc_ubuntu)"
  TB_URL="$(python3 -c 'import json,sys;print(json.loads(sys.argv[1])["git"])' "$TB_JSON")"
  TB_REV="$(python3 -c 'import json,sys;print(json.loads(sys.argv[1])["commit"])' "$TB_JSON")"
  TB_DIR="$WORK/tb378fc-ubuntu"
  ensure_repo "$TB_URL" "$TB_REV" "$TB_DIR"
  KSRC_DIR="$WORK/linux-sm8750-erhai"
  KBUILD_DIR="$WORK/kout"
  mkdir -p "$KBUILD_DIR"
  python3 "$TB_DIR/tools/prepare-kernel.py" --kernel-dir "$KSRC_DIR"
  # Skip compiling ~2000 unused desktop .ko modules in build-kernel.sh: installer.img only needs
  # Image + TB378FC DTB + out-of-tree apfs.ko (Module.symvers populated from vmlinux.symvers).
  python3 - "$TB_DIR/tools/build-kernel.sh" <<'PY'
import re, sys
from pathlib import Path
p = Path(sys.argv[1])
t = p.read_text(encoding="utf-8")
t = t.replace(
    'make "${args[@]}" -j"$jobs" Image qcom/sm8750-lenovo-tb378fc.dtb modules 2>&1 | tee "$out/build.log"',
    'make "${args[@]}" -j"$jobs" Image qcom/sm8750-lenovo-tb378fc.dtb modules_prepare 2>&1 | tee "$out/build.log"\n'
    '[ -f "$out/Module.symvers" ] || [ ! -f "$out/vmlinux.symvers" ] || cp "$out/vmlinux.symvers" "$out/Module.symvers"',
)
t = re.sub(
    r'modules = \{\}\nfor name in \(out / "modules\.order"\)\.read_text.*?assert modules, "configured module build produced no modules"',
    'modules = {}',
    t,
    flags=re.S,
)
p.write_text(t, encoding="utf-8")
PY
  # WITH_WAYDROID=0 disables Rust/Waydroid while keeping all UFS/USB/DRM/FB/EXT4 drivers enabled.
  WITH_WAYDROID=0 KERNEL_SOURCE="$KSRC_DIR" OUT_DIR="$KBUILD_DIR" CROSS_COMPILE="$CROSS" JOBS="$JOBS" \
    bash "$TB_DIR/tools/build-kernel.sh"
  DTB_REL="$(python3 -c 'import json,sys;print(json.loads(sys.argv[1])["dtb_rel"])' "$TB_JSON")"
  install -m 644 "$KBUILD_DIR/arch/arm64/boot/Image" "$OUT/Image"
  install -m 644 "$KBUILD_DIR/$DTB_REL" "$OUT/tb378fc.dtb"
fi

if [ -n "$KBUILD_DIR" ]; then
  [ -d "$KBUILD_DIR" ] || fail "missing --kbuild directory: $KBUILD_DIR"
  log "build out-of-tree apfs.ko against $KBUILD_DIR"
  LARW_JSON="$(read_lock linux-apfs-rw)"
  LARW_URL="$(python3 -c 'import json,sys;print(json.loads(sys.argv[1])["git"])' "$LARW_JSON")"
  LARW_REV="$(python3 -c 'import json,sys;print(json.loads(sys.argv[1])["commit"])' "$LARW_JSON")"
  LARW_DIR="$WORK/linux-apfs-rw"
  ensure_repo "$LARW_URL" "$LARW_REV" "$LARW_DIR"
  python3 - "$LOCK" "$REPO_ROOT" "$LARW_DIR" <<'PY'
import subprocess, sys, tomllib
from pathlib import Path
lock = tomllib.loads(Path(sys.argv[1]).read_text())
repo = Path(sys.argv[2])
dst = Path(sys.argv[3])
for rel in lock["linux-apfs-rw"]["patches"]:
    subprocess.run(["git", "-C", str(dst), "apply", str(repo / rel)], check=True)
PY
  printf '#define GIT_COMMIT "%s"\n' "${LARW_REV:0:8}" > "$LARW_DIR/version.h"
  make -C "$KBUILD_DIR" M="$LARW_DIR" ARCH=arm64 CROSS_COMPILE="$CROSS" modules -j"$JOBS"
  if command -v modinfo >/dev/null 2>&1 && [ -f "$KBUILD_DIR/include/config/kernel.release" ]; then
    krel="$(cat "$KBUILD_DIR/include/config/kernel.release")"
    vm="$(modinfo -F vermagic "$LARW_DIR/apfs.ko" 2>/dev/null || true)"
    case "$vm" in
      "$krel "*) ;;
      *) fail "apfs.ko vermagic '$vm' does not match kernel release '$krel'" ;;
    esac
  fi
  install -m 644 "$LARW_DIR/apfs.ko" "$OUT/apfs.ko"
fi

log "tablet tools ready in $OUT"
ls -lh "$OUT/bin"
