#!/usr/bin/env bash
# 语音节点的 Asterisk 业务配置（幂等，可反复跑）：拨号计划、RTP、来电脚本、提示音、语音目录权限、WSS 隧道账号。
#
# 由 vps/scripts/node_install.sh 安装时调用，也由 vps/scripts/quick_update.sh 在节点每次更新代码后调用，
# 所以仓库里的拨号计划改了，所有节点下一轮自动更新就跟上，不用再手工补。
#
#   sudo bash /opt/simvoice/vps/scripts/node_asterisk_setup.sh
#
# 只适用于 git 形态的节点（/opt/simvoice 是仓库）。主控和扁平部署的老节点（US2 / HK）不用它。
# 2026-12-02 us3 上线时，下面每一项都是手工补的：缺任何一项，板子能注册但来电转不到 App、App 也拨不出去。
set -euo pipefail

[ "$(id -u)" = "0" ] || { echo "请用 root 运行：sudo bash $0"; exit 2; }
APP_DIR=/opt/simvoice
REPO_VPS="$APP_DIR/vps"
SITE="$REPO_VPS/opt-simvoice/site_config.json"
AST=/etc/asterisk
VOICE_ROOT=/var/lib/simvoice-voice
SOUNDS=/usr/share/asterisk/sounds

log() { printf '[node_asterisk_setup] %s\n' "$*"; }
[ -d "$APP_DIR/.git" ] || { log "$APP_DIR 不是 git 仓库，跳过（扁平部署的节点由 deploy_node.sh 管）"; exit 0; }
[ -f "$SITE" ] || { log "缺少 ${SITE}，跳过"; exit 0; }
id asterisk >/dev/null 2>&1 || { log "没有 asterisk 用户，跳过"; exit 0; }

MASTER="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["api_host"])' "$SITE")"
STUN_PORT="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("stun_port", 3478))' "$SITE")"
[[ "$MASTER" =~ ^[A-Za-z0-9.-]+$ ]] || { log "site_config 里的 api_host 不合法：$MASTER"; exit 2; }

DIALPLAN_CHANGED=0
RTP_CHANGED=0

# 内容不同才写，写成 root:asterisk 640（与 US2 一致）。$1=目标 $2=内容来源文件
put() {
  local target="$1" source="$2"
  if [ ! -f "$target" ] || ! cmp -s "$source" "$target"; then
    install -m 640 -o root -g asterisk "$source" "$target"
    log "已更新 $target"
    return 0
  fi
  return 1
}

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT

# ---- 1. 拨号计划：与主控 / US2 同一份 ----
for f in simvoice-answer.conf simvoice-app-dialplan.conf; do
  put "$AST/$f" "$REPO_VPS/etc-asterisk/$f" && DIALPLAN_CHANGED=1 || true
done
cat > "$TMP/extensions.conf" <<'X'
; 语音节点：来电和去电流程与主控同一份（answer / app-dialplan），设置由 node_sync 从主控同步。
; 由 vps/scripts/node_asterisk_setup.sh 生成，不要手改。
[general]
static=yes
writeprotect=yes

[from-device]
exten => 1002,1,NoOp(SimVoice incoming call to iPhone)
 same => n,ExecIf($[${REGEX("^1[0-9]{3}$" ${CHANNEL(endpoint)})} = 1 & ${REGEX("^[+]?[0-9]{7,15}$" ${CALLERID(name)})} = 1]?Set(CALLERID(num)=${CALLERID(name)}))
 same => n,Gosub(simvoice-incoming,s,1)
 same => n,Hangup()

#include "simvoice-app-dialplan.conf"
#include "simvoice-answer.conf"
X
put "$AST/extensions.conf" "$TMP/extensions.conf" && DIALPLAN_CHANGED=1 || true

# ---- 2. RTP：WebRTC 要 ICE + STUN（STUN 在主控上）----
cat > "$TMP/rtp.conf" <<X
; 由 vps/scripts/node_asterisk_setup.sh 生成，不要手改。
[general]
rtpstart=10000
rtpend=10039
icesupport=yes
stunaddr=$MASTER:$STUN_PORT
strictrtp=yes
X
put "$AST/rtp.conf" "$TMP/rtp.conf" && RTP_CHANGED=1 || true

# ---- 3. 来电脚本：拨号计划写死 /opt/simvoice/voice_agi.py，git 形态用软链指到仓库里的脚本 ----
AGI_TARGET="$REPO_VPS/opt-simvoice/voice_agi.py"
if [ "$(readlink "$APP_DIR/voice_agi.py" 2>/dev/null || true)" != "$AGI_TARGET" ]; then
  ln -sfn "$AGI_TARGET" "$APP_DIR/voice_agi.py"
  log "来电脚本软链 $APP_DIR/voice_agi.py → $AGI_TARGET"
fi
chmod 755 "$AGI_TARGET"

# ---- 4. 提示音：不进 git，从主控 /n/ 下载 ----
for f in simvoice-greeting.wav simvoice-nobodyavail.wav; do
  [ -s "$SOUNDS/$f" ] && continue
  if curl -fsS --max-time 30 -o "$TMP/$f" "https://$MASTER/n/$f" && [ -s "$TMP/$f" ]; then
    install -m 644 "$TMP/$f" "$SOUNDS/$f"
    log "已下载提示音 $f"
  else
    log "警告：提示音 $f 下载失败（https://$MASTER/n/${f}），无人接听时会没有提示音"
  fi
done

# ---- 5. 语音目录：Asterisk 和来电脚本以 asterisk 身份读写（同 US2）；.ssh 等其他内容不动 ----
mkdir -p "$VOICE_ROOT/recordings" "$VOICE_ROOT/trash"
chown asterisk:asterisk "$VOICE_ROOT"; chmod 2770 "$VOICE_ROOT"
for d in recordings trash; do chown -R asterisk:asterisk "$VOICE_ROOT/$d"; chmod 2770 "$VOICE_ROOT/$d"; done
[ -f "$VOICE_ROOT/voice.sqlite3" ] && { chown asterisk:asterisk "$VOICE_ROOT/voice.sqlite3"; chmod 660 "$VOICE_ROOT/voice.sqlite3"; }
[ -f "$VOICE_ROOT/policy.json" ] && { chown root:asterisk "$VOICE_ROOT/policy.json"; chmod 640 "$VOICE_ROOT/policy.json"; }

# ---- 6. WSS 隧道账号：主控用它把 App / 网页的 SIP-over-WSS 转到本机 8088 ----
# 只能做端口转发、只能转到 127.0.0.1:8088，不能登录 shell。公钥从主控 /n/wstunnel.pub 取（公开的公钥）。
if curl -fsS --max-time 20 -o "$TMP/wstunnel.pub" "https://$MASTER/n/wstunnel.pub" \
    && grep -qE '^ssh-ed25519 [A-Za-z0-9+/=]{40,}( |$)' "$TMP/wstunnel.pub"; then
  id wstunnel >/dev/null 2>&1 || useradd --system --home /var/lib/wstunnel --create-home --shell /usr/sbin/nologin wstunnel
  install -d -m 700 -o wstunnel -g wstunnel /var/lib/wstunnel/.ssh
  printf 'restrict,port-forwarding,permitopen="127.0.0.1:8088" %s\n' "$(head -1 "$TMP/wstunnel.pub")" > "$TMP/ak"
  if ! cmp -s "$TMP/ak" /var/lib/wstunnel/.ssh/authorized_keys 2>/dev/null; then
    install -m 600 -o wstunnel -g wstunnel "$TMP/ak" /var/lib/wstunnel/.ssh/authorized_keys
    log "WSS 隧道账号 wstunnel 已授权主控"
  fi
else
  log "警告：取不到主控的隧道公钥（https://$MASTER/n/wstunnel.pub），App 暂时连不到本节点"
fi

# ---- 6.5 不加载老的 chan_sip：Ubuntu 的 Asterisk 20 默认还会加载它，它会抢走 /ws 上的 SIP 连接，
#      App / 网页注册这台节点时一直「Wrong password」（2026-12-07 新香港节点踩到）。----
MODS=/etc/asterisk/modules.conf
if [ -f "$MODS" ] && ! grep -q '^noload => chan_sip.so' "$MODS"; then
  if grep -q '^\[modules\]' "$MODS"; then sed -i '/^\[modules\]/a noload => chan_sip.so' "$MODS"; else printf '[modules]\nautoload=yes\nnoload => chan_sip.so\n' >> "$MODS"; fi
  log "modules.conf 加上 noload => chan_sip.so"
fi
if systemctl is-active --quiet asterisk && asterisk -rx "module show like chan_sip" 2>/dev/null | grep -q '^chan_sip.so'; then
  asterisk -rx "module unload chan_sip.so" >/dev/null 2>&1 && log "已卸载 chan_sip（App / 网页重连后生效）"
fi

# ---- 7. 生效 ----
if systemctl is-active --quiet asterisk; then
  [ $DIALPLAN_CHANGED = 1 ] && asterisk -rx "dialplan reload" >/dev/null && log "拨号计划已重载"
  [ $RTP_CHANGED = 1 ] && asterisk -rx "module reload res_rtp_asterisk.so" >/dev/null && log "RTP 配置已重载"
fi
log "完成"
