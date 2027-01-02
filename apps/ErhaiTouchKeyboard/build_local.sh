#!/usr/bin/env bash
set -euo pipefail

BASE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$BASE/src/userland/osk"
INC="$BASE/src/drivers/common/include"
WORK="$BASE/build"
ROOT="$WORK/install"
SDK="$(xcrun --show-sdk-path)"
CC="$(xcrun --find clang)"
LD="$(xcrun --find ld)"

IDENTIFIER="org.erhai.inputmethod.touchkeyboard"
NAME="ErhaiTouchKeyboard"
APP="Library/Input Methods/${NAME}.app"

rm -rf "$WORK"
mkdir -p "$ROOT/usr/local/libexec" "$ROOT/Library/LaunchAgents" "$ROOT/$APP/Contents/MacOS" "$ROOT/$APP/Contents/Resources/en.lproj" "$ROOT/$APP/Contents/Resources/zh-Hans.lproj"

compile_and_link() {
  local prog="$1"
  local target="$2"
  shift 2
  local fws=("Carbon" "CoreFoundation" "CoreGraphics" "Foundation" "IOKit" "$@")
  local fw_args=()
  for f in "${fws[@]}"; do
    fw_args+=("-framework" "$f")
  done

  "$CC" -target arm64e-apple-macos14.0 -isysroot "$SDK" \
    -Wall -Wextra -O2 -fobjc-arc -fblocks \
    -I"$INC" \
    -DTOUCH_KEYBOARD_ID="\"$IDENTIFIER\"" \
    -DTOUCH_KEYBOARD_PRODUCT="\"$NAME\"" \
    -DTOUCH_KEYBOARD_APP="\"/$APP\"" \
    -c "$SRC/${prog}.m" -o "$WORK/${prog}.o"

  "$LD" -arch arm64e -platform_version macos 14.0 26.1 -syslibroot "$SDK" \
    -o "$target" "$WORK/${prog}.o" \
    -F"$SDK/System/Library/PrivateFrameworks" \
    "${fw_args[@]}" -lobjc -lSystem
  chmod 0755 "$target"
}

echo "[1/4] Compiling erhai-osk..."
compile_and_link "erhai-osk" "$ROOT/usr/local/libexec/erhai-osk"

cat > "$WORK/erhai-osk.entitlements.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>com.apple.private.accessibility.visuals</key><true/>
</dict>
</plist>
EOF
codesign --force --sign - --identifier org.erhai.osk --entitlements "$WORK/erhai-osk.entitlements.plist" "$ROOT/usr/local/libexec/erhai-osk"

echo "[2/4] Copying LaunchAgents..."
cp "$SRC/org.erhai.osk.plist" "$ROOT/Library/LaunchAgents/"
cp "$SRC/org.erhai.touchkeyboard.plist" "$ROOT/Library/LaunchAgents/"
chmod 0644 "$ROOT/Library/LaunchAgents/"*.plist

echo "[3/4] Compiling ErhaiTouchKeyboard.app..."
compile_and_link "TouchKeyboard" "$ROOT/$APP/Contents/MacOS/$NAME" AppKit ApplicationServices InputMethodKit QuartzCore SkyLight

python3 - "$ROOT/$APP" "$IDENTIFIER" "$NAME" <<'PY'
import plistlib, sys
from pathlib import Path
app = Path(sys.argv[1])
ident, name = sys.argv[2], sys.argv[3]
info = dict(
    CFBundleDevelopmentRegion='en',
    CFBundleDisplayName='On-Screen Keyboard',
    CFBundleExecutable=name,
    CFBundleIdentifier=ident,
    CFBundleName='On-Screen Keyboard',
    CFBundlePackageType='APPL',
    CFBundleShortVersionString='1.1.0',
    CFBundleVersion='1.1.0',
    LSMinimumSystemVersion='14.0',
    LSUIElement=True,
    InputMethodType='palette',
    ComponentInvisibleInSystemUI=True,
    InputMethodConnectionName=f'{ident}_Connection',
    InputMethodServerControllerClass='TouchKeyboardController',
    tsInputMethodCharacterRepertoireKey=['Latn'],
)
(app / 'Contents/Info.plist').write_bytes(plistlib.dumps(info))
for lang, title in {'en': 'On-Screen Keyboard', 'zh-Hans': '屏幕键盘'}.items():
    p = app / f'Contents/Resources/{lang}.lproj/InfoPlist.strings'
    p.write_bytes(plistlib.dumps({'CFBundleDisplayName': title, 'CFBundleName': title}))
PY

cat > "$WORK/touchkeyboard.entitlements.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>com.apple.developer.hid.virtual.device</key><true/>
  <key>com.apple.private.SkyLight.accessibility.ui</key><true/>
  <key>com.apple.private.tcc.allow</key>
  <array>
    <string>kTCCServiceAccessibility</string>
  </array>
</dict>
</plist>
EOF
codesign --force --sign - --entitlements "$WORK/touchkeyboard.entitlements.plist" "$ROOT/$APP"

echo "[4/4] Packaging tarball..."
tar -czf "$BASE/osk_v110_zhiyu.tar.gz" -C "$ROOT" usr Library
ls -lh "$BASE/osk_v110_zhiyu.tar.gz"
file "$ROOT/usr/local/libexec/erhai-osk" "$ROOT/$APP/Contents/MacOS/$NAME"
echo "BUILD SUCCESS"
