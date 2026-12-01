#!/bin/bash
# 准备 Lua 5.3.6 的 luac（板子 LuatOS 是 Lua 5.3），给 check_all.sh 做语法检查和全局变量检查用。
# 从 lua.org 官方下载源码、核对 SHA-256、编译，放在 ~/Library/Caches/simvoice/lua-5.3.6/（不装进系统、不进项目目录）。
set -euo pipefail
DIR="$HOME/Library/Caches/simvoice"
SHA=fc5fd69bb8736323f026672b1b7235da613d7177e72558893a0bdcd320466d60
[ -x "$DIR/lua-5.3.6/src/luac" ] && { echo "已存在：$DIR/lua-5.3.6/src/luac"; exit 0; }
mkdir -p "$DIR" && cd "$DIR"
curl -fsSL -o lua-5.3.6.tar.gz https://www.lua.org/ftp/lua-5.3.6.tar.gz
echo "$SHA  lua-5.3.6.tar.gz" | shasum -a 256 -c -
tar xzf lua-5.3.6.tar.gz && rm lua-5.3.6.tar.gz
make -s -C lua-5.3.6 macosx >/dev/null
echo "完成：$DIR/lua-5.3.6/src/luac"
