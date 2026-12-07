#!/bin/bash
# Linux 版中转安装（systemd）。先在电脑上编译：bash tools/relay/build.sh → build/relay/simvoice-relay-linux-amd64，
# 拷到服务器后：sudo bash install_linux.sh ./simvoice-relay-linux-amd64
# 然后登录一次：sudo /usr/local/bin/simvoice-relay --login --server https://主控域名 --email 邮箱
# 防火墙要放行的端口和 Windows 版一样（见 README「中转」一节）。
set -euo pipefail
BIN=${1:?用法：sudo bash install_linux.sh 编译好的程序路径}
install -m 755 "$BIN" /usr/local/bin/simvoice-relay
install -d -m 755 /var/lib/simvoice-relay
cat > /etc/systemd/system/simvoice-relay.service <<'UNIT'
[Unit]
Description=SimVoice relay
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/local/bin/simvoice-relay --background
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now simvoice-relay
echo "已安装并启动。还没登录的话运行：sudo /usr/local/bin/simvoice-relay --login --server https://主控域名 --email 邮箱"
echo "状态：cat /var/lib/simvoice-relay/status.json；日志：/var/lib/simvoice-relay/relay.log"
