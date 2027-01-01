#!/usr/bin/env bash
set -euo pipefail

UID_NUM="$(id -u)"
echo "[1/5] Stopping any existing on-screen keyboard agents..."
launchctl bootout "gui/${UID_NUM}/org.erhai.osk" 2>/dev/null || true
launchctl bootout "gui/${UID_NUM}/org.erhai.touchkeyboard" 2>/dev/null || true
launchctl bootout "gui/${UID_NUM}/org.elden.keyboard" 2>/dev/null || true
launchctl bootout "gui/${UID_NUM}/org.zhiyu.eldenkeyboard" 2>/dev/null || true
pkill -x erhai-osk 2>/dev/null || true
pkill -x ErhaiTouchKeyboard 2>/dev/null || true
pkill -x EldenKeyboard 2>/dev/null || true

echo "[2/5] Installing erhai-osk & ErhaiTouchKeyboard.app..."
rm -rf /tmp/osk_stage && mkdir -p /tmp/osk_stage
tar -xzf /tmp/osk_v110_zhiyu.tar.gz -C /tmp/osk_stage
sudo mkdir -p /usr/local/libexec "/Library/Input Methods" /Library/LaunchAgents
sudo rm -rf "/Library/Input Methods/ErhaiTouchKeyboard.app"
sudo cp -f /tmp/osk_stage/usr/local/libexec/erhai-osk /usr/local/libexec/erhai-osk
sudo cp -a "/tmp/osk_stage/Library/Input Methods/ErhaiTouchKeyboard.app" "/Library/Input Methods/ErhaiTouchKeyboard.app"
sudo cp -f /tmp/osk_stage/Library/LaunchAgents/org.erhai.osk.plist /Library/LaunchAgents/org.erhai.osk.plist
sudo cp -f /tmp/osk_stage/Library/LaunchAgents/org.erhai.touchkeyboard.plist /Library/LaunchAgents/org.erhai.touchkeyboard.plist
sudo chown -R root:wheel /usr/local/libexec/erhai-osk "/Library/Input Methods/ErhaiTouchKeyboard.app" /Library/LaunchAgents/org.erhai.osk.plist /Library/LaunchAgents/org.erhai.touchkeyboard.plist
sudo chmod 0755 /usr/local/libexec/erhai-osk
sudo chmod 0644 /Library/LaunchAgents/org.erhai.osk.plist /Library/LaunchAgents/org.erhai.touchkeyboard.plist
sudo xattr -dr com.apple.quarantine /usr/local/libexec/erhai-osk "/Library/Input Methods/ErhaiTouchKeyboard.app" 2>/dev/null || true
rm -rf /tmp/osk_stage

echo "[3/5] Bootstrapping LaunchAgents in current Aqua session..."
launchctl bootstrap "gui/${UID_NUM}" /Library/LaunchAgents/org.erhai.touchkeyboard.plist
launchctl bootstrap "gui/${UID_NUM}" /Library/LaunchAgents/org.erhai.osk.plist

echo "[4/5] Waiting 2s and probing status..."
sleep 2
ps aux | grep -E "erhai-osk|ErhaiTouchKeyboard" | grep -v grep || true
/usr/local/libexec/erhai-osk --probe || true

echo "[5/5] DONE! 桌面与锁屏共用触控软键盘已启动。"
