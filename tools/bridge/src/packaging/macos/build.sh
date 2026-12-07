#!/bin/bash
# 编译 macOS 菜单栏程序，不依赖 Python。输出 tools/bridge/bin/SimVoiceBridge-macos.dmg。
# 需要 Xcode 命令行工具。有 Developer ID 证书时设置 SIGN_IDENTITY，否则用临时签名。
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
BRIDGE="$(cd "$HERE/../.." && pwd)"
ROOT="$(cd "$BRIDGE/../../.." && pwd)"
OUT="$(cd "$BRIDGE/.." && pwd)/bin"
VERSION="1.3.0"
BUNDLE_ID="$(python3 "$ROOT/vps/scripts/configure.py" get bridge.macos_bundle_id)"
SIGN_IDENTITY="${SIGN_IDENTITY:--}"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
APP="$WORK/SimVoice Bridge.app"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources" "$OUT"

# 测速用的服务器列表从统一配置生成
python3 "$ROOT/vps/scripts/configure.py" speed-servers swift > "$WORK/Servers.generated.swift"
for arch in arm64 x86_64; do
    xcrun swiftc -O -swift-version 5 -target "$arch-apple-macos13" -framework IOKit \
        "$HERE/BridgeCore.swift" "$HERE/SpeedTest.swift" "$HERE/AccountSync.swift" "$WORK/Servers.generated.swift" "$HERE/main.swift" -o "$WORK/bridge-$arch"
done
lipo -create "$WORK/bridge-arm64" "$WORK/bridge-x86_64" -output "$APP/Contents/MacOS/SimVoiceBridge"

# App 图标用项目自己的
ICON_SOURCE="$HERE/../synology/icon.png"
SET="$WORK/AppIcon.iconset"
mkdir -p "$SET"
for size in 16 32 128 256; do
    sips -z $size $size "$ICON_SOURCE" --out "$SET/icon_${size}x${size}.png" >/dev/null
    sips -z $((size * 2)) $((size * 2)) "$ICON_SOURCE" --out "$SET/icon_${size}x${size}@2x.png" >/dev/null
done
iconutil -c icns "$SET" -o "$APP/Contents/Resources/AppIcon.icns"

cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>SimVoice Bridge</string>
  <key>CFBundleDisplayName</key><string>SimVoice Bridge</string>
  <key>CFBundleIdentifier</key><string>$BUNDLE_ID</string>
  <key>CFBundleExecutable</key><string>SimVoiceBridge</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>$VERSION</string>
  <key>CFBundleVersion</key><string>$VERSION</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>LSUIElement</key><true/>
  <key>NSHumanReadableCopyright</key><string>SimVoice</string>
</dict></plist>
PLIST
if [ "$SIGN_IDENTITY" = "-" ]; then
    codesign --force --deep --sign - "$APP"
else
    codesign --force --deep --options runtime --timestamp --sign "$SIGN_IDENTITY" "$APP"
fi
codesign --verify --deep --strict "$APP"


STAGE="$WORK/dmg"
mkdir -p "$STAGE"
cp -R "$APP" "$STAGE/"
ln -s /Applications "$STAGE/Applications"
cat > "$STAGE/请先看我 Read Me.txt" <<'README'
SimVoice Bridge：让 USB 连接的板子用这台 Mac 的网络。

安装
1. 把 SimVoice Bridge 拖到 Applications（应用程序）。
2. 打开它。如果系统提示“无法验证开发者”：打开“系统设置 > 隐私与安全性”，
   在页面下方点“仍要打开”。
3. 用 USB 插好板子。菜单栏出现连接线图标，点开能看到连接状态。

使用
- 第一次打开后会自动设为登录时启动，可以在菜单里关闭。
- 连接时默认阻止 Mac 休眠（屏幕照常熄灭），可以在菜单里关闭。
- 退出后板子切回 4G。没流量的卡这时无法联网。
- 板子脚本需要 1.3.21 或更高版本。

SimVoice Bridge lets a USB-connected board use this Mac's network.
Drag it to Applications and open it. If macOS can't verify the developer, go to
System Settings > Privacy & Security and choose Open Anyway. The board needs
script version 1.3.21 or later. Quitting returns the board to 4G.
README
rm -f "$OUT/SimVoiceBridge-macos.dmg"
hdiutil create -quiet -volname "SimVoice Bridge" -srcfolder "$STAGE" -ov -format UDZO "$OUT/SimVoiceBridge-macos.dmg"
if [ "$SIGN_IDENTITY" != "-" ]; then
    codesign --force --timestamp --sign "$SIGN_IDENTITY" "$OUT/SimVoiceBridge-macos.dmg"
fi
cp "$APP/Contents/MacOS/SimVoiceBridge" "$OUT/.SimVoiceBridge-test"
echo "$OUT/SimVoiceBridge-macos.dmg"
