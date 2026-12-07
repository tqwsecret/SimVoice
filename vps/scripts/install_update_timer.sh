#!/usr/bin/env bash
# 给一台已在运行 SimVoice 的机器装上「开机自动更新 + 定时自动更新 + 自动重启」（幂等）。
#
# 用法：
#   sudo bash vps/scripts/install_update_timer.sh          # 默认每 10 分钟
#   sudo bash vps/scripts/install_update_timer.sh 30m      # 每 30 分钟（也可 2h / 6h / daily）
#
# 装完之后这台机器就交给主控了：
#   - 开机：simvoice-boot-update 先同步代码，再启动服务（新代码直接生效）
#   - 平时：每 10 分钟同步一次，有变化就重启；有通话只同步不重启
#   - 失败：导入检查/重启失败自动回滚
set -euo pipefail

[ "$(id -u)" = "0" ] || { echo "请用 root 运行：sudo bash $0"; exit 2; }
SRC="$(cd "$(dirname "$0")" && pwd)"
APP_DIR=/opt/simvoice
SRC_DIR=/opt/simvoice-src
REPO=https://github.com/tqwsecret/SimVoice.git

[ -f "$SRC/quick_update.sh" ] || { echo "同目录下找不到 quick_update.sh"; exit 2; }
[ -f "$APP_DIR/server.py" ] || [ -f "$APP_DIR/node_sync.py" ] || [ -f "$APP_DIR/vps/opt-simvoice/node_sync.py" ] || {
  echo "$APP_DIR 下没有 server.py / node_sync.py，这台机器不是 SimVoice 服务机"; exit 2; }

INTERVAL="${1:-10m}"
case "$INTERVAL" in
  daily) CAL='*-*-* 00:00:00' ;;
  *h)    CAL="*-*-* 00/$(echo "${INTERVAL%h}" | tr -dc 0-9):00:00" ;;
  *m)    CAL="*-*-* *:00/$(echo "${INTERVAL%m}" | tr -dc 0-9):00" ;;
  *)     echo "时间格式只认 10m / 30m / 2h / 6h / daily"; exit 2 ;;
esac

# ---- 1. 更新脚本 ----
install -d -m 755 "$APP_DIR/tools"
if [ "$SRC/quick_update.sh" -ef "$APP_DIR/tools/quick_update.sh" ]; then
  # $APP_DIR 本身就是 git 仓库、直接从仓库里运行本脚本时，源和目标是同一个文件：不复制，只确保可执行。
  chmod 755 "$APP_DIR/tools/quick_update.sh"
  echo "$APP_DIR/tools/quick_update.sh 已就位（git 仓库里的同一个文件）"
else
  install -m 755 "$SRC/quick_update.sh" "$APP_DIR/tools/quick_update.sh"
  echo "已安装 $APP_DIR/tools/quick_update.sh"
fi

# ---- 2. 扁平部署才需要 staging 克隆 ----
if [ -d "$APP_DIR/.git" ]; then
  echo "检测到 $APP_DIR 是 git 仓库，更新直接 git pull，跳过 staging 克隆"
else
  if [ ! -d "$SRC_DIR/.git" ]; then
    echo "建立 staging 克隆 $SRC_DIR"
    rm -rf "$SRC_DIR"
    git clone --depth 1 "$REPO" "$SRC_DIR"
  else
    git -C "$SRC_DIR" fetch --depth 1 origin main && git -C "$SRC_DIR" reset --hard origin/main
  fi
fi

# ---- 3. 开机更新（先同步，再启动服务）----
cat > /etc/systemd/system/simvoice-boot-update.service <<'BOOT'
[Unit]
Description=SimVoice boot-time update (sync code before services start)
After=network-online.target
Wants=network-online.target
Before=simvoice.service simvoice-node-sync.service

[Service]
Type=oneshot
# 最多等 3 分钟：网络不通就直接放弃，服务照常启动，不会把机器卡在启动阶段
ExecStart=/bin/bash -c 'timeout 180 /bin/bash /opt/simvoice/tools/quick_update.sh --no-restart'
RemainAfterExit=yes
StandardOutput=journal
StandardError=journal
SyslogIdentifier=simvoice-boot-update

[Install]
WantedBy=multi-user.target
BOOT

# ---- 4. 定时更新 ----
cat > /etc/systemd/system/simvoice-update.service <<'SERVICE'
[Unit]
Description=SimVoice auto-update (pull + restart, with rollback)
After=network-online.target asterisk.service
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/bin/bash /opt/simvoice/tools/quick_update.sh
StandardOutput=journal
StandardError=journal
SyslogIdentifier=simvoice-update
TimeoutStartSec=10min
SERVICE

cat > /etc/systemd/system/simvoice-update.timer <<TIMER
[Unit]
Description=Run SimVoice auto-update ($INTERVAL)

[Timer]
OnBootSec=3min
OnCalendar=$CAL
RandomizedDelaySec=30s
Persistent=true
Unit=simvoice-update.service

[Install]
WantedBy=timers.target
TIMER

# ---- 5. 启用 ----
systemctl daemon-reload
systemctl enable simvoice-boot-update.service >/dev/null
systemctl enable --now simvoice-update.timer >/dev/null

echo
echo "==== 已启用：开机先更新，之后每 $INTERVAL 自动同步 ===="
systemctl is-enabled simvoice-boot-update.service simvoice-update.timer 2>&1
systemctl list-timers simvoice-update.timer --no-pager | head -2
echo
echo "立即跑一次："
systemctl start simvoice-update || true
tail -8 /var/log/simvoice/update.log 2>/dev/null || true
