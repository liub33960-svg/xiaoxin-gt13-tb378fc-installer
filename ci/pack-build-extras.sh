#!/usr/bin/env bash
# SPDX-License-Identifier: BSD-2-Clause-Patent
# One-click local helper: pack the MINIMAL extra compile inputs that the unmodified upstream
# `tools/build prebuilt` chain needs beyond the SDK/KDK devkit cache, so prebuilt.yml can run
# entirely on ubuntu-24.04 without splitting the upstream target:
#
#   apple/<build>/<member>   pinned Apple desktop_collection member
#                            (default apple/26C91/kernelcache.release.mac17j).  tools/build
#                            ensure_display_abi() -> inputs/apple/<build>/<member> -> sha256 check
#                            -> decompress-kernelcache.py -> driver-inputs/desktop_collection.bin.
#   vendor-fw/               board vendor firmware (boards/zhiyu/modules.toml sets
#                            firmware = ../../firmware/vendor/zhiyu): WCN7860, Adreno830,
#                            Sm8750Video, audio, novatek, sensors + SecParti.cfg.
#                            Staged into firmware/vendor/zhiyu/ ONLY for the compile.
#   EXTRAS.json/SHA256SUMS   metadata + per-file sha256 (verified by prebuilt.yml before use).
#
# Compliance: both payloads are closed-source vendor/Apple data.  They are NEVER committed,
# never uploaded as public artifacts, never packed into out/dist; prebuilt.yml deletes them in the
# `if: always()` cleanup step (firmware/vendor/zhiyu/ keeps only README.md) and
# ci/compliance_check.py gates out/dist against any firmware/kernelcache leak.
#
# Outputs:
#   $OUT/build-extras.tar.zst
#   $OUT/build-extras.tar.zst.sha256
#
# Usage:
#   bash ci/pack-build-extras.sh [--source DIR] [--apple-dir DIR] [--vendor-fw DIR] [--out DIR]
# Environment:
#   STAGE4            stage4 dir (default: parent of this repository)
#   SOURCE            upstream tree providing pins/ (default: $STAGE4/voiddel_26c91)
#   APPLE_DIR         dir holding apple/<build>/<member> (default: $STAGE4/inputs_26c91/apple)
#   VENDOR_FW         vendor firmware dir (default: $SOURCE/firmware/vendor/zhiyu)
#   BUILD_EXTRAS_OUT  output dir (default: $REPO_ROOT/out)
#   VENDOR_FW_EXTRA_DIR  colon-separated extra search dirs for pinned vendor files missing from
#                        VENDOR_FW (e.g. SecParti.cfg); each candidate is still sha256-verified.
#
# CI wiring (prebuilt.yml build-prebuilt):
#   BUILD_EXTRAS_URL     private GitHub Release URL of build-extras.tar.zst
#   PRIVATE_ASSET_TOKEN  Contents: read token for that private repo (ci/private_download.sh)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${REPO_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
STAGE4="${STAGE4:-$(cd "$REPO_ROOT/.." && pwd)}"
SOURCE="${SOURCE:-$STAGE4/voiddel_26c91}"
APPLE_DIR="${APPLE_DIR:-$STAGE4/inputs_26c91/apple}"
VENDOR_FW="${VENDOR_FW:-$SOURCE/firmware/vendor/zhiyu}"
OUT="${BUILD_EXTRAS_OUT:-$REPO_ROOT/out}"
WORK=""

log()  { printf '\n==> %s\n' "$*"; }
fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

usage() {
  sed -n '2,39p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
  case "$1" in
    --source)     [ $# -ge 2 ] || fail "--source needs a value"; SOURCE="$2"; shift 2 ;;
    --apple-dir)  [ $# -ge 2 ] || fail "--apple-dir needs a value"; APPLE_DIR="$2"; shift 2 ;;
    --vendor-fw)  [ $# -ge 2 ] || fail "--vendor-fw needs a value"; VENDOR_FW="$2"; shift 2 ;;
    --out)        [ $# -ge 2 ] || fail "--out needs a value"; OUT="$2"; shift 2 ;;
    -h|--help)    usage; exit 0 ;;
    *) fail "unknown argument: $1 (use --help)" ;;
  esac
done

command -v python3 >/dev/null 2>&1 || fail "python3 not found"
command -v tar >/dev/null 2>&1 || fail "tar not found"
command -v zstd >/dev/null 2>&1 || fail "zstd not found (install with: brew install zstd)"

[ -d "$SOURCE" ] || fail "upstream source not found: $SOURCE (pass --source <voiddel_26c91>)"
# pins: prefer the source tree (stage4/voiddel_26c91/pins), else an assembled publish repo's pins/
if [ -f "$SOURCE/pins/apple.lock.toml" ] && [ -f "$SOURCE/pins/kernel-build.lock.toml" ] \
   && [ -f "$SOURCE/pins/vendor-firmware.lock.toml" ]; then
  PINS_DIR="$SOURCE/pins"
elif [ -f "$REPO_ROOT/pins/apple.lock.toml" ] && [ -f "$REPO_ROOT/pins/vendor-firmware.lock.toml" ]; then
  PINS_DIR="$REPO_ROOT/pins"
else
  fail "pins not found: need kernel-build.lock.toml + apple.lock.toml + vendor-firmware.lock.toml under $SOURCE/pins"
fi
[ -d "$APPLE_DIR" ] || fail "Apple input dir not found: $APPLE_DIR (pass --apple-dir; expected <dir>/26C91/kernelcache.release.mac17j)"
[ -d "$VENDOR_FW" ] || fail "vendor firmware dir not found: $VENDOR_FW (pass --vendor-fw <voiddel_26c91/firmware/vendor/zhiyu>)"

mkdir -p "$OUT"
WORK="$(mktemp -d "$OUT/.build-extras-work.XXXXXX")"
cleanup() { [ -n "$WORK" ] && rm -rf "$WORK"; }
trap cleanup EXIT

STAGE="$WORK/stage"
mkdir -p "$STAGE/apple" "$STAGE/vendor-fw"

# ---------------------------------------------------------------------------------------------
# 1. Verify against pins, dereference symlinks, stage, EXTRAS.json + SHA256SUMS
# ---------------------------------------------------------------------------------------------
log "verify + stage minimal extra compile inputs"
python3 - "$STAGE" "$APPLE_DIR" "$VENDOR_FW" "$PINS_DIR" "$REPO_ROOT" <<'PY'
import hashlib
import json
import os
import sys
import time
import tomllib
from pathlib import Path

stage = Path(sys.argv[1])
apple_dir = Path(sys.argv[2])
vendor_fw = Path(sys.argv[3])
pins_dir = Path(sys.argv[4])
repo_root = Path(sys.argv[5])


def die(msg):
    raise SystemExit(f"ERROR: {msg}")


# ---- Apple desktop_collection member -------------------------------------------------------
kb = tomllib.loads((pins_dir / "kernel-build.lock.toml").read_text(encoding="utf-8"))
dc = kb.get("desktop_collection")
if not isinstance(dc, dict) or not dc.get("build") or not dc.get("member"):
    die("pins/kernel-build.lock.toml has no [desktop_collection] build/member")
build, member = dc["build"], dc["member"]
apple_lock = tomllib.loads((pins_dir / "apple.lock.toml").read_text(encoding="utf-8"))
hits = [m for m in apple_lock.get("member", [])
        if m.get("file") == member and m.get("source") == build]
if len(hits) != 1:
    die(f"pins/apple.lock.toml: expected exactly one member file={member!r} source={build!r}, found {len(hits)}")
pin = hits[0]
src = apple_dir / build / member
if not src.is_file():
    die(f"pinned Apple input missing: {src} "
        f"(expected {build}/{member}; pass --apple-dir <dir containing {build}/{member}>)")
data = src.read_bytes()
sha = hashlib.sha256(data).hexdigest()
if sha != pin.get("sha256") or (pin.get("bytes") is not None and len(data) != pin["bytes"]):
    die(f"Apple input {src} differs from pins/apple.lock.toml: got sha256 {sha} / {len(data)} B, "
        f"expected {pin.get('sha256')} / {pin.get('bytes')} B")
rel_apple = Path("apple") / build / member
dest = stage / rel_apple
dest.parent.mkdir(parents=True, exist_ok=True)
dest.write_bytes(data)
dest.chmod(0o644)
print(f"apple  : {rel_apple.as_posix()} ({len(data)} B, sha256 {sha})")

# ---- vendor firmware (firmware/vendor/zhiyu) ------------------------------------------------
vlock = tomllib.loads((pins_dir / "vendor-firmware.lock.toml").read_text(encoding="utf-8"))
files_spec = vlock.get("file", [])
if not files_spec:
    die("pins/vendor-firmware.lock.toml has no [[file]] entries")

# fallbacks for pinned files missing from VENDOR_FW (same bytes, still sha256-verified)
fallbacks = [Path(os.path.normpath(pins_dir.parent / ".." / ".." / "repos"
                                   / "onepluspad-2pro-macos" / "firmware" / "vendor" / "erhai"))]
for extra in os.environ.get("VENDOR_FW_EXTRA_DIR", "").split(os.pathsep):
    if extra:
        fallbacks.append(Path(extra))

pinned = {}
for ent in files_spec:
    rel = ent["path"]
    want_sha, want_size = ent["sha256"], ent.get("size")
    cand = vendor_fw / rel
    origin = vendor_fw
    if not cand.is_file():
        cand = None
        for fb in fallbacks:
            p = fb / rel
            if p.is_file():
                cand, origin = p, fb
                break
        if cand is None:
            pinned[rel] = None
            continue
    vdata = cand.read_bytes()
    vsha = hashlib.sha256(vdata).hexdigest()
    if vsha != want_sha or (want_size is not None and len(vdata) != want_size):
        die(f"vendor firmware {rel} differs from pins/vendor-firmware.lock.toml: "
            f"got sha256 {vsha} / {len(vdata)} B, expected {want_sha} / {want_size} B ({cand})")
    pinned[rel] = (vdata, cand)
    if origin != vendor_fw:
        print(f"note   : pinned vendor file {rel} was absent from {vendor_fw}; "
              f"using {cand} (matches pin sha256)")

missing = sorted(rel for rel, val in pinned.items() if val is None)
if missing:
    die("vendor firmware incomplete: pinned file(s) missing from "
        f"{vendor_fw}: {', '.join(missing)} "
        "(see pins/vendor-firmware.lock.toml; place them there or list a verified fallback dir in VENDOR_FW_EXTRA_DIR)")

vendor_bytes = 0
for ent in files_spec:
    rel = ent["path"]
    vdata, cand = pinned[rel]
    d = stage / "vendor-fw" / rel
    d.parent.mkdir(parents=True, exist_ok=True)
    d.write_bytes(vdata)
    d.chmod(0o644)
    vendor_bytes += len(vdata)

# any additional regular files in VENDOR_FW (dereferenced, never symlinks; skip placeholders)
root = vendor_fw.resolve()
extra_count = 0
for p in sorted(root.rglob("*")):
    if not p.is_file():
        continue
    rel = p.relative_to(root).as_posix()
    if rel in pinned or rel == "README.md" or rel.endswith("/.DS_Store") or rel == ".DS_Store":
        continue
    vdata = p.read_bytes()
    d = stage / "vendor-fw" / rel
    d.parent.mkdir(parents=True, exist_ok=True)
    d.write_bytes(vdata)
    d.chmod(0o644)
    vendor_bytes += len(vdata)
    extra_count += 1
print(f"vendor : {len(files_spec) + extra_count} files ({vendor_bytes} B) -> vendor-fw/")

# ---- EXTRAS.json + SHA256SUMS --------------------------------------------------------------
version = "0.0.0-dev"
try:
    version = (repo_root / "VERSION").read_text(encoding="utf-8").strip() or version
except OSError:
    pass
meta = {
    "schema": 1,
    "version": version,
    "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    "apple": {
        "build": build,
        "member": member,
        "path": rel_apple.as_posix(),
        "bytes": len(data),
        "sha256": sha,
    },
    "vendor_fw": {
        "path": "vendor-fw",
        "files": len(files_spec) + extra_count,
        "bytes": vendor_bytes,
        "pinned": len(files_spec),
    },
}
(stage / "EXTRAS.json").write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")

lines = []
for p in sorted(stage.rglob("*")):
    if not p.is_file():
        continue
    rel = p.relative_to(stage).as_posix()
    if rel == "SHA256SUMS":
        continue
    lines.append(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {rel}")
(stage / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")
print(f"staged : {len(lines)} files + SHA256SUMS")
PY

# ---------------------------------------------------------------------------------------------
# 2. Deterministic .tar.zst + sidecar digest
# ---------------------------------------------------------------------------------------------
normalize_mtime() { # pin every staged file/dir to a fixed mtime so rebuilds are reproducible
  python3 - "$STAGE" <<'PY'
import os, sys
root = sys.argv[1]
for dirpath, dirnames, filenames in os.walk(root, topdown=False):
    for name in filenames:
        os.utime(os.path.join(dirpath, name), (1794009600, 1794009600))
    for name in dirnames:
        os.utime(os.path.join(dirpath, name), (1794009600, 1794009600))
os.utime(root, (1794009600, 1794009600))
PY
}
normalize_mtime

ARCHIVE="$OUT/build-extras.tar.zst"
rm -f "$ARCHIVE" "$ARCHIVE.sha256"
log "compress $ARCHIVE"
( cd "$STAGE" && COPYFILE_DISABLE=1 tar -cf - . ) | zstd -19 -T0 -q -f -o "$ARCHIVE" -
[ -s "$ARCHIVE" ] || fail "archive was not created: $ARCHIVE"

read -r DIGEST BYTES <<EOF
$(python3 - "$ARCHIVE" <<'PY'
import hashlib, os, sys
path = sys.argv[1]
h = hashlib.sha256()
with open(path, "rb") as fh:
    for chunk in iter(lambda: fh.read(1024 * 1024), b""):
        h.update(chunk)
print(h.hexdigest(), os.path.getsize(path))
PY
)
EOF
printf '%s  %s\n' "$DIGEST" "$(basename "$ARCHIVE")" > "$ARCHIVE.sha256"

log "build extras ready"
printf '  archive : %s (%s bytes)\n' "$ARCHIVE" "$BYTES"
printf '  sha256  : %s\n' "$DIGEST"
printf '  checksum: %s\n' "$ARCHIVE.sha256"
cat <<EOF
  contents: apple/<build>/<member> (pinned desktop_collection) + vendor-fw/ (from $VENDOR_FW)
  next    :
    1. Upload $(basename "$ARCHIVE") to an asset of a PRIVATE GitHub Release, e.g.:
         gh release upload private-inputs-2027-01 "$ARCHIVE" --repo <owner>/<private-repo> --clobber
    2. Set repository secret BUILD_EXTRAS_URL to its private Release download URL
       (https://github.com/<owner>/<private-repo>/releases/download/<tag>/build-extras.tar.zst)
       and PRIVATE_ASSET_TOKEN (Contents: read on that private repo).
    3. prebuilt.yml build-prebuilt downloads it via ci/private_download.sh, checks SHA256SUMS,
       merges apple/ into inputs/apple/ and vendor-fw/ into firmware/vendor/zhiyu/ for the
       compile only; the if: always() cleanup removes them again (README.md stays) and
       ci/compliance_check.py gates out/dist against any firmware/kernelcache leak.
EOF
