#!/bin/bash
# 往大陆那台 Windows（ENDLESS，Luatools 电脑）送文件：放到主控，电脑上的同步终端每 15 秒自动拉下来。
# 不用 TeamViewer 传文件；不改主控程序、不改 nginx，只在网页目录下一个私密随机目录里放文件。
#
#   bash vps/scripts/winsync.sh push air/8000-china   # 送一个文件夹（只送第一层文件，默认不送 config.lua）
#   bash vps/scripts/winsync.sh push air/8000-china --with-config   # 连 config.lua（设备凭据）一起送
#   bash vps/scripts/winsync.sh status        # 看电脑心跳：最近几次在线时间、同步结果、版本
#   bash vps/scripts/winsync.sh wait [秒]     # 等电脑同步到刚推送的版本（默认 120 秒）
#   bash vps/scripts/winsync.sh install-cmd   # 打印在 Windows PowerShell 里运行一次的安装命令
#   bash vps/scripts/winsync.sh rm <名字>     # 从同步里删掉一个文件夹（电脑上也会删）
#   bash vps/scripts/winsync.sh clean <名字>  # 同上：删主控清单 + 通知 Windows 删除本地目录（带配置的推送用完就跑这个）
#
# 私密目录的随机名存在本机 ~/.config/simvoice/winsync_key（不进项目、不进 Dropbox）。
# 里面可能有 Wi‑Fi 密码 / 设备凭据：路径不可猜、目录不列出，但别把链接发给别人。
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"
conf() { python3 vps/scripts/configure.py get "$1"; }
HOST="$(conf api.admin_ssh)"
SITE="https://$(conf api.host)"
WEB="$(conf api.web_root)"
# Windows 上的落盘目录；默认公共桌面，可用 SIMVOICE_WIN_ROOT 覆盖。
WIN_ROOT="${SIMVOICE_WIN_ROOT:-C:\Users\Public\Desktop\Voice}"
KEYFILE="$HOME/.config/simvoice/winsync_key"
if [ ! -s "$KEYFILE" ]; then
  mkdir -p "$(dirname "$KEYFILE")"; umask 077; openssl rand -hex 16 > "$KEYFILE"
fi
KEY="$(tr -d '[:space:]' < "$KEYFILE")"
REMOTE="$WEB/dl/$KEY"
API_LOG=/www/wwwlogs/simvoice-api.log

# 主控上的 agent 文件（带 UTF-8 BOM，PowerShell 5.1 才认中文）
publish_agent() {
  local tmp; tmp="$(mktemp -d)"
  for f in xd_sync.ps1 install.ps1; do
    printf '\xef\xbb\xbf' > "$tmp/$f"
    sed -e "s/__KEY__/$KEY/g" -e "s/__ROOT__/$(printf '%s' "$WIN_ROOT" | sed 's/[\\&]/\\&/g')/g" \
        -e "s#__SITE__#$SITE#g" "vps/scripts/winsync/$f" >> "$tmp/$f"
  done
  ssh -o BatchMode=yes "$HOST" "install -d -m 755 $WEB/dl $REMOTE $REMOTE/files"
  scp -q "$tmp/xd_sync.ps1" "$tmp/install.ps1" "$HOST:$REMOTE/"
  ssh -o BatchMode=yes "$HOST" "chmod 644 $REMOTE/*.ps1"
  rm -rf "$tmp"
}

# 重新生成清单：files/ 下所有文件的 sha256 + 相对路径，第一行是版本
rebuild_manifest() {
  ssh -o BatchMode=yes "$HOST" "set -e; cd $REMOTE/files
    { echo '# v $(date +%Y%m%d-%H%M%S)'; find . -type f ! -name '.*' | sed 's#^\./##' | sort | while IFS= read -r f; do printf '%s  %s\n' \"\$(sha256sum \"\$f\" | cut -d' ' -f1)\" \"\$f\"; done; } > ../manifest.tmp
    chmod 644 ../manifest.tmp; mv ../manifest.tmp ../manifest.txt; grep -c . ../manifest.txt"
}

cmd="${1:-status}"; shift || true
case "$cmd" in
  push)
    SRC="${1:?用法：push 本地文件夹 [--with-config]}"; WITH_CONFIG=0
    [ "${2:-}" = "--with-config" ] && WITH_CONFIG=1
    [ -d "$SRC" ] || { echo "没有这个文件夹：$SRC"; exit 2; }
    NAME="$(basename "$SRC")"
    publish_agent
    # 重新推送同名目录：撤销之前的删除指令，否则电脑下一轮又会把它删掉。
    ssh -o BatchMode=yes "$HOST" "set -e
touch $REMOTE/deleted.txt
grep -vxF '$NAME' $REMOTE/deleted.txt > $REMOTE/deleted.tmp || true
mv $REMOTE/deleted.tmp $REMOTE/deleted.txt
chmod 644 $REMOTE/deleted.txt"
    tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
    mkdir -p "$tmp/$NAME"
    find "$SRC" -maxdepth 1 -type f ! -name '.*' -print0 | while IFS= read -r -d '' f; do
      b="$(basename "$f")"
      if [ "$b" = "config.lua" ] && [ "$WITH_CONFIG" = 0 ]; then continue; fi
      cp -p "$f" "$tmp/$NAME/"
    done
    ssh -o BatchMode=yes "$HOST" "rm -rf $REMOTE/files/$NAME.new; mkdir -p $REMOTE/files/$NAME.new"
    scp -q -p "$tmp/$NAME"/* "$HOST:$REMOTE/files/$NAME.new/"
    ssh -o BatchMode=yes "$HOST" "set -e; chmod 755 $REMOTE/files/$NAME.new; chmod 644 $REMOTE/files/$NAME.new/*; rm -rf $REMOTE/files/$NAME.old; [ -d $REMOTE/files/$NAME ] && mv $REMOTE/files/$NAME $REMOTE/files/$NAME.old || true; mv $REMOTE/files/$NAME.new $REMOTE/files/$NAME; rm -rf $REMOTE/files/$NAME.old"
    n="$(rebuild_manifest)"
    echo "已推送 ${NAME}（$(ls "$tmp/$NAME" | wc -l | tr -d ' ') 个文件，清单共 $((n-1)) 个）；电脑上落到 $WIN_ROOT\\$NAME"
    if [ "$WITH_CONFIG" = 0 ] && [ -f "$SRC/config.lua" ]; then echo "（没送 config.lua；要送加 --with-config）"; fi
    if [ "$WITH_CONFIG" = 1 ]; then
      echo "⚠ 已连设备凭据一起送到电脑。烧录完成后立刻运行：bash vps/scripts/winsync.sh clean $NAME"
    fi
    ;;
  rm)
    NAME="${1:?用法：rm 名字}"
    case "$NAME" in */*|.*|'') echo "名字不对"; exit 2;; esac
    ssh -o BatchMode=yes "$HOST" "set -e
rm -rf $REMOTE/files/$NAME
touch $REMOTE/deleted.txt
grep -qxF '$NAME' $REMOTE/deleted.txt || echo '$NAME' >> $REMOTE/deleted.txt
sort -u $REMOTE/deleted.txt -o $REMOTE/deleted.txt
chmod 644 $REMOTE/deleted.txt"
    rebuild_manifest >/dev/null; echo "已从同步里删掉 ${NAME}（电脑上下一轮同步会删除 $WIN_ROOT\\${NAME}）"
    ;;
  clean) bash "$0" rm "${1:?用法：clean 名字}"; ;;
  status)
    ssh -o BatchMode=yes "$HOST" "grep -h 'winsync-hb/$KEY' $API_LOG 2>/dev/null | tail -n 5 | awk -F'|' '{split(\$3,a,\" \"); print \$1, \$2, a[2]}' | sed 's#/v1/winsync-hb/$KEY##'; echo; head -1 $REMOTE/manifest.txt 2>/dev/null || echo '（还没推送过）'"
    ;;
  wait)
    LIMIT="${1:-120}"
    want="$(ssh -o BatchMode=yes "$HOST" "head -1 $REMOTE/manifest.txt | cut -c5-")"
    for _ in $(seq 1 $((LIMIT / 5))); do
      last="$(ssh -o BatchMode=yes "$HOST" "grep -h 'winsync-hb/$KEY' $API_LOG | tail -n 1")"
      case "$last" in *"v=$want"*"s=ok"*|*"s=ok"*"v=$want"*) echo "电脑已同步到 $want"; exit 0;; esac
      sleep 5
    done
    echo "等了 $LIMIT 秒，电脑还没确认同步到 ${want}。最近心跳："; ssh -o BatchMode=yes "$HOST" "grep -h 'winsync-hb/$KEY' $API_LOG | tail -n 2"
    exit 1
    ;;
  install-cmd)
    publish_agent
    echo "curl.exe -sS -f --retry 5 --retry-all-errors -o \$env:TEMP\\xi.ps1 $SITE/dl/$KEY/install.ps1; powershell -NoProfile -ExecutionPolicy Bypass -File \$env:TEMP\\xi.ps1"
    ;;
  *) sed -n 2,12p "$0"; exit 2;;
esac
