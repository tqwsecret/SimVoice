#!/bin/bash
# 飞牛 fnOS 和其他 Linux：装成系统服务，开机自动运行。要用 root 运行。
# 用法：sudo bash install_linux.sh          安装
#       sudo bash install_linux.sh remove   卸载
set -euo pipefail
[ "$(id -u)" = "0" ] || { echo "请用 root 或 sudo 运行"; exit 1; }
FOLDER="/opt/simvoice-bridge"
UNIT="/etc/systemd/system/simvoice-bridge.service"
SOURCE="$(cd "$(dirname "$0")/.." && pwd)/simvoice_bridge.py"

systemctl disable --now simvoice-bridge 2>/dev/null || true
if [ "${1:-}" = "remove" ]; then
    rm -f "$UNIT"
    rm -rf "$FOLDER"
    systemctl daemon-reload
    echo "已卸载"
    exit 0
fi

command -v python3 >/dev/null || { echo "没有 python3，请先安装"; exit 1; }
modprobe cdc_acm 2>/dev/null || true
mkdir -p "$FOLDER"
cp "$SOURCE" "$FOLDER/simvoice_bridge.py"
cp "$(dirname "$SOURCE")/simvoice_sync.py" "$FOLDER/simvoice_sync.py"
cat > "$UNIT" <<UNIT
[Unit]
Description=SimVoice USB bridge
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=$(command -v python3) $FOLDER/simvoice_bridge.py
Restart=always
RestartSec=5
NoNewPrivileges=true
ProtectHome=true
ProtectSystem=strict
PrivateTmp=true

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now simvoice-bridge
sleep 2
ls /dev/ttyACM* >/dev/null 2>&1 || echo "提醒：还没看到 /dev/ttyACM 串口。请确认板子已插好。"
echo "已安装并启动。查看日志：journalctl -u simvoice-bridge -f"
