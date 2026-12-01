#!/bin/bash
# 部署拨号计划到 US1、US2、HK（/etc/asterisk/），然后 dialplan reload。
# 用法（在项目根目录）：
#   bash tools/deploy_dialplan.sh                            # 来电 simvoice-answer.conf
#   bash tools/deploy_dialplan.sh simvoice-app-dialplan.conf  # App / 网页拨出（权限正则）
# 每台：有通话就跳过；线上文件必须是「改动前的已知版本」或已是新版，否则不动并打印差异；
# 先备份到 /root/simvoice-before-dialplan-时间，再替换、重载，最后核对哈希和拨号计划是否加载。
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
FILE="${1:-simvoice-answer.conf}"
LOCAL="vps/etc-asterisk/$FILE"
case "$FILE" in
  simvoice-answer.conf)
    # 线上当前版本（2026-11-17 改第一轮 Dial 写法那版；11-30 加定时静音前，三台相同）
    OLD_SHA=f760f67036bb9ec93d3709e5b75f7060f6bf4d84a78d163a8bd7d9ffc15e05b8
    CHECK_CMD="dialplan show s@simvoice-incoming"; CHECK_TEXT=quietanswer;;
  simvoice-app-dialplan.conf)
    # 线上当前版本（2026-11-29 放行 N0001 那版；老前缀入口还用写死的槽位端点，三台相同）
    OLD_SHA=585f40885e5238fca1debb158d1d5386d03b2f7bd489c974eefa54991aab01fb
    CHECK_CMD="dialplan show s@simvoice-voice-outbound-dev"; CHECK_TEXT="XD_TARGET_ENDPOINT";;
  *) echo "不认识的文件：$FILE"; exit 2;;
esac
NEW_SHA="$(shasum -a 256 "$LOCAL" | cut -d' ' -f1)"
TS="$(date +%Y%m%d-%H%M%S)"
fail=0

deploy() {
  local name="$1" host="$2"
  echo "== $name ($host)"
  local backup="/root/simvoice-before-dialplan-$TS"
  rollback() {
    echo "  失败，自动恢复部署前的拨号计划"
    ssh -o BatchMode=yes "$host" "set -e
cp -p $backup/$FILE /etc/asterisk/$FILE
asterisk -rx 'dialplan reload' >/dev/null" && echo "  已回滚并重载" || echo "  回滚失败，请人工恢复 $backup"
  }
  local calls
  calls="$(ssh -o BatchMode=yes -o ConnectTimeout=12 "$host" 'asterisk -rx "core show channels count" 2>/dev/null | awk "/active call/{print \$1}"')" || { echo "  连不上，跳过"; fail=1; return; }
  if [ "${calls:-0}" != "0" ]; then echo "  当前有 $calls 路通话，跳过（稍后再跑）"; fail=1; return; fi
  local remote
  remote="$(ssh -o BatchMode=yes "$host" "sha256sum /etc/asterisk/$FILE 2>/dev/null | cut -d' ' -f1")"
  if [ "$remote" = "$NEW_SHA" ]; then echo "  已是新版，跳过"; return; fi
  if [ "$remote" != "$OLD_SHA" ]; then
    echo "  线上文件不是预期的旧版本（${remote:-不存在}），不动它。差异如下："
    ssh -o BatchMode=yes "$host" "cat /etc/asterisk/$FILE" 2>/dev/null | diff - "$LOCAL" | head -40
    fail=1; return
  fi
  scp -q "$LOCAL" "$host:/tmp/$FILE.new" || { echo "  上传失败"; fail=1; return; }
  ssh -o BatchMode=yes "$host" "set -e
B=/root/simvoice-before-dialplan-$TS
mkdir -p \$B
cp -p /etc/asterisk/$FILE \$B/
install -o \$(stat -c %U /etc/asterisk/$FILE) -g \$(stat -c %G /etc/asterisk/$FILE) -m \$(stat -c %a /etc/asterisk/$FILE) /tmp/$FILE.new /etc/asterisk/$FILE
rm -f /tmp/$FILE.new
asterisk -rx 'dialplan reload' >/dev/null
echo \"  备份在 \$B\"" || { echo "  替换失败"; rollback; fail=1; return; }
  remote="$(ssh -o BatchMode=yes "$host" "sha256sum /etc/asterisk/$FILE | cut -d' ' -f1")"
  [ "$remote" = "$NEW_SHA" ] || { echo "  不一致 $FILE"; rollback; fail=1; return; }
  echo "  一致 $FILE"
  # 新拨号计划里的内容能查到，说明重载成功
  if ssh -o BatchMode=yes "$host" "asterisk -rx '$CHECK_CMD'" | grep -qF "$CHECK_TEXT"; then
    echo "  拨号计划已重新加载"
  else
    echo "  没看到新内容，重载可能失败，请检查：asterisk -rx '$CHECK_CMD'"
    rollback
    fail=1
  fi
}

deploy US1 "$(python3 tools/configure.py get nodes.us1.ssh)"
deploy US2 "$(python3 tools/configure.py get nodes.us2.ssh)"
deploy HK "$(python3 tools/configure.py get nodes.hk.ssh)"
exit $fail
