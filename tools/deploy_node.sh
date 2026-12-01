#!/bin/bash
# 部署语音节点（US2、HK）的 node_sync.py、voice_agi.py 和它用到的 quiet.py（每通电话由 Asterisk 调用，不用重启）：
# 有通话就跳过；先备份，再替换、重启 simvoice-node-sync，最后核对哈希、服务在跑、重启后日志里没有报错。
# 只动这几个文件，不动节点上的其它模块（节点上的 voice_storage 等和主控版本不同，不能混搭）。
# 用法（在项目根目录）：bash tools/deploy_node.sh [us2] [hk]（不写 = 两台都部署）
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
FILES=(node_sync.py voice_agi.py quiet.py)
want="$(cd vps/opt-simvoice && shasum -a 256 "${FILES[@]}")"
TS="$(date +%Y%m%d-%H%M%S)"
fail=0

deploy() {
  local name="$1" host="$2"
  echo "== $name ($host)"
  local backup="/root/simvoice-before-node-$TS"
  rollback() {
    echo "  失败，自动回滚到部署前"
    ssh -o BatchMode=yes "$host" "set -e
cd /opt/simvoice
[ -f $backup/.exists ] || { echo '  备份清单缺失，停止回滚，请人工检查 $backup'; exit 2; }
for f in ${FILES[*]}; do
  if grep -qxF \$f $backup/.exists; then
    [ -f $backup/\$f ] || { echo \"  备份缺少 \${f}，停止回滚\"; exit 3; }
    cp -p $backup/\$f \$f
  else
    rm -f \$f
  fi
done
systemctl restart simvoice-node-sync" && echo "  已回滚并重启" || echo "  回滚失败，请人工恢复 $backup"
  }
  local calls
  calls="$(ssh -o BatchMode=yes -o ConnectTimeout=12 "$host" 'asterisk -rx "core show channels count" 2>/dev/null | awk "/active call/{print \$1}"')" || { echo "  连不上，跳过"; fail=1; return; }
  if [ "${calls:-0}" != "0" ]; then echo "  当前有 $calls 路通话，跳过（稍后再跑）"; fail=1; return; fi
  local remote
  remote="$(ssh -o BatchMode=yes "$host" "cd /opt/simvoice && sha256sum ${FILES[*]}")"
  if [ "$remote" = "$want" ]; then echo "  已是新版，跳过"; return; fi
  ssh -o BatchMode=yes "$host" "mkdir -m 700 /tmp/simvoice-node-$TS"
  scp -q "${FILES[@]/#/vps/opt-simvoice/}" "$host:/tmp/simvoice-node-$TS/" || { echo "  上传失败"; fail=1; return; }
  ssh -o BatchMode=yes "$host" "set -e
B=/root/simvoice-before-node-$TS
mkdir -p \$B
cd /opt/simvoice
# 先记录哪些文件原本存在，再完整备份：备份中途失败时回滚不会把“没备份到的旧文件”删掉。
: > \$B/.exists
for f in ${FILES[*]}; do
  if [ -e \$f ]; then echo \$f >> \$B/.exists; fi
done
while IFS= read -r f; do cp -p \$f \$B/; done < \$B/.exists
for f in ${FILES[*]}; do
  ref=\$f; [ -e \$f ] || ref=voice_agi.py   # 新加的模块（如 quiet.py）照 voice_agi.py 的属主和权限
  install -o \$(stat -c %U \$ref) -g \$(stat -c %G \$ref) -m \$(stat -c %a \$ref) /tmp/simvoice-node-$TS/\$f \$f
done
rm -rf /tmp/simvoice-node-$TS
python3 -c 'import voice_agi' 
systemctl restart simvoice-node-sync
echo \"  备份在 \$B\"" || { echo "  替换失败"; rollback; fail=1; return; }
  sleep 25
  remote="$(ssh -o BatchMode=yes "$host" "cd /opt/simvoice && sha256sum ${FILES[*]}")"
  [ "$remote" = "$want" ] || { echo "  哈希不一致"; rollback; fail=1; return; }
  echo "  一致 ${FILES[*]}"
  local state errors
  state="$(ssh -o BatchMode=yes "$host" "systemctl is-active simvoice-node-sync")"
  errors="$(ssh -o BatchMode=yes "$host" "journalctl -u simvoice-node-sync --since '-30 sec' --no-pager | grep -cE 'Traceback|CRITICAL|ERROR'")"
  echo "  服务 ${state}，重启后报错 ${errors:-0} 行"
  [ "$state" = active ] && [ "${errors:-0}" = 0 ] || {
    ssh -o BatchMode=yes "$host" "journalctl -u simvoice-node-sync --since '-60 sec' --no-pager | tail -8"
    rollback
    fail=1
  }
}

targets=("$@"); [ ${#targets[@]} -gt 0 ] || targets=(us2 hk)
for t in "${targets[@]}"; do
  case "$t" in
    us2) deploy US2 "$(python3 tools/configure.py get nodes.us2.ssh)";;
    hk) deploy HK "$(python3 tools/configure.py get nodes.hk.ssh)";;
    *) echo "只认 us2 / hk：$t"; fail=1;;
  esac
done
exit $fail
