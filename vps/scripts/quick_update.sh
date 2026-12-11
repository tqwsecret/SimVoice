#!/usr/bin/env bash
# SimVoice 自动更新脚本（主控 / 节点通用）
#
# 两种部署形态都支持：
#   A) git 形态：/opt/simvoice 本身就是 git 仓库（controller_install.sh / node_install.sh 装出来的）
#   B) 扁平形态：/opt/simvoice 只有 .py/.sh，没有 .git（历史手工部署的主控 US1、节点 US2/HK）
#      扁平形态用一个独立的 staging 克隆 /opt/simvoice-src 拉代码，再把差异文件带备份地覆盖过去，
#      导入检查通过才重启，失败自动回滚。
#
# 安全约束：
#   - 有通话只拉代码不重启（Exit 42，timer 下次再试）
#   - git 形态只用 --ff-only，本地被改过就放弃
#   - 任何一步失败都不留半套代码：先备份，导入失败/重启失败都回滚
#   - 不覆盖 site_config.json（每台机器自己生成的，且不在仓库里）
#
set -euo pipefail

APP_DIR=/opt/simvoice
SRC_DIR=/opt/simvoice-src
REPO=https://github.com/tqwsecret/SimVoice.git
STAGE=vps/opt-simvoice
UPDATE_LOG=/var/log/simvoice/update.log
ENV_FILE=/etc/simvoice.env
mkdir -p "$(dirname "$UPDATE_LOG")" 2>/dev/null || true

log() {
  local ts
  ts="$(date '+%Y-%m-%d %H:%M:%S')"
  echo "[$ts] $*" | tee -a "$UPDATE_LOG"
}

# ---- 0. 角色判断 ----
IS_CONTROLLER=0
IS_NODE=0
[ -f /etc/systemd/system/simvoice.service ] && IS_CONTROLLER=1
[ -f /etc/systemd/system/simvoice-node-sync.service ] && IS_NODE=1
if [ $IS_CONTROLLER = 0 ] && [ $IS_NODE = 0 ]; then
  log "未检测到 simvoice.service 或 simvoice-node-sync.service，本机不是 SimVoice 服务机"
  exit 1
fi
ROLE=$([ $IS_CONTROLLER = 1 ] && echo controller || echo node)
GIT_MODE=$([ -d "$APP_DIR/.git" ] && echo 1 || echo 0)
# 纯节点（扁平部署）只同步这三个文件：节点上的 voice_storage 等模块和主控版本不同，
# 整体覆盖会混搭（节点上的 voice_storage 等和主控版本不同）。
NODE_ONLY=0
[ $IS_CONTROLLER = 0 ] && [ $IS_NODE = 1 ] && NODE_ONLY=1
# --no-restart：开机时由 simvoice-boot-update.service 调用，只同步代码不重启，
# 同步完 systemd 再启动服务，新代码自然生效。
MODE=normal
[ "${1:-}" = "--no-restart" ] && MODE=boot
log "角色=$ROLE 部署形态=$([ $GIT_MODE = 1 ] && echo git || echo flat) 模式=$MODE 启动"

# ---- 1. 通话保护 ----
calls=0
if command -v asterisk >/dev/null 2>&1 && systemctl is-active --quiet asterisk; then
  calls="$(asterisk -rx "core show channels count" 2>/dev/null | awk '/active call/{print $1}')" || true
  calls="${calls:-0}"
fi
PULL_ONLY=0
if [ "$calls" != "0" ] && [ "$MODE" = "normal" ]; then PULL_ONLY=1; fi
log "当前通话数=$calls$([ $PULL_ONLY = 1 ] && echo '（只拉代码，不重启）')"

# ---- 2. 取代码 ----
CHANGED=()
if [ $GIT_MODE = 1 ]; then
  cd "$APP_DIR"
  OLD_HEAD="$(git rev-parse HEAD 2>/dev/null || echo none)"
  log "当前 HEAD=$OLD_HEAD"
  if ! git pull --ff-only 2>&1 | tee -a "$UPDATE_LOG"; then
    log "git pull 失败（仓库被手工改过或网络问题），放弃本次更新"
    exit 2
  fi
  NEW_HEAD="$(git rev-parse HEAD)"
  # 定时器跑的是运行副本 vps/scripts/quick_update.sh（不在仓库里，仓库里的在 vps/scripts/）。
  # 每次拉完代码按需刷新：先写临时文件再改名，正在运行的这个旧进程读的是旧文件，不受影响。
  if [ -f "$APP_DIR/vps/scripts/quick_update.sh" ] && ! cmp -s "$APP_DIR/vps/scripts/quick_update.sh" "$APP_DIR/tools/quick_update.sh"; then
    install -d -m 755 "$APP_DIR/tools"
    cp "$APP_DIR/vps/scripts/quick_update.sh" "$APP_DIR/tools/.quick_update.sh.new" \
      && chmod 755 "$APP_DIR/tools/.quick_update.sh.new" \
      && mv -f "$APP_DIR/tools/.quick_update.sh.new" "$APP_DIR/tools/quick_update.sh" \
      && log "已刷新运行副本 vps/scripts/quick_update.sh"
  fi
  if [ "$OLD_HEAD" = "$NEW_HEAD" ]; then
    log "代码已是最新（${NEW_HEAD}）"
    exit 0
  fi
  log "代码已更新: $OLD_HEAD → $NEW_HEAD"
  # git 形态不需要逐文件覆盖，pull 已经完成
else
  # 扁平形态：staging 克隆 + 逐文件比对
  if [ ! -d "$SRC_DIR/.git" ]; then
    log "建立 staging 克隆 $SRC_DIR"
    rm -rf "$SRC_DIR"
    git clone --depth 1 "$REPO" "$SRC_DIR" 2>&1 | tail -2 | tee -a "$UPDATE_LOG"
  else
    git -C "$SRC_DIR" fetch --depth 1 origin main 2>&1 | tail -2 | tee -a "$UPDATE_LOG"
    git -C "$SRC_DIR" reset --hard origin/main 2>&1 | tail -1 | tee -a "$UPDATE_LOG"
  fi
  NEW_HEAD="$(git -C "$SRC_DIR" rev-parse --short HEAD)"
  # 运行副本 tools/quick_update.sh 也按需刷新（下次运行生效）。
  if [ -f "$SRC_DIR/vps/scripts/quick_update.sh" ] && ! cmp -s "$SRC_DIR/vps/scripts/quick_update.sh" "$APP_DIR/tools/quick_update.sh"; then
    install -d -m 755 "$APP_DIR/tools"
    cp "$SRC_DIR/vps/scripts/quick_update.sh" "$APP_DIR/tools/.quick_update.sh.new" \
      && chmod 755 "$APP_DIR/tools/.quick_update.sh.new" \
      && mv -f "$APP_DIR/tools/.quick_update.sh.new" "$APP_DIR/tools/quick_update.sh" \
      && log "已刷新运行副本 tools/quick_update.sh"
  fi
  log "staging 已对齐 origin/main=$NEW_HEAD"

  for f in "$SRC_DIR/$STAGE"/*.py "$SRC_DIR/$STAGE"/*.sh; do
    [ -e "$f" ] || continue
    name="$(basename "$f")"
    case "$name" in
      test_*) continue ;;   # 测试文件不装；site_config.py 是代码（本机配置在 site_config.json，不在仓库里）
    esac
    if [ $NODE_ONLY = 1 ]; then
      case "$name" in
        node_sync.py|voice_agi.py|quiet.py) ;;
        *) continue ;;   # 节点只动这三个，其余模块版本与主控不同
      esac
    fi
    if [ ! -e "$APP_DIR/$name" ] || ! cmp -s "$f" "$APP_DIR/$name"; then
      CHANGED+=("$name")
    fi
  done

  if [ ${#CHANGED[@]} -eq 0 ]; then
    log "本地文件已与 $NEW_HEAD 一致，无需更新"
    exit 0
  fi
  log "有 ${#CHANGED[@]} 个文件需要更新: ${CHANGED[*]}"
fi

if [ $PULL_ONLY = 1 ]; then
  log "有通话，代码已就位但不重启；通话结束后会由下次 timer 完成"
  exit 42
fi

# ---- 3. 扁平形态：备份 + 安装 ----
TS="$(date +%Y%m%d-%H%M%S)"
BK="/root/simvoice-before-auto-$TS"
rollback_files() {
  [ -f "$BK/.exists" ] || { log "备份清单缺失，停止回滚，请人工检查 $BK"; return 1; }
  log "回滚到 $BK"
  for f in "${CHANGED[@]}"; do
    if grep -qxF "$f" "$BK/.exists"; then
      cp -p "$BK/$f" "$APP_DIR/$f"
    else
      rm -f "$APP_DIR/$f"
    fi
  done
}

if [ $GIT_MODE = 0 ]; then
  mkdir -p "$BK"
  : > "$BK/.exists"
  for f in "${CHANGED[@]}"; do
    if [ -e "$APP_DIR/$f" ]; then
      echo "$f" >> "$BK/.exists"
      cp -p "$APP_DIR/$f" "$BK/"
    fi
  done
  ref=server.py
  [ -e "$APP_DIR/$ref" ] || ref=node_sync.py
  for f in "${CHANGED[@]}"; do
    src_f="$SRC_DIR/$STAGE/$f"
    if [ -e "$APP_DIR/$f" ]; then
      install -o "$(stat -c %U "$APP_DIR/$f")" -g "$(stat -c %G "$APP_DIR/$f")" \
              -m "$(stat -c %a "$APP_DIR/$f")" "$src_f" "$APP_DIR/$f"
    else
      install -o "$(stat -c %U "$APP_DIR/$ref")" -g "$(stat -c %G "$APP_DIR/$ref")" \
              -m 644 "$src_f" "$APP_DIR/$f"
    fi
  done
  log "文件已就位，备份在 $BK"

  # 导入检查：只查 .py，语法/依赖问题在重启前就拦住
  mods=()
  for f in "${CHANGED[@]}"; do
    case "$f" in *.py) mods+=("${f%.py}") ;; esac
  done
  if [ ${#mods[@]} -gt 0 ]; then
    if ! (cd "$APP_DIR" && python3 -c "
import importlib, sys
for m in sys.argv[1:]:
    importlib.import_module(m)
" "${mods[@]}" 2>&1 | tail -5 | tee -a "$UPDATE_LOG"); then
      log "导入检查失败，回滚且不重启"
      rollback_files
      exit 3
    fi
    log "导入检查通过: ${mods[*]}"
  fi
fi

# ---- 4. 重启 ----
if [ "$MODE" = "boot" ]; then
  log "开机模式：代码已同步，不重启（systemd 随后启动服务即加载新代码）"
  exit 0
fi

restart_ok=1
if [ $IS_CONTROLLER = 1 ]; then
  log "重启 simvoice.service"
  systemctl restart simvoice || restart_ok=0
  sleep 2
  systemctl is-active --quiet simvoice || restart_ok=0
  if [ $restart_ok = 0 ]; then
    log "simvoice 重启失败"
    journalctl -u simvoice --since '-30 sec' --no-pager -p err 2>&1 | tail -15 | tee -a "$UPDATE_LOG"
  else
    log "simvoice active"
    systemctl is-active --quiet nginx && { systemctl reload nginx 2>&1 | tee -a "$UPDATE_LOG" || true; }
  fi
  # 节点注册服务是单独的进程：不重启就一直跑旧代码（它不碰通话，随时可以重启）
  if systemctl is-enabled --quiet simvoice-enroll 2>/dev/null; then
    systemctl restart simvoice-enroll && log "simvoice-enroll 已重启" || log "simvoice-enroll 重启失败（不影响主服务）"
  fi
fi

if [ $IS_NODE = 1 ]; then
  log "重启 simvoice-node-sync.service"
  systemctl restart simvoice-node-sync || restart_ok=0
  sleep 2
  systemctl is-active --quiet simvoice-node-sync || restart_ok=0
  if [ $restart_ok = 0 ]; then
    log "simvoice-node-sync 重启失败"
    journalctl -u simvoice-node-sync --since '-30 sec' --no-pager -p err 2>&1 | tail -15 | tee -a "$UPDATE_LOG"
  else
    log "simvoice-node-sync active"
  fi
fi

if [ $restart_ok = 0 ]; then
  if [ $GIT_MODE = 0 ]; then
    rollback_files
    log "已回滚代码，请人工确认服务状态（旧进程已停止，需要手工 systemctl start）"
  else
    log "git 形态无法逐文件回滚，请用 git reset --hard 退回到 $OLD_HEAD 后重启"
  fi
  exit 4
fi

# ---- 4.5 git 形态的节点：同步拨号计划 / 来电脚本 / 提示音 / 隧道账号（幂等，内容没变就什么都不动）----
if [ $NODE_ONLY = 1 ] && [ $GIT_MODE = 1 ] && [ -f "$APP_DIR/vps/scripts/node_asterisk_setup.sh" ]; then
  bash "$APP_DIR/vps/scripts/node_asterisk_setup.sh" 2>&1 | tee -a "$UPDATE_LOG" || log "node_asterisk_setup.sh 出错（不影响本次更新）"
fi

# ---- 5. Asterisk 配置热重载 ----
if systemctl is-active --quiet asterisk; then
  asterisk -rx "pjsip reload"    2>&1 | tee -a "$UPDATE_LOG" || true
  asterisk -rx "dialplan reload" 2>&1 | tee -a "$UPDATE_LOG" || true
fi

# ---- 6. 主控联动节点 ----
if [ $IS_CONTROLLER = 1 ] && [ -f "$ENV_FILE" ]; then
  # shellcheck disable=SC1090
  set -a; . "$ENV_FILE"; set +a
  for envname in NODE_SSH_US1 NODE_SSH_US2 NODE_SSH_HK NODE_SSH_US3 NODE_SSH_CA; do
    host="${!envname:-}"
    [ -z "$host" ] && continue
    log "联动节点 $envname=$host"
    ssh -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new "$host" \
      'bash /opt/simvoice/tools/quick_update.sh' 2>&1 | tail -20 | tee -a "$UPDATE_LOG" \
      || log "节点 $host 更新失败（不影响主控）"
  done
fi

# 旧备份只留最近 5 份（自动更新每次都备份一份）
# 一份备份都没有时 ls 返回 2，pipefail 下会让整次更新报失败（代码其实已更新好）：忽略。
{ ls -1d /root/simvoice-before-auto-* 2>/dev/null || true; } | sort | head -n -5 | while read -r old; do rm -rf -- "$old"; done
log "更新完成 $NEW_HEAD"
exit 0
