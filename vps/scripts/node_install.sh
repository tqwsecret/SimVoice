#!/usr/bin/env bash
# SimVoice 节点一键部署（加入现有集群）
#
# 目标：朋友拿一台干净的 Ubuntu 22.04+ / Debian 12+，一条命令跑起来。
#       全程**不出现任何账号/密码/Token**。
#       节点只跑 Asterisk + node_sync.py，端点/分机/凭据全部由主控推。
#
# 用法：
#   # 主控已经生成好带 token 的命令时（推荐，全自动，含注册公钥）
#   curl -fsSL .../vps/scripts/node_install.sh | sudo bash -s -- \
#     --enroll https://<主控域名>/v1/node/enroll --token <token> --name us3
#
#   # 老用法（只部署，最后打印公钥让人手工加）
#   sudo bash vps/scripts/node_install.sh xdnode@voip.example.com us3
#
# 参数 1（必填）：主控的 SSH 地址，node_sync.py 会通过它拉状态/推录音
# 参数 2（可选）：节点名，默认 hostname 或 "node-N"
#
# 跑出来只给朋友看两样东西：
#   1) 节点公钥 → 朋友复制发给你（主控侧）
#   2) 部署状态 → "OK / 成功"
#
# 主控侧收到公钥后：
#   1) 把公钥加到主控 node_sync 账户的 ~/.ssh/authorized_keys
#   2) site_config.json 加 voice_route + web_server 条目
#   3) 跑 configure.py render（或直接编辑 config.local.jsonc）
#   → 节点等 15 秒自动连上来，端点/凭据/策略全部自动同步
#
set -euo pipefail

# ---- 颜色输出 ----
info()    { printf "\033[34m[INFO]\033[0m %s\n" "$*"; }
ok()      { printf "\033[32m[ OK ]\033[0m %s\n" "$*"; }
warn()    { printf "\033[33m[WARN]\033[0m %s\n" "$*"; }
err()     { printf "\033[31m[FAIL]\033[0m %s\n" "$*" >&2; }
die()     { err "$*"; exit 1; }

# ---- 参数 ----
[ "$(id -u)" = "0" ] || die "请用 root 运行：sudo -i 然后再跑此脚本"
MASTER_SSH=""; ENROLL_URL=""; ENROLL_TOKEN=""; NODE_NAME=""; NODE_HOST=""
while [ $# -gt 0 ]; do
  case "$1" in
    --master) MASTER_SSH="${2:-}"; shift 2 ;;
    --enroll) ENROLL_URL="${2:-}"; shift 2 ;;
    --token)  ENROLL_TOKEN="${2:-}"; shift 2 ;;
    --name)   NODE_NAME="${2:-}"; shift 2 ;;
    --host)   NODE_HOST="${2:-}"; shift 2 ;;
    -*) die "未知参数：$1" ;;
    *) if [ -z "$MASTER_SSH" ]; then MASTER_SSH="$1"; else NODE_NAME="${NODE_NAME:-$1}"; fi; shift ;;
  esac
done
# 只给 --enroll 时，主控 SSH 地址从注册地址里取（默认 xdnode@）
if [ -z "$MASTER_SSH" ] && [ -n "$ENROLL_URL" ]; then
  _h="${ENROLL_URL#*://}"; _h="${_h%%/*}"
  MASTER_SSH="xdnode@$_h"
fi
[ -n "$MASTER_SSH" ] || {
  echo "用法：$0 --enroll https://<主控域名>/v1/node/enroll --token <token> [--name 节点名]"
  echo "  或：$0 <主控SSH地址> [节点名]"
  exit 2
}
NODE_NAME="${NODE_NAME:-$(hostname)-node}"
# 节点域名：App / 板子用它连本节点，必须已解析到本机公网 IP。默认「节点名.主控的上级域名」，
# 例如 --name us3 + 主控 user.simvoice.top → us3.simvoice.top；不同时用 --host 指定。
_master_host="${MASTER_SSH#*@}"
NODE_HOST="${NODE_HOST:-$NODE_NAME.${_master_host#*.}}"
[[ "$NODE_HOST" =~ ^[A-Za-z0-9.-]+$ ]] || die "节点域名不合法：$NODE_HOST"

. /etc/os-release
# 只按主版本号判断「足够新」，这样 22.04/24.04/26.04 以及以后的新 LTS 都能直接跑。
_os_major="${VERSION_ID%%.*}"
case "$_os_major" in ''|*[!0-9]*) _os_major=0 ;; esac
VERSION_OK=no
case "$ID" in
  ubuntu) if [ "$_os_major" -ge 22 ]; then VERSION_OK=yes; fi ;;
  debian) if [ "$_os_major" -ge 12 ]; then VERSION_OK=yes; fi ;;
esac
[ "$VERSION_OK" = "yes" ] || die "需要 Ubuntu 22.04+ 或 Debian 12+；当前是 ${PRETTY_NAME:-$ID $VERSION_ID}"

PUBLIC_IP="$(curl -4 -sS https://api.ipify.org || curl -4 -sS https://ifconfig.me || true)"

info "=== SimVoice 节点部署 ==="
info "主控 SSH   : $MASTER_SSH"
info "节点名     : $NODE_NAME"
info "节点域名   : ${NODE_HOST}（须已解析到本机公网 IP）"
info "公网 IP    : ${PUBLIC_IP:-未知（节点也能工作，SDP 可能走 NAT）}"
info "仓库       : https://github.com/tqwsecret/SimVoice"
info "全程不生成任何账号/密码/Token，凭据全部由主控侧下发"
echo

# ---- 固定路径 ----
APP_DIR=/opt/simvoice
OPT_SIMVOICE="$APP_DIR/vps/opt-simvoice"
NODE_KEY=/etc/simvoice-node/id_ed25519
NODE_ROOT=/var/lib/simvoice-voice
ASTERISK_CONF=/etc/asterisk
# 集群统一用 5080（site_config.py 默认值，us2/hk1 也都是 5080），节点必须一致。
SIP_PORT=5080

# ---- 1. 装依赖 ----
info "[1/7] 安装 Asterisk + 防火墙"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
# pjsip 模块随 asterisk-modules 包提供（没有单独的 asterisk-pjsip 包）。
apt-get install -y -qq \
  asterisk asterisk-modules \
  python3 python3-pip python3-venv \
  curl git ufw sqlite3 procps iproute2 openssh-server \
  >/dev/null

# 防火墙：只在这台机器已经启用 ufw 时追加放行，不主动 enable，免得锁死 SSH 或影响机器上的其它服务。
if ufw status 2>/dev/null | grep -q 'Status: active'; then
  for port in "$SIP_PORT"/udp 10000:10039/udp; do
    ufw allow "$port" >/dev/null 2>&1 || true
  done
  ok "依赖装完，已在现有 ufw 上放行 SIP/RTP"
else
  warn "未启用 ufw，跳过防火墙修改；请确认云安全组放行 ${SIP_PORT}/udp 和 10000-10039/udp"
fi

# ---- 2. 拉仓库 ----
info "[2/7] 下载 SimVoice"
if [ -d "$APP_DIR/.git" ]; then
  git -C "$APP_DIR" pull -q
else
  rm -rf "$APP_DIR"
  git clone --depth 1 https://github.com/tqwsecret/SimVoice.git "$APP_DIR"
fi
ok "仓库已就位 ($APP_DIR)"

# ---- 3. 运行用户 + venv ----
info "[3/7] 准备运行环境"
id simvoice >/dev/null 2>&1 || useradd --system --home "$NODE_ROOT" --shell /usr/sbin/nologin simvoice
mkdir -p "$NODE_ROOT" /run/simvoice /var/log/simvoice
chown -R simvoice:simvoice "$NODE_ROOT"

python3 -m venv /opt/simvoice-venv
/opt/simvoice-venv/bin/pip install -q --upgrade pip
ok "Python venv 就绪"

# ---- 4. 节点 SSH key（只打印公钥，私钥留在机器上）----
info "[4/7] 生成节点 SSH 密钥（用于 node_sync.py ↔ 主控）"
mkdir -p "$(dirname "$NODE_KEY")"
chmod 700 "$(dirname "$NODE_KEY")"
if [ ! -f "$NODE_KEY" ]; then
  ssh-keygen -t ed25519 -N "" -C "$NODE_NAME" -f "$NODE_KEY" -q
  ok "SSH 密钥已生成（之前不存在，这是首次）"
else
  ok "SSH 密钥已存在，复用"
fi
# 私钥必须归 simvoice（服务以 simvoice 身份跑），否则 ssh 读不到私钥，会一直
# "Permission denied" 却不在主控 auth.log 里留下可辨认的记录。
chown -R simvoice:simvoice "$(dirname "$NODE_KEY")"
chmod 700 "$(dirname "$NODE_KEY")"
chmod 600 "$NODE_KEY"
chmod 644 "$NODE_KEY.pub"
PUB_KEY="$(cat "$NODE_KEY.pub")"

# ---- 4.5 自动注册：把公钥交给主控，无需人工复制 ----
ENROLLED=0
if [ -n "$ENROLL_URL" ] && [ -n "$ENROLL_TOKEN" ]; then
  info "自动注册到主控（${ENROLL_URL}）"
  # 一并报上节点域名和本机 SSH 主机公钥：主控据此自动建 WSS 隧道（主机公钥直接钉住，不做首次信任）。
  HOST_KEY="$(cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub 2>/dev/null || true)"
  PAYLOAD="$(python3 - "$ENROLL_TOKEN" "$PUB_KEY" "$NODE_NAME" "$NODE_HOST" "$HOST_KEY" <<'PY'
import json, sys
print(json.dumps({'token': sys.argv[1], 'key': sys.argv[2], 'name': sys.argv[3],
                  'host': sys.argv[4], 'host_key': sys.argv[5]}))
PY
)"
  if RESP="$(curl -fsS --max-time 25 -X POST "$ENROLL_URL" \
        -H 'Content-Type: application/json' --data "$PAYLOAD" 2>&1)"; then
    if printf '%s' "$RESP" | grep -q '"ok": *true'; then
      ENROLLED=1
      ok "已自动注册到主控，主控侧无需任何操作"
      printf '%s' "$RESP" | grep -q '"web": *true' \
        && ok "主控已自动配好 App / 网页到本节点的 WSS 通道（/ws-${NODE_NAME}）" \
        || warn "主控没能配 WSS 通道：$(printf '%s' "$RESP" | sed -n 's/.*"web_error": *"\([^"]*\)".*/\1/p')"
    else
      warn "主控返回：$RESP"
    fi
  else
    warn "自动注册失败：$RESP"
  fi
fi

# ---- 5. site_config.json（节点自己的最小配置）----
info "[5/7] 生成 site_config.json"
MASTER_HOST="${MASTER_SSH#*@}"   # xdnode@voip.example.com → voip.example.com
cat > "$OPT_SIMVOICE/site_config.json" <<JSON
{
  "api_host": "$MASTER_HOST",
  "voice_routes": {
    "us1": "$MASTER_HOST",
    "$NODE_NAME": "${PUBLIC_IP:-$MASTER_HOST}"
  },
  "web_servers": [
    {"host": "${PUBLIC_IP:-$MASTER_HOST}", "ws_path": "/ws"}
  ],
  "retired_voice_hosts": [],
  "privacy_email": "privacy@$MASTER_HOST",
  "apns_topic": "node.$NODE_NAME",
  "node_sync_ssh": "$MASTER_SSH",
  "nginx_extension_conf": "",
  "sip_port": $SIP_PORT,
  "stun_port": 3478
}
JSON
chown simvoice:simvoice "$OPT_SIMVOICE/site_config.json"
ok "site_config.json 已写好，node_sync_ssh=$MASTER_SSH"

# ---- 6. Asterisk 最小基础配置 ----
info "[6/7] 生成 Asterisk 基础配置（端点由主控推）"
EXT_IP="${PUBLIC_IP:-$MASTER_HOST}"
cat > "$ASTERISK_CONF/pjsip.conf" <<EOF
; SimVoice 节点基础配置 —— 端点部分由 node_sync.py 从主控同步
[global]
type=global
user_agent=SimVoice-Node-$NODE_NAME

[transport-simvoice-udp]
type=transport
protocol=udp
bind=0.0.0.0:$SIP_PORT
external_signaling_address=$EXT_IP
external_media_address=$EXT_IP
local_net=127.0.0.1/32

[transport-simvoice-ws]
type=transport
protocol=ws
bind=0.0.0.0:8088
external_signaling_address=$EXT_IP
external_media_address=$EXT_IP
local_net=127.0.0.1/32

; 节点的端点配置由 node_sync.py 动态写入 simvoice-node-endpoints.conf
#include "simvoice-node-endpoints.conf"
EOF

# 拨号计划 / extensions.conf / rtp.conf / 来电脚本 / 提示音 / 语音目录权限 / WSS 隧道账号
# 统一由 vps/scripts/node_asterisk_setup.sh 负责（见第 7 步之后），自动更新时也会再跑一遍。

cat > "$ASTERISK_CONF/http.conf" <<'EOF'
[general]
enabled=yes
bindaddr=127.0.0.1
bindport=8088
prefix=
EOF

# 让 Asterisk 能读
mkdir -p /run/asterisk /var/lib/asterisk/sounds 2>/dev/null || true
chown -R asterisk:asterisk "$ASTERISK_CONF" 2>/dev/null || \
  chown -R debian-asterisk:debian-asterisk "$ASTERISK_CONF" 2>/dev/null || true
# 创建空的 endpoints.conf（node_sync.py 启动时会覆盖）；已有内容（重跑安装）不清空
[ -s "$ASTERISK_CONF/simvoice-node-endpoints.conf" ] || : > "$ASTERISK_CONF/simvoice-node-endpoints.conf"
chown root:asterisk "$ASTERISK_CONF/simvoice-node-endpoints.conf" 2>/dev/null || true
chmod 640 "$ASTERISK_CONF/simvoice-node-endpoints.conf"
ok "Asterisk 基础配置已生成（pjsip 端点由主控推）"

# ---- 7. systemd：Asterisk + node_sync + 自动更新 ----
info "[7/7] 注册 systemd 服务并启动"

# simvoice-node-sync
cat > /etc/systemd/system/simvoice-node-sync.service <<EOF
[Unit]
Description=SimVoice Node Sync (pull settings from master, push recordings)
After=network-online.target asterisk.service
Wants=network-online.target

[Service]
# 以 root 运行（与 US2 / HK 一致）：要写 /etc/asterisk/simvoice-node-endpoints.conf 并执行 asterisk -rx 重载。
# 用 simvoice 用户跑会一直 PermissionError，端点写不进去，板子注册时永远 401（2026-12-02 us3 踩过）。
WorkingDirectory=$OPT_SIMVOICE
Environment=SIMVOICE_SITE_CONFIG=$OPT_SIMVOICE/site_config.json
ExecStart=/opt/simvoice-venv/bin/python3 -u node_sync.py
Restart=on-failure
RestartSec=10
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

# 自动更新/自动重启：直接复用 install_update_timer.sh，
# 保证节点和主控用的是同一份逻辑（开机先更新 + 每 10 分钟同步）。
# 本地仓库还是旧版、没有这两个脚本时，从主控站点补下载（不依赖 GitHub 是否已推送）。
systemctl daemon-reload
systemctl enable asterisk >/dev/null
# apt 安装时 Asterisk 已用默认配置启动过；上面刚写了新 pjsip.conf，必须重启才会绑定 ${SIP_PORT}。
# 新装机没有通话，直接重启；万一已有通话则只重载，不打断通话。
_calls="$(asterisk -rx 'core show channels count' 2>/dev/null | awk '/active call/{print $1}' || true)"
if [ "${_calls:-0}" -gt 0 ] 2>/dev/null; then
  asterisk -rx 'pjsip reload' >/dev/null 2>&1 || true
else
  systemctl restart asterisk
fi
systemctl enable --now simvoice-node-sync >/dev/null
# 业务配置（拨号计划、来电脚本、提示音、WSS 隧道账号等），重跑安装也安全。
if [ -f "$APP_DIR/vps/scripts/node_asterisk_setup.sh" ]; then
  bash "$APP_DIR/vps/scripts/node_asterisk_setup.sh" && ok "拨号计划 / 来电脚本 / 隧道账号已配置" \
    || warn "node_asterisk_setup.sh 出错，稍后可重跑：sudo bash $APP_DIR/vps/scripts/node_asterisk_setup.sh"
else
  warn "缺少 vps/scripts/node_asterisk_setup.sh（仓库太旧？），来电和 App 通道未配置"
fi
# 自动更新脚本以主控站点发布的版本为准（我们修好主控上的副本即可生效），没有再退回本地仓库的版本。
if [ -n "$ENROLL_URL" ]; then
  _base="https://$(printf '%s' "$ENROLL_URL" | sed -E 's#^https?://([^/]+).*#\1#')/n"
  mkdir -p "$APP_DIR/tools"
  for f in install_update_timer.sh quick_update.sh; do
    if curl -fsS --max-time 20 -o "$APP_DIR/tools/$f.tmp" "$_base/$f" 2>/dev/null; then
      mv "$APP_DIR/tools/$f.tmp" "$APP_DIR/tools/$f"
      chmod 755 "$APP_DIR/tools/$f"
    else
      rm -f "$APP_DIR/tools/$f.tmp"
    fi
  done
fi
_timer="$APP_DIR/tools/install_update_timer.sh"
[ -f "$_timer" ] || _timer="$APP_DIR/vps/scripts/install_update_timer.sh"
if [ -f "$_timer" ]; then
  bash "$_timer" 10m >/dev/null 2>&1 \
    && ok "自动更新已启用（开机先更新 + 每 10 分钟同步主控）" \
    || warn "自动更新安装失败，稍后可重跑 sudo bash $_timer 10m"
else
  warn "缺少 install_update_timer.sh，自动更新跳过"
fi
sleep 3

# ---- 自检 ----
echo
info "=== 自检 ==="
for svc in asterisk simvoice-node-sync; do
  if systemctl is-active --quiet "$svc"; then
    ok "systemd $svc active"
  else
    warn "systemd $svc 不活跃（等主控授权后会自动重试）"
    systemctl status "$svc" --no-pager -l | head -5 || true
  fi
done
ss -lunp 2>/dev/null | grep -q ":$SIP_PORT" && ok "SIP $SIP_PORT/udp 监听" || warn "SIP $SIP_PORT/udp 没监听"
grep -q "^rtpstart=10000" "$ASTERISK_CONF/rtp.conf" 2>/dev/null && ok "RTP 端口范围已配置（10000-10039/udp）" || warn "RTP 配置缺失"
[ -f "$NODE_KEY.pub" ] && ok "节点 SSH 公钥已就绪" || warn "公钥文件不存在"

# ---- 最终输出 ----
TIMER_STATE="$(systemctl is-enabled simvoice-update.timer 2>/dev/null || true)"
BOOT_STATE="$(systemctl is-enabled simvoice-boot-update.service 2>/dev/null || true)"
[ -n "$TIMER_STATE" ] || TIMER_STATE="未安装"
[ -n "$BOOT_STATE" ] || BOOT_STATE="未安装"
if [ "$ENROLLED" = "1" ]; then
cat <<EOF

======================================================================
  SimVoice 节点部署完成，已自动注册到主控
======================================================================

节点名     : $NODE_NAME
公网 IP    : ${PUBLIC_IP:-未检测到（可能走 NAT）}
主控       : $MASTER_SSH

系统状态
  Asterisk        : $(systemctl is-active asterisk)
  node_sync       : $(systemctl is-active simvoice-node-sync)
  自动更新 timer  : $TIMER_STATE
  开机自动更新    : $BOOT_STATE

不需要做任何事：主控已经把公钥加好，15 秒内节点自动连上，
端点 / 凭据 / 策略全部由主控下发；以后主控改代码，这台机器会自动更新并重启。

======================================================================
EOF
else
cat <<EOF

======================================================================
  SimVoice 节点部署完成（未自动注册）
======================================================================

节点名     : $NODE_NAME
公网 IP    : ${PUBLIC_IP:-未检测到（可能走 NAT）}
主控       : $MASTER_SSH

系统状态
  Asterisk        : $(systemctl is-active asterisk)
  node_sync       : $(systemctl is-active simvoice-node-sync)
  自动更新 timer  : $TIMER_STATE
  开机自动更新    : $BOOT_STATE

------ 把下面这行公钥发给主控 ------
$PUB_KEY
------------------------------------

（想免掉这一步：在主控上跑 sudo bash vps/scripts/enroll_node.sh <主控域名> $NODE_NAME
  会直接给出带一次性 token 的一条命令，对方重跑即可自动注册。）

======================================================================
EOF
fi
exit 0
