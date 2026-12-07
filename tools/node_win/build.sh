#!/bin/bash
# 编译 Windows 版 SimVoice 阿里云中转（北京）：bash tools/node_win/build.sh → build/node_win/SimVoiceRelay.exe
set -euo pipefail
cd "$(dirname "$0")"
OUT=../../build/node_win
mkdir -p "$OUT"
go vet ./...
GOOS=windows GOARCH=amd64 go vet ./...
# 把 manifest（管理员 + 新版控件）编进 exe
go run github.com/akavel/rsrc@v0.10.2 -manifest node.manifest -arch amd64 -o rsrc_windows_amd64.syso
GOOS=windows GOARCH=amd64 go build -trimpath -ldflags "-s -w -H windowsgui" -o "$OUT/SimVoiceRelay.exe" .
rm -f rsrc_windows_amd64.syso
shasum -a 256 "$OUT/SimVoiceRelay.exe"
