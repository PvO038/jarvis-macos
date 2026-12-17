#!/bin/bash
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
APP="$HERE/build/Jarvis.app"
BIN="$APP/Contents/MacOS/Jarvis"

mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources/backend"
swiftc \
  -swift-version 5 \
  -O \
  -framework SwiftUI \
  -framework AppKit \
  -framework AVFoundation \
  -framework Carbon \
  -framework Combine \
  -framework ServiceManagement \
  -o "$BIN" \
  "$HERE/main.swift"
cp "$HERE/Info.plist" "$APP/Contents/Info.plist"
cp "$HERE/../daemon.py" "$APP/Contents/Resources/backend/daemon.py"
cp "$HERE/../service.py" "$APP/Contents/Resources/backend/service.py"
cp "$HERE/../fastpath.py" "$APP/Contents/Resources/backend/fastpath.py"
cp "$HERE/../AGENTS.md" "$APP/Contents/Resources/backend/AGENTS.md"
cp "$HERE/../jarvis-tools.patch.yml" "$APP/Contents/Resources/backend/jarvis-tools.patch.yml"
cp "$HERE/../wakeword.py" "$APP/Contents/Resources/backend/wakeword.py"
SIGN_IDENTITY="${JARVIS_CODESIGN_IDENTITY:--}"
codesign --force --deep --sign "$SIGN_IDENTITY" "$APP" >/dev/null
codesign --verify --deep --strict "$APP"
echo "$APP"
