#!/usr/bin/env bash
# SPDX-License-Identifier: BSD-2-Clause-Patent
# Fetch, verify and unpack the pinned official Python embeddable distribution into a release tree.
#
#   bash ci/fetch-python-embed.sh [RELEASE_DIR]
#
# Result:
#   RELEASE_DIR/python-embed/python.exe + DLLs + stdlib zip + python312._pth (points at ..\installer)
# The archive is verified against pins/python-embed.lock.toml (size + SHA-256) before extraction;
# a mismatch aborts and leaves nothing behind.  The download is cached in out/cache/.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${REPO_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
RELEASE_DIR="${1:-$REPO_ROOT/out/release}"
CACHE_DIR="${CACHE_DIR:-$REPO_ROOT/out/cache}"
LOCK="$REPO_ROOT/pins/python-embed.lock.toml"

fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
log()  { printf '==> %s\n' "$*"; }

[ -f "$LOCK" ] || fail "missing $LOCK"
read -r URL FILENAME SIZE SHA256 PTH_LINES < <(python3 - "$LOCK" <<'PY'
import sys, tomllib
d = tomllib.load(open(sys.argv[1], "rb"))["python_embed"]
pth = ";".join(d["pth"])
print(d["url"], d["filename"], d["size"], d["sha256"], pth)
PY
) || fail "cannot read $LOCK"
[ -n "${SHA256:-}" ] || fail "pins/python-embed.lock.toml has no sha256"

mkdir -p "$CACHE_DIR"
ARCHIVE="$CACHE_DIR/$FILENAME"
if [ ! -f "$ARCHIVE" ]; then
  log "download $URL"
  curl -fsSL --retry 3 --retry-delay 2 -o "$ARCHIVE.part" "$URL" || fail "download failed"
  mv "$ARCHIVE.part" "$ARCHIVE"
else
  log "cached $ARCHIVE"
fi

log "verify size + SHA-256 against pins/python-embed.lock.toml"
python3 - "$ARCHIVE" "$SIZE" "$SHA256" <<'PY' || { rm -f "$ARCHIVE"; fail "verification failed (archive removed)"; }
import hashlib, os, sys
path, want_size, want_sha = sys.argv[1], int(sys.argv[2]), sys.argv[3].lower()
size = os.path.getsize(path)
if size != want_size:
    sys.exit(f"size mismatch: {size} != {want_size}")
h = hashlib.sha256()
with open(path, "rb") as fh:
    for chunk in iter(lambda: fh.read(1 << 20), b""):
        h.update(chunk)
if h.hexdigest() != want_sha:
    sys.exit(f"sha256 mismatch: {h.hexdigest()} != {want_sha}")
print(f"ok: {path} {size} bytes sha256={want_sha[:16]}...")
PY

mkdir -p "$RELEASE_DIR"
rm -rf "${RELEASE_DIR:?}/python-embed"
log "unpack python-embed into $RELEASE_DIR/python-embed"
python3 - "$ARCHIVE" "$RELEASE_DIR/python-embed" "$PTH_LINES" <<'PY' || fail "unpack failed"
import os, sys, zipfile
archive, dest, pth = sys.argv[1], sys.argv[2], sys.argv[3].split(";")
os.makedirs(dest, exist_ok=True)
with zipfile.ZipFile(archive) as z:
    for info in z.infolist():
        name = info.filename
        if name.endswith("/") or name.startswith("__MACOSX/"):
            continue
        # never let an archive member escape the destination
        target = os.path.realpath(os.path.join(dest, name))
        if not target.startswith(os.path.realpath(dest) + os.sep):
            sys.exit(f"refusing suspicious member {name!r}")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with z.open(info) as src, open(target, "wb") as out:
            while True:
                chunk = src.read(1 << 20)
                if not chunk:
                    break
                out.write(chunk)
    # The embeddable distribution reads python312._pth instead of PYTHONPATH/site; point it at our core.
    pth_names = [n for n in z.namelist() if n.endswith("._pth")]
    if len(pth_names) != 1:
        sys.exit(f"expected 1 ._pth in archive, found {pth_names}")
    with open(os.path.join(dest, pth_names[0]), "w", encoding="utf-8", newline="") as fh:
        for line in pth:
            fh.write(line + "\r\n")
    print("wrote", pth_names[0], "entries:", pth)
PY

[ -f "$RELEASE_DIR/python-embed/python.exe" ] || fail "python.exe missing after unpack"
log "python-embed ready in $RELEASE_DIR/python-embed"
