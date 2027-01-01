#!/usr/bin/env bash
# SPDX-License-Identifier: BSD-2-Clause-Patent
# Assemble the publish-ready GitHub repository from the upstream working tree (voiddel_26c91)
# plus the foxshuoInstaller_v2 overlay, following docs/GITHUB_CI_FIRST_RUN.md sections 1.1-1.3.
#
#   bash ci/assemble-publish-repo.sh --source <voiddel_26c91 working tree> --out <new dir>
#                                    [--overlay <foxshuoInstaller_v2>]
#                                    [--bento-dir <dir containing menu_macos/menu_android.rgb565>]
#                                    [--apps-dir <dir containing foxshuoControl/ foxshuoCamera/ ErhaiTouchKeyboard/>]
#                                    [--version X.Y.Z]
#
# Guarantees:
#   * source trees are only read; nothing is ever written into --source or --overlay
#   * --out must be a new (or empty) directory
#   * vendor firmware binaries (firmware/vendor/zhiyu/*) are NEVER copied: only README.md is taken
#     (from the working tree, or from git HEAD if it was deleted locally)
#   * VERSION is written from the v2 package version (src/installer/foxshuo/__init__.py)
#   * exits 3 when required inputs are still missing or known CI blockers remain (prints them),
#     0 when the assembled tree is ready to push, 2 on usage/fatal errors.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OVERLAY="${OVERLAY:-$(cd "$SCRIPT_DIR/.." && pwd)}"
SOURCE=""
OUT=""
BENTO_DIR=""
APPS_DIR=""
VERSION=""

log()  { printf '\n==> %s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
fail() { printf 'ERROR: %s\n' "$*" >&2; exit 2; }

usage() {
  sed -n '2,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
  case "$1" in
    --source)    [ $# -ge 2 ] || fail "--source needs a value"; SOURCE="$2"; shift 2 ;;
    --out)       [ $# -ge 2 ] || fail "--out needs a value"; OUT="$2"; shift 2 ;;
    --overlay)   [ $# -ge 2 ] || fail "--overlay needs a value"; OVERLAY="$2"; shift 2 ;;
    --bento-dir) [ $# -ge 2 ] || fail "--bento-dir needs a value"; BENTO_DIR="$2"; shift 2 ;;
    --apps-dir)  [ $# -ge 2 ] || fail "--apps-dir needs a value"; APPS_DIR="$2"; shift 2 ;;
    --version)   [ $# -ge 2 ] || fail "--version needs a value"; VERSION="$2"; shift 2 ;;
    -h|--help)   usage; exit 0 ;;
    *) fail "unknown argument: $1 (try --help)" ;;
  esac
done

[ -n "$OUT" ] || fail "--out is required (a new or empty directory)"
OVERLAY="$(cd "$OVERLAY" && pwd)" || fail "--overlay not found"
if [ -z "$SOURCE" ]; then
  SOURCE="$OVERLAY/../voiddel_26c91"
fi
SOURCE="$(cd "$SOURCE" && pwd)" || fail "--source not found: $SOURCE"
[ -f "$SOURCE/tools/build" ] || fail "$SOURCE does not look like voiddel_26c91 (tools/build missing)"
[ -f "$OVERLAY/src/scripts/install.sh" ] || fail "$OVERLAY does not look like foxshuoInstaller_v2 (src/scripts/install.sh missing)"
[ "$SOURCE" != "$OUT" ] || fail "--out must not be the source tree"
[ "$OVERLAY" != "$OUT" ] || fail "--out must not be the overlay tree"

if [ -e "$OUT" ]; then
  [ -d "$OUT" ] || fail "--out exists and is not a directory: $OUT"
  if [ -n "$(ls -A "$OUT" 2>/dev/null)" ]; then
    fail "--out must be a new or empty directory (refusing to overwrite): $OUT"
  fi
fi
mkdir -p "$OUT"

MISSING=""
BLOCKERS=""
NOTES=""
add_missing() { MISSING="${MISSING}  - $1
"; }
add_blocker() { BLOCKERS="${BLOCKERS}  - $1
"; }
add_note()    { NOTES="${NOTES}  - $1
"; }

# ---------------------------------------------------------------------------------------------
# 1. Upstream working tree (allow-list only; never `git archive HEAD`, the tree has local edits)
# ---------------------------------------------------------------------------------------------
log "copy upstream working tree from $SOURCE"
copy_tree() { # copy_tree <relative path>
  local rel="$1"
  [ -e "$SOURCE/$rel" ] || fail "upstream source missing: $SOURCE/$rel"
  mkdir -p "$OUT/$(dirname "$rel")"
  cp -R "$SOURCE/$rel" "$OUT/$rel"
}
copy_tree tools
rm -rf "$OUT/tools/installer-build"      # superseded by the v2 installer-build/ overlay
copy_tree boot
copy_tree drivers
copy_tree image
copy_tree userland
copy_tree boards
copy_tree LICENSES
copy_tree pins
for rel in LICENSE NOTICE; do
  [ -f "$SOURCE/$rel" ] || fail "upstream source missing: $SOURCE/$rel"
  cp "$SOURCE/$rel" "$OUT/$rel"
done

# kernel keep-symbol table (only this file, not the whole kernel/ tree)
[ -f "$SOURCE/kernel/config/desktop-kc-keep.txt" ] || fail "upstream source missing: kernel/config/desktop-kc-keep.txt"
mkdir -p "$OUT/kernel/config"
cp "$SOURCE/kernel/config/desktop-kc-keep.txt" "$OUT/kernel/config/desktop-kc-keep.txt"

# firmware/vendor/zhiyu: README.md ONLY — vendor firmware binaries must never enter the repo
mkdir -p "$OUT/firmware/vendor/zhiyu"
if [ -f "$SOURCE/firmware/vendor/zhiyu/README.md" ]; then
  cp "$SOURCE/firmware/vendor/zhiyu/README.md" "$OUT/firmware/vendor/zhiyu/README.md"
elif git -C "$SOURCE" show HEAD:firmware/vendor/zhiyu/README.md > "$OUT/firmware/vendor/zhiyu/README.md" 2>/dev/null; then
  add_note "firmware/vendor/zhiyu/README.md was deleted in the working tree; restored from git HEAD (binaries NOT copied)"
else
  rm -f "$OUT/firmware/vendor/zhiyu/README.md"
  add_missing "firmware/vendor/zhiyu/README.md (missing in working tree and git HEAD)"
fi

# ---------------------------------------------------------------------------------------------
# 2. v2 overlay (docs/GITHUB_CI_FIRST_RUN.md section 1.2)
# ---------------------------------------------------------------------------------------------
log "overlay foxshuoInstaller_v2 from $OVERLAY"
overlay_dir() { # overlay_dir <relative dir>
  local rel="$1"
  [ -d "$OVERLAY/$rel" ] || fail "overlay missing directory: $OVERLAY/$rel"
  rm -rf "${OUT:?}/$rel"
  mkdir -p "$OUT/$(dirname "$rel")"
  cp -R "$OVERLAY/$rel" "$OUT/$rel"
}
overlay_dir src
overlay_dir ci
overlay_dir installer-build
overlay_dir resources
overlay_dir tests
overlay_dir docs
mkdir -p "$OUT/pins" "$OUT/.github/workflows"
cp -R "$OVERLAY/pins"/. "$OUT/pins/"
cp -R "$OVERLAY/.github/workflows"/. "$OUT/.github/workflows/"

# strip interpreter / OS junk from the assembled tree
find "$OUT" \( -name '__pycache__' -o -name '.DS_Store' \) -prune -exec rm -rf {} + 2>/dev/null || true
find "$OUT" -type f -name '*.pyc' -delete 2>/dev/null || true

# ---------------------------------------------------------------------------------------------
# 3. VERSION (v2 package version; upstream 1.2.0 would mismatch release metadata)
# ---------------------------------------------------------------------------------------------
upstream_version="$(cat "$SOURCE/VERSION" 2>/dev/null || echo unknown)"
if [ -z "$VERSION" ]; then
  VERSION="$(sed -n 's/^__version__ = "\([^"]*\)"$/\1/p' "$OVERLAY/src/installer/foxshuo/__init__.py" | head -n 1)"
fi
[ -n "$VERSION" ] || fail "cannot determine v2 version; pass --version"
printf '%s\n' "$VERSION" > "$OUT/VERSION"
add_note "VERSION written as $VERSION (v2; upstream working tree had $upstream_version)"

# ---------------------------------------------------------------------------------------------
# 4. boot/bento menu frames (docs section 1.3 item 1)
# ---------------------------------------------------------------------------------------------
SOURCE_PARENT="$(cd "$SOURCE/.." && pwd)"
mkdir -p "$OUT/boot/bento"
for frame in menu_macos.rgb565 menu_android.rgb565; do
  if [ -f "$OUT/boot/bento/$frame" ]; then
    continue
  fi
  if [ -z "$BENTO_DIR" ] && [ -f "$SOURCE_PARENT/stage0_boot/$frame" ]; then
    BENTO_DIR="$SOURCE_PARENT/stage0_boot"
  fi
  if [ -n "$BENTO_DIR" ] && [ -f "$BENTO_DIR/$frame" ]; then
    cp "$BENTO_DIR/$frame" "$OUT/boot/bento/$frame"
    add_note "boot/bento/$frame copied from $BENTO_DIR"
  else
    add_missing "boot/bento/$frame (copy the self-rendered frame from the local stage4/stage0_boot or pass --bento-dir)"
  fi
done

# ---------------------------------------------------------------------------------------------
# 5. apps/ Swift sources (docs section 1.3 item 2)
# ---------------------------------------------------------------------------------------------
copy_app_dir() { # copy_app_dir <src dir> <dst dir>  (drops build outputs / archives / caches)
  local src="$1" dst="$2"
  mkdir -p "$dst"
  ( cd "$src" && tar -cf - \
      --exclude='build' --exclude='*.app' --exclude='*.app.zip' --exclude='*.tar.gz' \
      --exclude='*.o' --exclude='*.o.d' --exclude='__pycache__' --exclude='*.pyc' \
      --exclude='.DS_Store' . ) | ( cd "$dst" && tar -xf - )
}

mkdir -p "$OUT/apps"
if [ -n "$APPS_DIR" ]; then
  [ -d "$APPS_DIR" ] || fail "--apps-dir not found: $APPS_DIR"
  for app in foxshuoControl foxshuoCamera ErhaiTouchKeyboard; do
    if [ -d "$APPS_DIR/$app" ]; then
      copy_app_dir "$APPS_DIR/$app" "$OUT/apps/$app"
      add_note "apps/$app copied from $APPS_DIR/$app"
    fi
  done
  if [ -f "$APPS_DIR/EldenIcon.swift" ]; then
    cp "$APPS_DIR/EldenIcon.swift" "$OUT/apps/EldenIcon.swift"
  fi
else
  # local stage4 layout: sibling foxshuoControl/, foxshuoCamera/, osk_v110/ (-> ErhaiTouchKeyboard)
  if [ -d "$SOURCE_PARENT/foxshuoControl" ]; then
    copy_app_dir "$SOURCE_PARENT/foxshuoControl" "$OUT/apps/foxshuoControl"
    add_note "apps/foxshuoControl copied from $SOURCE_PARENT/foxshuoControl"
  fi
  if [ -d "$SOURCE_PARENT/foxshuoCamera" ]; then
    copy_app_dir "$SOURCE_PARENT/foxshuoCamera" "$OUT/apps/foxshuoCamera"
    add_note "apps/foxshuoCamera copied from $SOURCE_PARENT/foxshuoCamera"
  fi
  if [ -d "$SOURCE_PARENT/osk_v110" ]; then
    copy_app_dir "$SOURCE_PARENT/osk_v110" "$OUT/apps/ErhaiTouchKeyboard"
    add_note "apps/ErhaiTouchKeyboard copied from $SOURCE_PARENT/osk_v110 (renamed to the CI app name)"
  fi
  if [ -f "$SOURCE_PARENT/EldenIcon.swift" ] && [ ! -f "$OUT/apps/EldenIcon.swift" ]; then
    cp "$SOURCE_PARENT/EldenIcon.swift" "$OUT/apps/EldenIcon.swift"
    add_note "apps/EldenIcon.swift copied from $SOURCE_PARENT/EldenIcon.swift (needed by foxshuoControl build)"
  fi
fi

check_app() { # check_app <app dir name> <expected build script>
  local app="$1" script="$2" dir="$OUT/apps/$1" hits
  if [ ! -d "$dir" ]; then
    add_missing "apps/$app (directory missing; pass --apps-dir or place it next to the source tree)"
    return
  fi
  if [ ! -f "$dir/$script" ]; then
    add_missing "apps/$app/$script (ci/build-swift-apps.sh expects this build script)"
    return
  fi
  hits="$(grep -n '/Users/\|/home/' "$dir/$script" 2>/dev/null | head -n 3 || true)"
  if [ -n "$hits" ]; then
    add_blocker "apps/$app/$script hard-codes a local home path (breaks on GitHub runners; use SCRIPT_DIR): $hits"
  fi
}
check_app foxshuoControl build_foxshuo_control.sh
check_app foxshuoCamera build.sh
check_app ErhaiTouchKeyboard build_local.sh
if [ -f "$OUT/apps/foxshuoControl/build_foxshuo_control.sh" ] \
   && grep -q 'EldenIcon.swift' "$OUT/apps/foxshuoControl/build_foxshuo_control.sh" \
   && [ ! -f "$OUT/apps/EldenIcon.swift" ]; then
  add_blocker "apps/EldenIcon.swift missing (apps/foxshuoControl/build_foxshuo_control.sh reads ../EldenIcon.swift)"
fi

# ---------------------------------------------------------------------------------------------
# 6. Checks: workflow wiring, firmware exclusion, compliance gate, shell syntax
# ---------------------------------------------------------------------------------------------
if ! grep -q '^  host-tools:$' "$OUT/.github/workflows/prebuilt.yml"; then
  add_blocker ".github/workflows/prebuilt.yml has no host-tools job (build-prebuilt needs out/host-tools)"
fi
if [ ! -f "$OUT/pins/host-tools.lock.toml" ] || [ ! -f "$OUT/ci/build-host-tools.sh" ]; then
  add_blocker "host-tools build inputs missing (pins/host-tools.lock.toml / ci/build-host-tools.sh)"
fi

fw_extra="$(cd "$OUT/firmware" && find . -type f ! -path './vendor/zhiyu/README.md' -print 2>/dev/null | head -n 5)"
if [ -n "$fw_extra" ]; then
  fail "firmware/ contains non-README files (vendor binaries must never be copied): $fw_extra"
fi
if [ -d "$OUT/boot" ] && find "$OUT/boot" -type f \( -name '*.mbn' -o -name '*.mdt' -o -name '*.elf' \) | grep -q .; then
  fail "boot/ contains firmware binaries; refusing to assemble"
fi

log "compliance gate over overlay dirs (resources ci pins installer-build src)"
python3 "$OUT/ci/compliance_check.py" "$OUT/resources" "$OUT/ci" "$OUT/pins" "$OUT/installer-build" "$OUT/src" \
  || fail "compliance gate failed on the assembled tree"

# local home paths copied from the working tree / apps would leak the developer's machine into the
# public repo (tests/ and docs/ are excluded: tests legitimately contain fixture path strings)
log "scan copied trees for local home paths"
home_hits="$(cd "$OUT" && grep -rInE '/(Users|home)/[A-Za-z0-9_.-]{2,}/' \
    apps tools boot drivers image userland boards kernel pins resources ci installer-build src \
    2>/dev/null | head -n 20 || true)"
if [ -n "$home_hits" ]; then
  while IFS= read -r hit; do
    [ -n "$hit" ] || continue
    add_blocker "local home path in $hit (derive the path from SCRIPT_DIR or an environment variable)"
  done <<EOF
$home_hits
EOF
fi

log "shell syntax check"
for script in "$OUT/ci"/*.sh "$OUT/ci/devkit"/*.sh "$OUT/installer-build/init" "$OUT/src/scripts/install.sh"; do
  [ -f "$script" ] || continue
  bash -n "$script" || fail "syntax error in $script"
done

file_count="$(find "$OUT" -type f | wc -l | tr -d ' ')"
size="$(du -sh "$OUT" | awk '{ print $1 }')"

printf '\n==> publish repo assembled: %s\n' "$OUT"
printf '    upstream : %s (working tree, read-only)\n' "$SOURCE"
printf '    overlay  : %s\n' "$OVERLAY"
printf '    version  : %s (upstream VERSION was %s)\n' "$VERSION" "$upstream_version"
printf '    files    : %s (%s)\n' "$file_count" "$size"
if [ -n "$NOTES" ]; then printf 'notes:\n%s' "$NOTES"; fi
if [ -n "$MISSING" ] || [ -n "$BLOCKERS" ]; then
  if [ -n "$MISSING" ]; then printf '\nMISSING (required before pushing):\n%s' "$MISSING"; fi
  if [ -n "$BLOCKERS" ]; then printf '\nBLOCKERS (will fail in CI):\n%s' "$BLOCKERS"; fi
  printf '\nstatus: NOT READY — fix the items above (or re-run with --bento-dir / --apps-dir)\n'
  exit 3
fi
printf '\nstatus: READY — next: review git status, push to GitHub and follow docs/GITHUB_CI_FIRST_RUN.md\n'
