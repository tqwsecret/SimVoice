#!/usr/bin/env bash
# =============================================================================
# SimVoice 一键三端体检
#
# 用法：
#   bash vps/scripts/check_all.sh          # 全量体检（含 iOS 类型检查，较慢）
#   bash vps/scripts/check_all.sh --fast   # 跳过 iOS 类型检查（快速）
#
# 体检内容（全部只读，不改代码、不打印任何密钥）：
#   1. 本机关键文件是否齐全
#   2. 板子脚本：板型正确、目录里无子目录（780 冻结，不再要求和 8000 一致）
#   3. VPS 服务端单元测试（vps/opt-simvoice/test_*.py）
#   4. iOS 源码类型检查（可用 Xcode + WebRTC 模块）
#   5. VPS 可达性 + 本机↔VPS 服务端文件哈希是否一致
#   6. VPS systemd 单元活性 + HTTPS 接口可达
#
# 输出末尾给 PASS / WARN / FAIL 汇总；FAIL 必须处理。
# =============================================================================
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
AIR="$ROOT/air"
# 四个脚本文件夹：8000-china 在维护，780 三个冻结；板型只看 config.lua 的 BOARD_PROFILE。
BOARD_DIRS=("780-canada-usb-only:air780_usb_only" "780-canada:air780" "780-china:air780" "8000-china:air8000")
REF="$AIR/8000-china"
SRV="$ROOT/vps/opt-simvoice"
conf() { python3 "$ROOT/vps/scripts/configure.py" get "$1"; }
VPS="$(conf api.check_ssh)"
API_URL="https://$(conf api.host)/v1/status"
WEB_ROOT="$(conf api.web_root)"

FAST=0
[ "${1:-}" = "--fast" ] && FAST=1

PASS=0; WARN=0; FAIL=0
ok()   { printf '  \033[32m[PASS]\033[0m %s\n' "$1"; PASS=$((PASS+1)); }
wr()   { printf '  \033[33m[WARN]\033[0m %s\n' "$1"; WARN=$((WARN+1)); }
no()   { printf '  \033[31m[FAIL]\033[0m %s\n' "$1"; FAIL=$((FAIL+1)); }
section() { printf '\n\033[1m== %s ==\033[0m\n' "$1"; }

echo "SimVoice 体检报告   $(date '+%Y-%m-%d %H:%M:%S')"
echo "项目根：$ROOT"

# -----------------------------------------------------------------------------
section "1. 本机关键文件"
# 每个条目：路径|说明
FILES=(
  "app/ios/SimVoice/SimVoiceApp.swift|App 主源码"
  "app/ios/SimVoice/VoiceEngine.swift|通话引擎"
  "app/ios/SimVoice/Info.plist|App 配置"
  "vps/opt-simvoice/server.py|服务端主程序"
  "vps/opt-simvoice/voice_storage.py|录音库"
  "vps/opt-simvoice/transcribe_worker.py|转写 worker"
  "vps/opt-simvoice/tg_notify.py|TG 发送器"
  "air/LuatOS-SoC_V2056_Air8000_13.soc|8000 底层固件"
  "vps/h5/index.html|网页版入口"
  "vps/h5/app.js|网页版脚本"
  "vps/etc-asterisk/simvoice-web.conf.tmpl|网页版 WSS 传输"
  "README.md|项目说明文档"
  "doc/HANDOFF.md|接续文档"
  "doc/产品文档.md|产品文档"
  "doc/私密.md|私密文档（本机）"
  "air/Air8000W-出厂烧录.soc|通用出厂包（本机）"
)
for item in "${FILES[@]}"; do
  p="${item%%|*}"; d="${item##*|}"
  if [ -f "$ROOT/$p" ]; then ok "$d  ($p)"; else no "缺失 $d  ($p)"; fi
done

# -----------------------------------------------------------------------------
# 工具脚本：变量后面紧跟中文标点（例如 board 后面直接跟全角右括号），UTF-8 下 bash 会把标点当成变量名的一部分，set -u 时直接退出。
bad_vars="$(python3 -c '
import re, glob
pat = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*(?=[^\x00-\x7F])")
import sys
for p in sorted(glob.glob(sys.argv[1] + "/vps/scripts/*.sh")):
    for n, line in enumerate(open(p, encoding="utf-8"), 1):
        if pat.search(line): print("%s:%d" % (p.split("/scripts/")[-1], n))
' "$ROOT" 2>&1)"
if [ -z "$bad_vars" ]; then ok "工具脚本没有「变量紧跟中文标点」"; else no "工具脚本有变量紧跟中文标点（要写成 \${var}）：$(echo $bad_vars)"; fi

section "2. 板子脚本（air/ 四个文件夹）"
for item in "${BOARD_DIRS[@]}"; do
  d="$AIR/${item%%:*}"; want="${item##*:}"
  [ -d "$d" ] || { no "缺少脚本目录 air/${item%%:*}"; continue; }
  # 【烧录安全】脚本目录里绝不能出现子目录：Luatools 会展开整个目录，同名 .lua 会「名称冲突」烧录失败。
  subdirs=""; for x in "$d"/*; do [ -d "$x" ] && subdirs="$subdirs $(basename "$x")"; done
  [ -n "$subdirs" ] && no "air/${item%%:*} 混入子目录会炸烧录：$subdirs"
  # 板型只读这一行，不读别的配置内容（config.lua 含凭据）。
  if grep -Eq "BOARD_PROFILE *= *\"$want\"" "$d/config.lua" 2>/dev/null; then ok "air/${item%%:*} 板型 $want"
  else no "air/${item%%:*} 的 config.lua 没有 BOARD_PROFILE = \"$want\""; fi
  # 780 三个文件夹是冻结的最后稳定版（2026-12-07 起不再跟 8000 同步），不再要求和 8000-china 一致。
done
grep -Eq 'WIFI_SSID *= *""' "$REF/config.lua" && ok "8000 默认不预置 Wi‑Fi（用热点配网）" || no "8000 的 config.lua 预置了 Wi‑Fi（应留空，用热点配网）"
# Lua 5.3 语法检查 + 全局变量检查（luac 由 vps/scripts/setup_luac.sh 准备；config.lua 含凭据，不检查以免报错信息带出内容）。
LUAC="${LUAC:-$HOME/Library/Caches/simvoice/lua-5.3.6/src/luac}"
if [ -x "$LUAC" ]; then
  lbad=0; ln=0
  for f in "$REF"/*.lua; do
    [ "$(basename "$f")" = "config.lua" ] && continue
    ln=$((ln+1)); err="$("$LUAC" -p "$f" 2>&1)" || { no "Lua 语法错误：${err#*: }"; lbad=$((lbad+1)); }
  done
  [ "$lbad" -eq 0 ] && ok "Lua 5.3 语法检查通过（$ln 个文件）"
  # 读了却没人定义的全局名：多半是拼错或漏了 local（2026-11-17 由此查出 exaudio 的 start_next_play）。
  KNOWN=" _G PROJECT VERSION assert audio audio_v2 cc codec collectgarbage config crypto errDump exaudio fota fskv gpio hmeta http i2c i2s io ipairs json log math mcu mobile netdrv os pack pairs pcall pm pwm require rtos select setmetatable sms socket string sys sysplus table tonumber tostring type uart util_http util_mobile util_netled voice_bridge voip wdt wlan zbuff error next rawget rawset print getmetatable unpack coroutine utf8 bit rtc adc pins iconv libgnss gnss httpsrv mqtt websocket ftp miniz rsa gmssl xpcall rawequal rawlen load loadstring dofile airlink dhcpsrv udpsrv dnsproxy exfotawifi "
  unknown=""
  for f in "$REF"/*.lua; do
    [ "$(basename "$f")" = "config.lua" ] && continue
    for g in $("$LUAC" -l -l -p "$f" 2>/dev/null | grep -oE 'GETTABUP.*_ENV "[A-Za-z_][A-Za-z0-9_]*"' | sed -E 's/.*_ENV "(.*)"/\1/' | sort -u); do
      case "$KNOWN" in *" $g "*) ;; *) unknown="$unknown $(basename "$f"):$g";; esac
    done
  done
  [ -z "$unknown" ] && ok "Lua 没有读到未知的全局变量" || no "Lua 读到未知全局变量（拼错或漏 local？）：$unknown"
  LUA_BIN="$(dirname "$LUAC")/lua"
  if [ -x "$LUA_BIN" ]; then
    for board in 8000 780 780only; do
      nm="$(cd "$ROOT" && XD_BOARD=$board "$LUA_BIN" vps/scripts/lua_tests/test_net_manager.lua 2>&1 | tail -1)"
      [ "$nm" = "ALL OK" ] && ok "上网管理模拟测试通过（${board}）" || no "上网管理模拟测试失败（${board}）：$nm"
    done
    for t in test_sip_recovery test_voice_route test_log_gen test_api_route; do
      out="$(cd "$ROOT" && "$LUA_BIN" vps/scripts/lua_tests/$t.lua 2>&1)"
      if [ $? -eq 0 ]; then ok "$t 通过"; else no "$t 失败：$(echo "$out" | tail -1)"; fi
    done
  fi
else
  wr "没有 luac 5.3，跳过 Lua 检查（先运行 bash vps/scripts/setup_luac.sh）"
fi
# fskv.get 没这个键时什么都不返回（不是 nil），直接当函数参数（tonumber(fskv.get(k))）在板子上报错、15 秒重启一次（2.4.3 就是这样起不来的）。
# 要先接到变量里、加 or 默认值，或多套一层括号。任意实参位置都查（deliver(route, key, fskv.get(key)) 也算）。
fskv_bad="$(grep -nE '[A-Za-z0-9_]\(([^()]*,)?[[:space:]]*fskv\.get\([^()]*\)' "$REF"/*.lua | grep -vE '\(\(fskv\.get|fskv\.get\([^()]*\)[[:space:]]*or' | sed "s#$REF/##")"
if [ -z "$fskv_bad" ]; then ok "没有把 fskv.get 直接当函数参数"; else no "fskv.get 直接当参数（没键时会报错重启）：$fskv_bad"; fi
# 打包查不出“调用排在后面才定义的 local 函数”，运行时才报错（1.3.12 心跳就是这样停的）。
lua_order="$(python3 "$ROOT/vps/scripts/check_lua_order.py" "$REF" 2>&1)"
if [ -z "$lua_order" ]; then ok "Lua 函数定义顺序正常"; else no "Lua 函数定义顺序有问题：$lua_order"; fi
# 脚本区 512 KB：编译后的大小要留余量。
CLI="/Applications/Luatools.app/Contents/Resources/luatos-cli"
if [ -x "$CLI" ]; then
  sbin="$(mktemp)"
  if "$CLI" build filesystem --src "$REF" --luac --output "$sbin" >/dev/null 2>&1; then
    size=$(( $(stat -f%z "$sbin") / 1024 ))
    [ "$size" -lt 480 ] && ok "编译后脚本 ${size} KB（脚本区 512 KB）" || no "编译后脚本 ${size} KB，接近或超过脚本区 512 KB"
  else
    no "luatos-cli 打包脚本失败"
  fi
  rm -f "$sbin"
fi

section "3. server 单元测试"
if command -v python3 >/dev/null 2>&1; then
  tlog="$(mktemp)"
  if (cd "$ROOT" && python3 -m unittest discover -s vps/opt-simvoice -p "test_*.py" >"$tlog" 2>&1); then
    ok "server 单测通过：$(grep -Eo 'Ran [0-9]+ tests' "$tlog" | head -1)"
  else
    no "server 单测失败，日志：$tlog"; tail -8 "$tlog" | sed 's/^/      /'
  fi
else
  no "找不到 python3"
fi

# -----------------------------------------------------------------------------
section "3b. 统一配置与桥接"
if [ -f "$ROOT/vps/config.local.jsonc" ]; then
  if python3 "$ROOT/vps/scripts/configure.py" write-boards --check >/dev/null 2>&1; then
    ok "780 的 config.lua 与统一配置一致"
  else
    no "780 的 config.lua 与统一配置不一致（跑 python3 vps/scripts/configure.py write-boards）"
  fi
else
  wr "没有 vps/config.local.jsonc，跳过配置一致性检查"
fi
if [ -f "$ROOT/tools/bridge/src/test_bridge.py" ]; then
  blog="$(mktemp)"
  if (cd "$ROOT/tools/bridge/src" && python3 -m unittest test_bridge >"$blog" 2>&1); then
    ok "桥接单测通过：$(grep -Eo 'Ran [0-9]+ tests' "$blog" | head -1)"
  else
    no "桥接单测失败，日志：$blog"; tail -6 "$blog" | sed 's/^/      /'
  fi
fi

# -----------------------------------------------------------------------------
section "4. iOS 类型检查"
SWIFTC="/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swiftc"
SDK="/Applications/Xcode.app/Contents/Developer/Platforms/iPhoneOS.platform/Developer/SDKs/iPhoneOS.sdk"
F="$(ls -d $HOME/Library/Developer/Xcode/DerivedData/SimVoice-*/Build/Products/Debug-iphoneos 2>/dev/null | head -1)"
if [ "$FAST" -eq 1 ]; then
  wr "已跳过（--fast）"
elif [ ! -x "$SWIFTC" ] || [ ! -d "$SDK" ]; then
  wr "找不到 Xcode/swiftc/SDK，跳过（在 Xcode 里 Command-R 即可）"
elif [ -z "$F" ]; then
  wr "找不到 WebRTC 模块目录（DerivedData），先在 Xcode 构建一次再跑"
else
  ilog="$(mktemp)"
  dup_keys="$(python3 "$ROOT/vps/scripts/check_i18n_dup.py" "$ROOT/app/ios/SimVoice/SimVoiceApp.swift")"
  if [ -z "$dup_keys" ]; then ok "翻译表没有重复键"; else no "翻译表重复键（App 启动会崩）：$dup_keys"; fi
  ( cd "$ROOT/app/ios/SimVoice" && "$SWIFTC" -typecheck -sdk "$SDK" -target arm64-apple-ios16.0 -I "$F" -F "$F" *.swift >"$ilog" 2>&1 )
  rc=$?   # 【2026-10-17 审计修正】原来只看日志里有没有 "error:"，编译器异常退出（比如崩了）会假通过。
  errs="$(grep -c 'error:' "$ilog" || true)"
  if [ "$rc" -eq 0 ] && [ "$errs" -eq 0 ]; then
    ok "类型检查 0 error（warning $(grep -c 'warning:' "$ilog" || true) 条，多为既有弃用告警）"
  else
    no "类型检查失败（swiftc 退出码 ${rc}，$errs 个 error），日志：$ilog"; grep -E 'error:' "$ilog" | head -8 | sed 's/^/      /'
  fi
fi

# -----------------------------------------------------------------------------
section "5. VPS 可达性与本机↔VPS 一致性"
if ssh -o ConnectTimeout=12 -o BatchMode=yes "$VPS" true 2>/dev/null; then
  ok "SSH 可达 $VPS"
  # 服务端共享文件哈希对比
  # 原来手写清单，漏过 tg_commands（线上落后一整版）、device_log / ip_isp / message_trash 等新模块。
  # 现在比本机 vps/opt-simvoice 下所有非测试的 .py：线上没有的记 WARN（节点专用的 node_sync.py 等），内容不同记 FAIL。
  SHARED=()
  for f in "$SRV"/*.py; do b="$(basename "$f")"; case "$b" in test_*) ;; *) SHARED+=("$b");; esac; done
  vhash="$(ssh -o ConnectTimeout=12 -o BatchMode=yes "$VPS" "cd /opt/simvoice && sha256sum ${SHARED[*]} 2>/dev/null" 2>/dev/null)"
  bad=0
  for f in "${SHARED[@]}"; do
    lhs="$(shasum -a 256 "$SRV/$f" 2>/dev/null | cut -d' ' -f1)"
    rhs="$(printf '%s\n' "$vhash" | awk -v n="$f" '$2==n{print $1}')"
    if [ -z "$rhs" ]; then
      # node_sync.py 只在语音节点上跑，主控没有属正常，不再每次报警。
      [ "$f" = "node_sync.py" ] || wr "VPS 上没有 ${f}（节点专用或未部署）"
    elif [ "$lhs" = "$rhs" ]; then ok "一致 $f"
    else no "不一致 ${f}（本机 ≠ VPS，需要部署）"; bad=$((bad+1)); fi
  done
  # 语音节点（US2、HK）：node_sync.py；三台的 App 拨号计划。节点连不上记 WARN（HK 线路时好时坏）。
  # 节点地址从统一配置读，没配就跳过，方便别人用自己的部署。
  NODES=""
  for key in us2 hk; do
    host="$(conf "nodes.$key.host" 2>/dev/null || true)"
    [ -n "$host" ] && NODES="$NODES $host"
  done
  for node in $NODES; do
    nhash="$(ssh -o ConnectTimeout=12 -o BatchMode=yes "root@$node" 'd=/opt/simvoice; [ -d $d/vps/opt-simvoice ] && d=$d/vps/opt-simvoice; sha256sum $d/node_sync.py $d/voice_agi.py $d/quiet.py /etc/asterisk/simvoice-app-dialplan.conf 2>/dev/null' 2>/dev/null)"
    if [ -z "$nhash" ]; then wr "节点 $node 连不上，没检查"; continue; fi
    for pair in "node_sync.py:$SRV/node_sync.py" "voice_agi.py:$SRV/voice_agi.py" "quiet.py:$SRV/quiet.py" "simvoice-app-dialplan.conf:$ROOT/vps/etc-asterisk/simvoice-app-dialplan.conf"; do
      n="${pair%%:*}"; lf="${pair#*:}"
      lhs="$(shasum -a 256 "$lf" | cut -d' ' -f1)"
      rhs="$(printf '%s\n' "$nhash" | awk -v n="$n" '$2 ~ n"$" {print $1}')"
      if [ "$lhs" = "$rhs" ]; then ok "一致 $node $n"; else no "不一致 $node ${n}（需要部署）"; bad=$((bad+1)); fi
    done
  done
  # SIP 端点重载 watcher：主控服务自己 sudo 不了，全靠它让新端点 / 改密生效（漏装时一切看着正常、端点却不生效）
  rhash="$(ssh -o ConnectTimeout=12 -o BatchMode=yes "$VPS" 'sha256sum /opt/simvoice/pjsip_reload.sh 2>/dev/null; systemctl is-enabled simvoice-pjsip-reload.path simvoice-pjsip-reload.timer 2>/dev/null; systemctl is-active simvoice-pjsip-reload.path simvoice-pjsip-reload.timer 2>/dev/null' 2>/dev/null)"
  if [ "$(printf '%s\n' "$rhash" | head -1 | cut -d' ' -f1)" = "$(shasum -a 256 "$SRV/pjsip_reload.sh" | cut -d' ' -f1)" ]; then ok "一致 pjsip_reload.sh"
  else no "不一致 pjsip_reload.sh（需要部署）"; bad=$((bad+1)); fi
  if [ "$(printf '%s\n' "$rhash" | tail -n +2 | grep -cxE 'enabled|active')" = 4 ]; then ok "SIP 端点重载 watcher（path + timer）已启用、在运行"
  else no "SIP 端点重载 watcher 没启用或没在运行（simvoice-pjsip-reload.path / .timer）"; fi
  dhash="$(ssh -o ConnectTimeout=12 -o BatchMode=yes "$VPS" 'sha256sum /etc/asterisk/simvoice-app-dialplan.conf 2>/dev/null' 2>/dev/null | cut -d' ' -f1)"
  if [ "$dhash" = "$(shasum -a 256 "$ROOT/vps/etc-asterisk/simvoice-app-dialplan.conf" | cut -d' ' -f1)" ]; then ok "一致 US1 simvoice-app-dialplan.conf"
  else no "不一致 US1 simvoice-app-dialplan.conf（需要部署）"; bad=$((bad+1)); fi
  # 网页版静态文件：本机 vps/h5 与线上根目录逐字节一致。
  h5hash="$(ssh -o ConnectTimeout=12 -o BatchMode=yes "$VPS" "cd $WEB_ROOT && sha256sum index.html app.css app.js 2>/dev/null" 2>/dev/null)"
  for f in index.html app.css app.js; do
    lhs="$(shasum -a 256 "$ROOT/vps/h5/$f" 2>/dev/null | cut -d' ' -f1)"
    rhs="$(printf '%s\n' "$h5hash" | awk -v n="$f" '$2==n{print $1}')"
    if [ -z "$lhs" ]; then no "本机缺 vps/h5/$f"
    elif [ "$lhs" = "$rhs" ]; then ok "一致 网页版 $f"
    else no "不一致 网页版 ${f}（本机 ≠ VPS，需要部署）"; bad=$((bad+1)); fi
  done
  # vendor（JsSIP 等）也要比：deploy_h5.sh 不传它们，版本对不上时网页会静默用旧库。
  lvh="$(cd "$ROOT/vps/h5" && find vendor -type f | sort | xargs shasum -a 256 2>/dev/null | shasum -a 256 | cut -d' ' -f1)"
  rvh="$(ssh -o ConnectTimeout=12 -o BatchMode=yes "$VPS" "cd $WEB_ROOT && find vendor -type f 2>/dev/null | sort | xargs sha256sum 2>/dev/null | sha256sum | cut -d' ' -f1" 2>/dev/null)"
  if [ -n "$lvh" ] && [ "$lvh" = "$rvh" ]; then ok "一致 网页版 vendor"
  else wr "网页版 vendor 与线上不一致（JsSIP 等静态库，需要时手动上传）"; fi
else
  no "SSH 不可达 ${VPS}（检查网络 / 密钥）"
fi

# -----------------------------------------------------------------------------
section "6. VPS 单元活性 与 HTTPS 接口"
if ssh -o ConnectTimeout=12 -o BatchMode=yes "$VPS" true 2>/dev/null; then
  for u in simvoice.service simvoice-transcribe.timer simvoice-tgnotify.timer simvoice-recording-cleanup.timer; do
    st="$(ssh -o ConnectTimeout=12 -o BatchMode=yes "$VPS" "systemctl is-active $u 2>/dev/null; systemctl is-enabled $u 2>/dev/null" 2>/dev/null | tr '\n' '/')"
    # 原来用 `*active*` 匹配，`inactive/dead` 里也含 "active" 子串 → 假的 PASS。
    # 现在只认「以 active/ 开头」这个精确形态（st 形如 active/enabled/）。
    case "$u" in
      *.timer) case "$st" in active/*) ok "$u  ($st)";; *) wr "$u  ($st)";; esac ;;
      *)       case "$st" in active/*) ok "$u  ($st)";; *) no "$u  ($st)";; esac ;;
    esac
  done
fi
code="$(curl -s -o /dev/null -w '%{http_code}' -m 12 "$API_URL" 2>/dev/null)"
case "$code" in
  401) ok "HTTPS 接口可达（401＝需鉴权，属正常）" ;;
  426) wr "HTTPS 要求升级协议（426）" ;;
  000|"") no "HTTPS 接口不可达（${API_URL}）" ;;
  *)   wr "HTTPS 返回 ${code}（预期 401）" ;;
esac

# -----------------------------------------------------------------------------
printf '\n\033[1m== 汇总 ==\033[0m\n'
printf '  PASS %d    WARN %d    FAIL %d\n' "$PASS" "$WARN" "$FAIL"
if [ "$FAIL" -gt 0 ]; then
  printf '  \033[31m存在 FAIL，需处理后再继续。\033[0m\n'; exit 1
fi
printf '  \033[32m三端状态正常。\033[0m\n'
