#!/bin/bash
# 往主控的「下载」目录放文件：辅助工具（XVoiceHelper）用账号登录后，在「脚本同步」页自动拉下来（断点续传）。
#
#   bash vps/scripts/downloads.sh push 通用脚本.zip                          # 所有账号都能下载（放 all/）
#   bash vps/scripts/downloads.sh push air/Air8000W-出厂烧录.soc --user 管理员邮箱   # 含共享设备密钥的包：只放自己账号下
#   bash vps/scripts/downloads.sh push air/8000-china --as A8000W           # 送一个文件夹（不送 config.lua），放 all/A8000W/
#   bash vps/scripts/downloads.sh push some.soc --user me@example.com       # 只给这个账号（放 user-<id>/）
#   bash vps/scripts/downloads.sh ls [--user 邮箱]                          # 看现在有哪些文件
#   bash vps/scripts/downloads.sh rm <相对路径> [--user 邮箱]               # 删掉（辅助工具那边不再更新它，本地文件保留）
#   bash vps/scripts/downloads.sh share <相对路径> --user 邮箱 [--hours 72] [--max 5]   # 生成临时下载链接（不用登录就能下）
#   bash vps/scripts/downloads.sh shares --user 邮箱                        # 看这个账号的临时链接和下载次数
#   bash vps/scripts/downloads.sh unshare <编号> --user 邮箱                # 提前撤销一条链接
#
# 主控上目录是 SIMVOICE_DOWNLOADS（默认 /var/lib/simvoice/downloads），只有主控程序能读，网页上直接访问不到。
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"
HOST="$(python3 vps/scripts/configure.py get api.admin_ssh)"

remote_root() {
  ssh -o BatchMode=yes "$HOST" 'v=$(grep -h "^SIMVOICE_DOWNLOADS=" /etc/simvoice.env 2>/dev/null | tail -1 | cut -d= -f2); echo "${v:-/var/lib/simvoice/downloads}"'
}

# --user 邮箱 → user-<id>；不给 → all
scope_dir() {
  local email="$1"
  if [ -z "$email" ]; then echo all; return; fi
  local id
  id="$(ssh -o BatchMode=yes "$HOST" "P=\$(grep -h '^SIMVOICE_APP_DB=' /etc/simvoice.env | cut -d= -f2); sqlite3 \"\$P\" \"SELECT id FROM users WHERE lower(email)=lower('$(printf '%s' "$email" | sed "s/'/''/g")')\"")"
  [ -n "$id" ] || { echo "主控上没有这个账号：$email" >&2; exit 2; }
  echo "user-$id"
}

cmd="${1:-ls}"; shift || true
SRC=""; AS=""; EMAIL=""; HOURS=72; MAX=5
while [ $# -gt 0 ]; do
  case "$1" in
    --as) AS="$2"; shift 2 ;;
    --user) EMAIL="$2"; shift 2 ;;
    --hours) HOURS="$2"; shift 2 ;;
    --max) MAX="$2"; shift 2 ;;
    *) SRC="$1"; shift ;;
  esac
done
BASE="$(remote_root)"
SCOPE="$(scope_dir "$EMAIL")"
DEST="$BASE/$SCOPE"

case "$cmd" in
  push)
    [ -e "$SRC" ] || { echo "没有这个文件或文件夹：$SRC"; exit 2; }
    TMP="/tmp/simvoice-dl-$$"
    ssh -o BatchMode=yes "$HOST" "rm -rf $TMP && mkdir -p $TMP"
    if [ -d "$SRC" ]; then
      NAME="${AS:-$(basename "$SRC")}"
      # 只送第一层文件，不送 config.lua（设备凭据）和隐藏文件
      find "$SRC" -maxdepth 1 -type f ! -name 'config.lua' ! -name '.*' -print0 | xargs -0 -I{} scp -q {} "$HOST:$TMP/"
      ssh -o BatchMode=yes "$HOST" "set -e; install -d -o root -g simvoice -m 750 '$DEST/$NAME'
        for f in $TMP/*; do install -o root -g simvoice -m 640 \"\$f\" '$DEST/$NAME/'.\"\$(basename \"\$f\")\".tmp; mv '$DEST/$NAME/'.\"\$(basename \"\$f\")\".tmp '$DEST/$NAME/'\"\$(basename \"\$f\")\"; done
        rm -rf $TMP; ls '$DEST/$NAME' | wc -l | sed 's/^/已放好文件数：/'"
    else
      NAME="${AS:-$(basename "$SRC")}"
      scp -q "$SRC" "$HOST:$TMP/f"
      ssh -o BatchMode=yes "$HOST" "set -e; install -d -o root -g simvoice -m 750 '$DEST' \"\$(dirname '$DEST/$NAME')\"
        install -o root -g simvoice -m 640 $TMP/f '$DEST/$NAME.tmp'; mv '$DEST/$NAME.tmp' '$DEST/$NAME'; rm -rf $TMP
        echo \"已放好：$SCOPE/${NAME}（\$(stat -c %s '$DEST/$NAME') 字节）\""
    fi
    ;;
  ls)
    ssh -o BatchMode=yes "$HOST" "cd '$DEST' 2>/dev/null && find . -type f ! -name '.*' -printf '%TY-%Tm-%Td %TH:%TM  %10s  %P\n' | sort -k4 || echo '（空）'"
    ;;
  rm)
    [ -n "$SRC" ] || { echo "用法：rm <相对路径>"; exit 2; }
    case "$SRC" in *..*|/*) echo "路径不对"; exit 2 ;; esac
    ssh -o BatchMode=yes "$HOST" "rm -rf '$DEST/$SRC' && echo 已删除：$SCOPE/$SRC"
    ;;
  share|shares|unshare)
    # 临时链接（vps/opt-simvoice/download_share.py）：以 simvoice 身份改库，链接只在这里显示一次。
    [ -n "$EMAIL" ] || { echo "要加 --user 邮箱"; exit 2; }
    case "$cmd" in
      share) [ -n "$SRC" ] || { echo "用法：share <相对路径> --user 邮箱"; exit 2; }; ARGS=(create --file "$SRC" --hours "$HOURS" --max "$MAX") ;;
      shares) ARGS=(list) ;;
      unshare) [[ "$SRC" =~ ^[0-9]+$ ]] || { echo "用法：unshare <编号> --user 邮箱"; exit 2; }; ARGS=(revoke --id "$SRC") ;;
    esac
    API_HOST="$(python3 vps/scripts/configure.py get api.host)"
    ssh -o BatchMode=yes "$HOST" "set -a; . /etc/simvoice.env; set +a
      runuser -u simvoice -- env SIMVOICE_DOWNLOADS='$BASE' python3 /opt/simvoice/download_share.py \
        --db \"\$SIMVOICE_APP_DB\" --email $(printf '%q' "$EMAIL") --host $(printf '%q' "$API_HOST") $(printf '%q ' "${ARGS[@]}")"
    ;;
  *) sed -n 2,13p "$0"; exit 2 ;;
esac
