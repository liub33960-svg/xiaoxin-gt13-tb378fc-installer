#!/usr/bin/env bash
# SPDX-License-Identifier: BSD-2-Clause-Patent
# Build the open-source host-side helper tools shipped in zhiyu-prebuilt-userland.tar.zst under
# host-tools/<platform>/ (pinned in pins/host-tools.lock.toml):
#
#   linux-x86_64   mkapfs, apfsck (static apfsprogs + pinned patches), lzfse, liblzfse.a, lzfse.h, lz4
#   darwin-arm64   lzfse, liblzfse.a, lzfse.h, lz4   (native macOS runner)
#   darwin-x86_64  lzfse, liblzfse.a, lzfse.h, lz4   (clang -arch x86_64 / ld -arch x86_64)
#
# Output layout: OUT/<platform>/<files> + OUT/<platform>/manifest.json (OUT defaults to
# <repo>/out/host-tools, which is exactly what ci/build-prebuilt.sh copies into the userland stage).
#
# Usage:
#   bash ci/build-host-tools.sh [--platform linux-x86_64|darwin-arm64|darwin-x86_64]
#                               [--out DIR] [--work DIR]
#   bash ci/build-host-tools.sh --verify ROOT
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${REPO_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
LOCK="$REPO_ROOT/pins/host-tools.lock.toml"
OUT="${OUT:-$REPO_ROOT/out/host-tools}"
WORK="${WORK:-$REPO_ROOT/out/host-tools-work}"
PLATFORM=""
VERIFY=""
JOBS="${JOBS:-$( (nproc 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo 2) )}"
LZFSE_CFLAGS="-O2 -Wall -Wno-unknown-pragmas -Wno-unused-variable -DNDEBUG -D_POSIX_C_SOURCE -std=c99 -fvisibility=hidden"

log()  { printf '==> %s\n' "$*"; }
fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --platform) [ $# -ge 2 ] || fail "--platform needs a value"; PLATFORM="$2"; shift 2 ;;
    --out)      [ $# -ge 2 ] || fail "--out needs a value"; OUT="$2"; shift 2 ;;
    --work)     [ $# -ge 2 ] || fail "--work needs a value"; WORK="$2"; shift 2 ;;
    --verify)   [ $# -ge 2 ] || fail "--verify needs a value"; VERIFY="$2"; shift 2 ;;
    -h|--help)  sed -n '2,18p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) fail "unknown argument: $1" ;;
  esac
done

[ -f "$SCRIPT_DIR/host_tools.py" ] || fail "missing $SCRIPT_DIR/host_tools.py"

if [ -n "$VERIFY" ]; then
  exec python3 "$SCRIPT_DIR/host_tools.py" verify "$VERIFY"
fi

[ -f "$LOCK" ] || fail "missing pin file $LOCK (pins/host-tools.lock.toml)"

if [ -z "$PLATFORM" ]; then
  case "$(uname -s)-$(uname -m)" in
    Linux-x86_64)  PLATFORM=linux-x86_64 ;;
    Darwin-arm64)  PLATFORM=darwin-arm64 ;;
    Darwin-x86_64) PLATFORM=darwin-x86_64 ;;
    *) fail "unsupported build host $(uname -s)/$(uname -m); pass --platform explicitly" ;;
  esac
fi
case "$PLATFORM" in
  linux-x86_64|darwin-arm64|darwin-x86_64) ;;
  *) fail "unknown platform '$PLATFORM' (linux-x86_64|darwin-arm64|darwin-x86_64)" ;;
esac

lock_get() { python3 "$SCRIPT_DIR/host_tools.py" get "$LOCK" "$1" "$2"; }

fetch_pinned() { # fetch_pinned <section> <dest>
  local name="$1" dest="$2" url commit head
  url="$(lock_get "$name" git)"
  commit="$(lock_get "$name" commit)"
  if [ -d "$dest/.git" ] && [ "$(git -C "$dest" rev-parse HEAD 2>/dev/null || true)" = "$commit" ]; then
    return 0
  fi
  rm -rf "$dest"
  mkdir -p "$dest"
  log "$name: fetch $url @ $commit"
  git -C "$dest" init -q
  git -C "$dest" remote add origin "$url"
  # GitHub serves reachable commits by SHA; fall back to a full ref fetch if the remote refuses.
  if ! git -C "$dest" fetch -q --depth=1 origin "$commit" 2>/dev/null; then
    git -C "$dest" fetch -q origin "+refs/heads/*:refs/remotes/origin/*" "+refs/tags/*:refs/tags/*"
  fi
  git -C "$dest" checkout -q --detach "$commit"
  head="$(git -C "$dest" rev-parse HEAD)"
  [ "$head" = "$commit" ] || fail "$name: checked out $head, pinned $commit"
}

prepare_patched_source() { # prepare_patched_source <section> <dest>
  local section="$1" dest="$2" identity stamp patch_list rel
  identity="$(python3 "$SCRIPT_DIR/host_tools.py" identity "$LOCK" "$section" "$REPO_ROOT")" \
    || fail "$section: cannot compute pin identity (are the upstream image/ patches present?)"
  stamp="$dest/.pinned-identity"
  if [ -d "$dest/.git" ] && [ -f "$stamp" ] && [ "$(cat "$stamp")" = "$identity" ]; then
    log "$section: reusing patched checkout in $dest"
    return 0
  fi
  rm -rf "$dest"
  fetch_pinned "$section" "$dest"
  patch_list="$(python3 "$SCRIPT_DIR/host_tools.py" patches "$LOCK" "$section")"
  while IFS= read -r rel; do
    [ -n "$rel" ] || continue
    [ -f "$REPO_ROOT/$rel" ] || fail "$section: patch missing: $REPO_ROOT/$rel (the published repo must include the upstream image/ tree)"
    log "$section: apply $rel"
    ( cd "$dest" && patch -s -p1 --forward -i "$REPO_ROOT/$rel" ) || fail "$section: failed to apply $rel"
  done <<EOF
$patch_list
EOF
  printf '%s\n' "$identity" > "$stamp"
}

build_linux_x86_64() {
  command -v gcc >/dev/null 2>&1 || fail "gcc not found (apt-get install build-essential)"
  command -v make >/dev/null 2>&1 || fail "make not found (apt-get install build-essential)"
  command -v patch >/dev/null 2>&1 || fail "patch not found (apt-get install patch)"
  local src="$WORK/apfsprogs" short lz l4
  prepare_patched_source apfsprogs "$src"
  short="$(printf '%.8s' "$(lock_get apfsprogs commit)")"
  log "apfsprogs: static mkapfs + apfsck (GIT_COMMIT=$short)"
  ( cd "$src" && make -s -C mkapfs clean >/dev/null 2>&1 || true )
  ( cd "$src" && make -s -C mkapfs CC=gcc CFLAGS="-O2 -ffile-prefix-map=$src=." LDFLAGS=-static GIT_COMMIT="$short" )
  ( cd "$src" && make -s -C apfsck clean >/dev/null 2>&1 || true )
  ( cd "$src" && make -s -C apfsck CC=gcc CFLAGS="-O2 -ffile-prefix-map=$src=." LDFLAGS=-static GIT_COMMIT="$short" )
  install -m 0755 "$src/mkapfs/mkapfs" "$STAGE/mkapfs"
  install -m 0755 "$src/apfsck/apfsck" "$STAGE/apfsck"

  lz="$WORK/lzfse"
  fetch_pinned lzfse "$lz"
  rm -rf "$lz/build"
  log "lzfse: build lzfse + liblzfse.a"
  ( cd "$lz" && make -s CC=gcc CFLAGS="$LZFSE_CFLAGS -ffile-prefix-map=$lz=." )
  install -m 0755 "$lz/build/bin/lzfse" "$STAGE/lzfse"
  install -m 0644 "$lz/build/bin/liblzfse.a" "$STAGE/liblzfse.a"
  install -m 0644 "$lz/src/lzfse.h" "$STAGE/lzfse.h"

  l4="$WORK/lz4"
  fetch_pinned lz4 "$l4"
  rm -f "$l4/programs/lz4" "$l4/programs"/*.o "$l4/lib"/*.o
  log "lz4: build CLI"
  ( cd "$l4" && make -s -C programs CC=gcc CFLAGS="-O2 -ffile-prefix-map=$l4=." lz4 )
  install -m 0755 "$l4/programs/lz4" "$STAGE/lz4"
}

build_darwin() { # build_darwin <platform> <arch>
  local platform="$1" arch="$2" native cc ld lz l4
  command -v clang >/dev/null 2>&1 || fail "clang not found (macOS runners provide it via Xcode)"
  command -v make >/dev/null 2>&1 || fail "make not found on macOS runner"
  native="$(uname -m)"
  if [ "$arch" = "$native" ]; then
    cc="clang"; ld="ld"
  else
    cc="clang -arch $arch"; ld="ld -arch $arch"
  fi

  lz="$WORK/lzfse"
  fetch_pinned lzfse "$lz"
  rm -rf "$lz/build"
  log "lzfse ($platform): CC=$cc"
  ( cd "$lz" && make -s CC="$cc" LD="$ld" CFLAGS="$LZFSE_CFLAGS -ffile-prefix-map=$lz=." )
  install -m 0755 "$lz/build/bin/lzfse" "$STAGE/lzfse"
  install -m 0644 "$lz/build/bin/liblzfse.a" "$STAGE/liblzfse.a"
  install -m 0644 "$lz/src/lzfse.h" "$STAGE/lzfse.h"

  l4="$WORK/lz4"
  fetch_pinned lz4 "$l4"
  rm -f "$l4/programs/lz4" "$l4/programs"/*.o "$l4/lib"/*.o
  log "lz4 ($platform): CC=$cc"
  ( cd "$l4" && make -s -C programs CC="$cc" CFLAGS="-O2 -ffile-prefix-map=$l4=." lz4 )
  install -m 0755 "$l4/programs/lz4" "$STAGE/lz4"
}

STAGE="$OUT/$PLATFORM"
rm -rf "$STAGE"
mkdir -p "$STAGE" "$WORK"
log "host tools: platform=$PLATFORM out=$STAGE jobs=$JOBS"

case "$PLATFORM" in
  linux-x86_64)  build_linux_x86_64 ;;
  darwin-arm64)  build_darwin "$PLATFORM" arm64 ;;
  darwin-x86_64) build_darwin "$PLATFORM" x86_64 ;;
esac

python3 "$SCRIPT_DIR/host_tools.py" manifest "$STAGE" --platform "$PLATFORM" --repo-root "$REPO_ROOT"
log "host tools ready: $STAGE"
ls -l "$STAGE"
