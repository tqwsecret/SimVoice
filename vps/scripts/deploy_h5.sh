#!/bin/bash
# 部署网页版到主控：先备份线上文件，再上传，最后核对线上和本地是否一致。
# 只动网页目录里的 app.js、app.css、index.html，不重启任何服务。
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"
conf() { python3 vps/scripts/configure.py get "$1"; }
HOST="$(conf api.admin_ssh)"
SITE="https://$(conf api.host)"
WEB="$(conf api.web_root)"
TS="$(date +%Y%m%d-%H%M%S)"
TMP="/tmp/simvoice-h5-$TS"
FILES=(app.js app.css index.html)

ssh -o BatchMode=yes "$HOST" "mkdir -m 700 $TMP"
scp -q "${FILES[@]/#/vps/h5/}" "$HOST:$TMP/"
ssh -o BatchMode=yes "$HOST" "set -e
B=/root/simvoice-before-h5-$TS
mkdir -p \$B
cd $WEB
cp -p ${FILES[*]} \$B/
for f in ${FILES[*]}; do
  install -o \$(stat -c %U \$f) -g \$(stat -c %G \$f) -m \$(stat -c %a \$f) $TMP/\$f $WEB/\$f
done
rm -rf $TMP
echo 备份在 \$B" || {
  echo "替换失败，恢复部署前的网页文件"
  ssh -o BatchMode=yes "$HOST" "set -e
cd $WEB
for f in ${FILES[*]}; do [ -f /root/simvoice-before-h5-$TS/\$f ] && cp -p /root/simvoice-before-h5-$TS/\$f \$f; done" \
    && echo "已回滚" || echo "回滚失败，请人工恢复 /root/simvoice-before-h5-$TS"
  exit 1
}

bad=0
for f in "${FILES[@]}"; do
  if [ "$(shasum -a 256 "vps/h5/$f" | cut -d' ' -f1)" = "$(curl -s "$SITE/$f?c=$TS" | shasum -a 256 | cut -d' ' -f1)" ]; then
    echo "一致 $f"
  else
    echo "不一致 $f"
    bad=1
  fi
done
if [ "$bad" -ne 0 ]; then
  echo "核对失败，恢复部署前的网页文件"
  ssh -o BatchMode=yes "$HOST" "set -e
cd $WEB
for f in ${FILES[*]}; do [ -f /root/simvoice-before-h5-$TS/\$f ] && cp -p /root/simvoice-before-h5-$TS/\$f \$f; done" \
    && echo "已回滚（网页是静态文件，不用重启）" || echo "回滚失败，请人工恢复 /root/simvoice-before-h5-$TS"
fi
exit $bad
