#!/bin/bash
# 整理飞牛应用目录，再用官方 fnpack 打成 .fpk。fnpack 要到飞牛开发者平台下载。
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
BRIDGE="$HERE/../.."
STAGE="$BRIDGE/../bin/fnos-SimVoiceBridge"
rm -rf "$STAGE"; mkdir -p "$STAGE/app"
cp -R "$HERE/cmd" "$HERE/config" "$HERE/manifest" "$STAGE/"
cp "$BRIDGE/simvoice_bridge.py" "$BRIDGE/simvoice_sync.py" "$STAGE/app/"
cp "$HERE/../synology/icon.png" "$STAGE/ICON.PNG"
cp "$HERE/../synology/icon.png" "$STAGE/ICON_256.PNG"
if command -v fnpack >/dev/null; then
    (cd "$BRIDGE/../bin" && fnpack build --directory fnos-SimVoiceBridge)
else
    echo "目录已整理好：$STAGE"
    echo "没有找到 fnpack，所以这里没有生成 .fpk。"
fi
