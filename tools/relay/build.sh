#!/bin/bash
# 编译 Windows 版 + Linux 版 SimVoice 阿里云中转（北京）：bash tools/relay/build.sh → build/relay/SimVoiceRelay.exe
set -euo pipefail
cd "$(dirname "$0")"
OUT=../../build/relay
mkdir -p "$OUT"
go vet ./...
GOOS=windows GOARCH=amd64 go vet ./...
# 把 manifest（管理员 + 新版控件）编进 exe
go run github.com/akavel/rsrc@v0.10.2 -manifest node.manifest -arch amd64 -o rsrc_windows_amd64.syso
GOOS=windows GOARCH=amd64 go build -trimpath -ldflags "-s -w -H windowsgui" -o "$OUT/SimVoiceRelay.exe" .
rm -f rsrc_windows_amd64.syso
# Linux 版（无窗口，systemd 跑 --background，见 install_linux.sh）
GOOS=linux GOARCH=amd64 CGO_ENABLED=0 go build -trimpath -ldflags "-s -w" -o "$OUT/simvoice-relay-linux-amd64" .
shasum -a 256 "$OUT/SimVoiceRelay.exe" "$OUT/simvoice-relay-linux-amd64"
