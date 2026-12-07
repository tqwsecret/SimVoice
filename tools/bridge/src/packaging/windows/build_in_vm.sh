#!/bin/bash
# 在 Parallels 的 Windows 虚拟机里用系统自带的 csc 编译，输出 tools/bridge/bin/SimVoice 辅助工具.exe（虚拟机里编译用的名字仍是 SimVoiceBridge-Windows.exe）。
# 编译成 AnyCPU：x64 和 ARM 的 Windows 都能运行，只需要系统自带的 .NET Framework 4。
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
BRIDGE="$(cd "$HERE/../.." && pwd)"
VM="${VM:-Windows 11}"
PRL="/Applications/Parallels Desktop.app/Contents/MacOS/prlctl"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# 图标：PNG 直接放进 ICO，Windows Vista 起都支持
python3 -I - "$HERE/../synology/icon.png" "$WORK/app.ico" <<'PY'
import struct, subprocess, sys, tempfile, os
source, output = sys.argv[1:3]
images = []
for size in (256, 48, 32, 16):
    path = os.path.join(tempfile.gettempdir(), "simvoice-icon-%d.png" % size)
    subprocess.run(["sips", "-z", str(size), str(size), source, "--out", path], check=True, capture_output=True)
    images.append((size, open(path, "rb").read()))
    os.remove(path)
offset = 6 + 16 * len(images)
with open(output, "wb") as f:
    f.write(struct.pack("<HHH", 0, 1, len(images)))
    for size, data in images:
        f.write(struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(data), offset))
        offset += len(data)
    for _, data in images:
        f.write(data)
PY

cat > "$WORK/app.manifest" <<'XML'
<?xml version="1.0" encoding="utf-8"?>
<assembly manifestVersion="1.0" xmlns="urn:schemas-microsoft-com:asm.v1">
  <assemblyIdentity version="1.0.0.0" name="SimVoice.Bridge"/>
  <trustInfo xmlns="urn:schemas-microsoft-com:asm.v2">
    <security><requestedPrivileges><requestedExecutionLevel level="asInvoker" uiAccess="false"/></requestedPrivileges></security>
  </trustInfo>
  <application xmlns="urn:schemas-microsoft-com:asm.v3">
    <windowsSettings><dpiAware xmlns="http://schemas.microsoft.com/SMI/2005/WindowsSettings">true</dpiAware></windowsSettings>
  </application>
</assembly>
XML

cp "$HERE/SimVoiceBridge.cs" "$WORK/"
# 测速用的服务器列表从统一配置生成
python3 "$BRIDGE/../../../vps/scripts/configure.py" speed-servers csharp > "$WORK/Servers.generated.cs"
# 经 Parallels 共享目录把源码交给虚拟机。
SHARE="$HOME/Downloads/simvoice-win-build"
mkdir -p "$SHARE"
cp "$WORK/SimVoiceBridge.cs" "$WORK/Servers.generated.cs" "$WORK/app.ico" "$WORK/app.manifest" "$SHARE/"
# prlctl exec 会丢掉引号，所以把命令写成批处理文件再运行。
cat > "$SHARE/build.cmd" <<'CMD'
@echo off
set B=C:\simvoice-build
if not exist %B% mkdir %B%
copy /Y \\Mac\Home\Downloads\simvoice-win-build\* %B%\ >nul
cd /d %B%
%WINDIR%\Microsoft.NET\Framework64\v4.0.30319\csc.exe /nologo /target:winexe /platform:anycpu /optimize+ /codepage:65001 /out:SimVoiceBridge-Windows.exe /win32icon:app.ico /win32manifest:app.manifest /r:System.dll,System.Core.dll,System.Drawing.dll,System.Windows.Forms.dll,System.Management.dll,System.Web.Extensions.dll,System.Security.dll SimVoiceBridge.cs Servers.generated.cs
if errorlevel 1 (echo COMPILE_FAILED & exit /b 1)
copy /Y SimVoiceBridge-Windows.exe \\Mac\Home\Downloads\simvoice-win-build\ >nul
echo BUILT
CMD
perl -pi -e 's/\n/\r\n/' "$SHARE/build.cmd"
"$PRL" exec "$VM" cmd /c '\\Mac\Home\Downloads\simvoice-win-build\build.cmd' 2>&1 | iconv -f GBK -t UTF-8 2>/dev/null || true
mkdir -p "$BRIDGE/../bin"
cp "$SHARE/SimVoiceBridge-Windows.exe" "$BRIDGE/../bin/SimVoice 辅助工具.exe"
rm -rf "$SHARE"
ls -l "$BRIDGE/../bin/SimVoice 辅助工具.exe"
