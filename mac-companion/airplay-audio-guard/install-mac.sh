#!/usr/bin/env bash
# 安装 ThinkSmart AirPlay 音频守护（当前用户 LaunchAgent，可选）
# 作用：Mac 连接 ThinkSmart 作为 AirPlay 扩展屏时，默认音频输出/输入若被系统切到
#       ThinkSmart 音频设备，立即切回 Mac 内置扬声器/麦克风；其他显示器不干预。
set -euo pipefail

if [ "$(uname -s)" != "Darwin" ]; then
  echo "错误：本脚本仅适用于 macOS。" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LABEL="com.thinksmart.airplay-audio-guard"
APP_DIR="$HOME/Library/Application Support/ThinkSmartAudioGuard"
BIN="$APP_DIR/thinksmart-audio-guard"
SRC="$SCRIPT_DIR/thinksmart-audio-guard.swift"
LOG="$HOME/Library/Logs/thinksmart-audio-guard.log"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

if ! command -v swiftc >/dev/null 2>&1; then
  echo "错误：未找到 swiftc，请先安装 Xcode Command Line Tools：xcode-select --install" >&2
  exit 1
fi

mkdir -p "$APP_DIR" "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
echo "==> 编译 thinksmart-audio-guard..."
swiftc -O "$SRC" -o "$BIN"
chmod 755 "$BIN"
/usr/bin/codesign --force --sign - "$BIN" >/dev/null 2>&1 || true

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>$BIN</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>ProcessType</key>
    <string>Background</string>
    <key>StandardOutPath</key>
    <string>$LOG</string>
    <key>StandardErrorPath</key>
    <string>$LOG</string>
</dict>
</plist>
EOF
chmod 644 "$PLIST"

UID_NUM="$(id -u)"
launchctl bootout "gui/$UID_NUM/$LABEL" >/dev/null 2>&1 || true
launchctl enable "gui/$UID_NUM/$LABEL" >/dev/null 2>&1 || true
if ! launchctl bootstrap "gui/$UID_NUM" "$PLIST"; then
  echo "LaunchAgent 已写入 $PLIST，但当前会话无法立即加载。" >&2
  echo "注销重新登录后会自动启动，或在图形界面终端执行：launchctl bootstrap gui/$(id -u) \"$PLIST\"" >&2
  exit 1
fi

sleep 1
echo "==> 已安装并启动：$LABEL"
echo "    程序：$BIN"
echo "    日志：$LOG"
echo "    临时放行（手动用 ThinkSmart 音箱）：touch ~/.config/thinksmart-audio-guard.allow"
