#!/usr/bin/env bash
# SPDX-License-Identifier: BSD-2-Clause-Patent
# Verifies the layout of the private devkit cache directory before it is saved/restored.
# usage: verify-cache.sh <out_dir> <pin_file> <need_ios 0|1> <need_macos 0|1> <need_kdk 0|1>
set -euo pipefail
OUT_DIR="$1"; PIN_FILE="$2"; NEED_IOS="$3"; NEED_MACOS="$4"; NEED_KDK="$5"
fail() { printf '[verify-cache] ERROR: %s\n' "$*" >&2; exit 1; }
pin_get() { python3 - "$PIN_FILE" "$1" "$2" <<'PY'
import sys, tomllib
print(tomllib.load(open(sys.argv[1], "rb"))[sys.argv[2]][sys.argv[3]])
PY
}
sha256_of() { # portable across macOS (shasum) and Linux runners (sha256sum)
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{print $1}'
  elif command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  else
    python3 -c 'import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$1"
  fi
}

if [ "$NEED_IOS" = "1" ]; then
  d="$OUT_DIR/$(pin_get sdk_ios directory)"
  [ -f "$d/SDKSettings.json" ] || fail "missing $d/SDKSettings.json"
  [ "$(sha256_of "$d/SDKSettings.json")" = "$(pin_get sdk_ios settings_sha256)" ] || fail "iPhoneOS SDKSettings pin mismatch"
  [ -d "$d/System/Library/Frameworks" ] || fail "$d does not look like an SDK"
  echo "[verify-cache] iPhoneOS SDK OK: $(basename "$d")"
fi
if [ "$NEED_MACOS" = "1" ]; then
  d="$OUT_DIR/$(pin_get sdk_macos directory)"
  [ -f "$d/SDKSettings.json" ] || fail "missing $d/SDKSettings.json"
  [ "$(sha256_of "$d/SDKSettings.json")" = "$(pin_get sdk_macos settings_sha256)" ] || fail "MacOSX SDKSettings pin mismatch"
  [ -d "$d/System/Library/Frameworks" ] || fail "$d does not look like an SDK"
  echo "[verify-cache] MacOSX SDK OK: $(basename "$d")"
fi
if [ "$NEED_KDK" = "1" ]; then
  d="$OUT_DIR/kdk"
  [ -d "$d" ] || fail "missing $d"
  [ -n "$(find "$d" -name '*.h' -print -quit)" ] || fail "KDK cache has no headers"
  bad="$(find "$d" -type f \( -name '*.a' -o -name '*.dylib' -o -name '*.o' -o -name '*.dmg' \) -print -quit)"
  [ -z "$bad" ] || fail "KDK cache is not headers-only ($bad)"
  for mod in CoreEntitlements TrustCache CodeSignature TrustedExecutionMonitor; do
    [ -n "$(find "$d" -path "*$mod*" -name '*.h' -print -quit)" ] || fail "KDK cache lacks $mod headers"
  done
  echo "[verify-cache] KDK headers OK: $(find "$d" -name '*.h' | wc -l | tr -d ' ') headers"
fi
# No big Apple installer images may ever sneak into the cache
bad="$(find "$OUT_DIR" -maxdepth 3 -type f \( -name '*.dmg' -o -name '*.ipsw' -o -name '*.xip' -o -name '*.pkg' \) -print -quit)"
[ -z "$bad" ] || fail "forbidden installer image in cache: $bad"
echo "[verify-cache] OK"
