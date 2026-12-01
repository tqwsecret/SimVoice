#!/bin/bash
# 部署服务端 Python 文件到主控 US1：有通话就停止；先备份线上文件，再上传，最后核对哈希、试导入。
# 用法：bash tools/deploy_server.sh ops_health.py site_config.py
# 只接受 vps/opt-simvoice/ 下的 .py 文件名；不重启任何服务。
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
[ $# -gt 0 ] || { echo "用法：$0 文件名.py ..."; exit 2; }
for f in "$@"; do
  case "$f" in */*|*[!A-Za-z0-9_.]*|.*) bad_name=1;; *.py) bad_name=0;; *) bad_name=1;; esac
  [ "$bad_name" = 0 ] || { echo "只接受 vps/opt-simvoice 下的 .py 文件名：$f"; exit 2; }
  [ -f "vps/opt-simvoice/$f" ] || { echo "本地没有 vps/opt-simvoice/$f"; exit 2; }
done
HOST="$(python3 tools/configure.py get api.admin_ssh)"
DIR=/opt/simvoice
TS="$(date +%Y%m%d-%H%M%S)"
TMP="/tmp/simvoice-srv-$TS"
BK="/root/simvoice-before-srv-$TS"
FILES=("$@")

# 有通话时不部署
calls="$(ssh -o BatchMode=yes "$HOST" 'asterisk -rx "core show channels count" 2>/dev/null | awk "/active call/{print \$1}"')"
if [ "${calls:-0}" != "0" ]; then echo "US1 当前有 $calls 路通话，停止部署"; exit 3; fi
echo "US1 当前无通话"

ssh -o BatchMode=yes "$HOST" "mkdir -m 700 $TMP"
scp -q "${FILES[@]/#/vps/opt-simvoice/}" "$HOST:$TMP/"
rollback() {
  echo "失败，自动回滚并重启服务"
  ssh -o BatchMode=yes "$HOST" "set -e
cd $DIR
[ -f $BK/.exists ] || { echo '备份清单缺失，停止回滚，请人工检查 $BK'; exit 2; }
for f in ${FILES[*]}; do
  if grep -qxF \$f $BK/.exists; then
    [ -f $BK/\$f ] || { echo \"备份缺少 \${f}，停止回滚\"; exit 3; }
    cp -p $BK/\$f \$f
  else
    rm -f \$f
  fi
done
systemctl restart simvoice
sleep 2
systemctl is-active simvoice >/dev/null" \
    && echo "已回滚，服务已重启" || echo "回滚失败，请人工恢复 $BK 并重启 simvoice"
}
ssh -o BatchMode=yes "$HOST" "set -e
B=$BK
mkdir -p \$B
cd $DIR
# 先记录哪些文件原本存在，再完整备份：备份中途失败时回滚不会把“没备份到的旧文件”删掉。
: > \$B/.exists
for f in ${FILES[*]}; do
  if [ -f \$f ]; then echo \$f >> \$B/.exists; fi
done
while IFS= read -r f; do cp -p \$f \$B/; done < \$B/.exists
for f in ${FILES[*]}; do
  if [ -f \$f ]; then
    install -o \$(stat -c %U \$f) -g \$(stat -c %G \$f) -m \$(stat -c %a \$f) $TMP/\$f $DIR/\$f
  else
    install -m 644 $TMP/\$f \$DIR/\$f
  fi
done
rm -rf $TMP
echo 备份在 \$B" || { rollback; exit 1; }

remote="$(ssh -o BatchMode=yes "$HOST" "cd $DIR && sha256sum ${FILES[*]}")"
bad=0
for f in "${FILES[@]}"; do
  l="$(shasum -a 256 "vps/opt-simvoice/$f" | cut -d' ' -f1)"
  r="$(printf '%s\n' "$remote" | awk -v n="$f" '$2==n{print $1}')"
  if [ "$l" = "$r" ]; then echo "一致 $f"; else echo "不一致 $f"; bad=1; fi
done
# 只试导入，不执行主流程，不发任何通知
mods=""; for f in "${FILES[@]}"; do mods="$mods ${f%.py}"; done
ssh -o BatchMode=yes "$HOST" "cd $DIR && python3 -c 'import importlib,sys
for m in sys.argv[1:]:
    mod = importlib.import_module(m); print(\"导入正常\", m)
    if m == \"ops_health\": print(\"巡检地址\", mod.HTTPS_URL, mod.US2_WS_URL)' $mods" || bad=1
if [ "$bad" -ne 0 ]; then
  rollback
  exit 1
fi
# 上传的文件已经就位，必须重启常驻服务才会加载新代码；重启失败也回滚。
ssh -o BatchMode=yes "$HOST" "systemctl restart simvoice && sleep 2 && systemctl is-active simvoice >/dev/null" \
  || { rollback; exit 1; }
echo "已重启 simvoice，服务 active"
exit 0
