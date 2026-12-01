#!/bin/sh
# 由 root 的 simvoice-pjsip-reload.service 运行（.path 看到配置目录变化时、.timer 每 5 分钟）：
# 主控渲染的 SIP 端点配置比「上次成功重载」新，就 pjsip reload；Asterisk 回了成功才更新时间戳。
# 失败不更新时间戳，下一次（最多 5 分钟后）自动再试。主控看这个时间戳判断配置是否真的生效。
# 时间戳放在被监视的目录之外，免得写它又触发 .path。
D=/var/lib/simvoice/asterisk
S=/var/lib/simvoice-pjsip
M=$S/reloaded
mkdir -p "$S" && chmod 755 "$S"
if [ -f "$M" ] && [ -z "$(find "$D" -maxdepth 1 -name 'simvoice-*.conf' -newer "$M" | head -1)" ]; then
    exit 0   # 没有比上次成功重载更新的配置
fi
sleep 2      # 主控连续写几个文件：等写完再重载一次
touch "$M.new"   # 记重载开始时间：重载期间又写的文件会比它新，下次还会重载
out="$(/usr/sbin/asterisk -rx 'pjsip reload' 2>&1)" || { echo "pjsip reload failed: $out"; exit 1; }
# 每个模块都要明确「reloaded successfully」：有一行不是（失败、排队、正在重载……）就算没成功，下次再试
echo "$out" | grep -q "^Module 'res_pjsip.so' reloaded successfully" || { echo "pjsip reload not confirmed: $out"; exit 1; }
bad="$(echo "$out" | grep -v '^[[:space:]]*$' | grep -v "reloaded successfully\.\?$")"
[ -z "$bad" ] || { echo "pjsip reload partly failed: $bad"; exit 1; }
# 配置写错时 Asterisk 会保留旧对象、照样回成功：再核对配置里的每个端点都已加载
want="$(awk '/^\[/{name=$0; gsub(/[][]/,"",name)} /^type=endpoint/{print name}' "$D"/simvoice-*.conf 2>/dev/null | sort -u)"
have="$(/usr/sbin/asterisk -rx 'pjsip show endpoints' 2>/dev/null | awk '$1=="Endpoint:"{print $2}' | sort -u)"
missing="$(comm -23 "$(printf '%s\n' "$want" > "$S/want"; echo "$S/want")" "$(printf '%s\n' "$have" > "$S/have"; echo "$S/have")" | grep -v '^$')"
rm -f "$S/want" "$S/have"
[ -z "$missing" ] || { echo "endpoints not loaded after reload: $(echo $missing)"; exit 1; }
mv -f "$M.new" "$M"
chmod 644 "$M"
echo "pjsip reloaded"
