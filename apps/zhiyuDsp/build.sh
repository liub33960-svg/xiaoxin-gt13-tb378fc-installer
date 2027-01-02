#!/usr/bin/env bash
# SPDX-License-Identifier: BSD-2-Clause-Patent
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
OUT_DIR="${1:-$SCRIPT_DIR/build}"
mkdir -p "$OUT_DIR"

if [[ -d "/Applications/Xcode.app/Contents/Developer" ]]; then
  export DEVELOPER_DIR="/Applications/Xcode.app/Contents/Developer"
fi
unset SDKROOT
SDK="$(xcrun --sdk macosx --show-sdk-path)"
TARGET="${ZHIYU_MACOS_TARGET:-arm64-apple-macos26.0}"

clang++ -std=c++17 -target "$TARGET" -isysroot "$SDK" -O2 \
  "$SCRIPT_DIR/zhiyu_dsp.cpp" \
  -framework CoreAudio -framework CoreFoundation \
  -o "$OUT_DIR/zhiyu-dsp"
chmod 0755 "$OUT_DIR/zhiyu-dsp"
codesign --force --sign - "$OUT_DIR/zhiyu-dsp"
echo "PASS Built $OUT_DIR/zhiyu-dsp"
