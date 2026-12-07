#!/usr/bin/env python3
"""打群晖套件 tools/bridge/bin/SimVoiceBridge-synology.spk。纯 Python 脚本，所有机型通用。"""
import io
import re
import tarfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
BRIDGE = HERE.parent.parent
VERSION = re.search(r'^VERSION = "(.+)"', (BRIDGE / "simvoice_bridge.py").read_text(encoding="utf-8"), re.M).group(1)
INFO = f'''package="SimVoiceBridge"
version="{VERSION}-0001"
os_min_ver="7.0-40000"
displayname="SimVoice Bridge"
description="Lets a USB-connected SimVoice gateway use this NAS's network."
maintainer="SimVoice"
arch="noarch"
install_dep_packages="Python3.9"
startable="yes"
thirdparty="yes"
silent_install="yes"
silent_upgrade="yes"
'''
START_STOP = '''#!/bin/sh
# 套件启动和停止。串口权限不够时，日志里会一直显示找不到板子，见 README。
PID="/var/packages/SimVoiceBridge/var/bridge.pid"
LOG="/var/packages/SimVoiceBridge/var/bridge.log"
TARGET="/var/packages/SimVoiceBridge/target"
PYTHON="$(command -v python3 || echo /var/packages/Python3.9/target/usr/bin/python3)"
running() { [ -f "$PID" ] && kill -0 "$(cat "$PID")" 2>/dev/null; }
case "$1" in
    start)
        running && exit 0
        nohup "$PYTHON" "$TARGET/simvoice_bridge.py" >> "$LOG" 2>&1 &
        echo $! > "$PID"
        ;;
    stop)
        running && kill "$(cat "$PID")"
        rm -f "$PID"
        ;;
    status)
        running && exit 0
        exit 3
        ;;
    *) exit 1 ;;
esac
exit 0
'''


def add(tar, name, data, mode=0o644):
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = mode
    info.mtime = int(time.time())
    tar.addfile(info, io.BytesIO(data))


def main():
    package = io.BytesIO()
    with tarfile.open(fileobj=package, mode="w:gz") as tar:
        add(tar, "simvoice_bridge.py", (BRIDGE / "simvoice_bridge.py").read_bytes())
        add(tar, "simvoice_sync.py", (BRIDGE / "simvoice_sync.py").read_bytes())
    output = BRIDGE.parent / "bin" / "SimVoiceBridge-synology.spk"
    output.parent.mkdir(exist_ok=True)
    empty = b"#!/bin/sh\nexit 0\n"
    with tarfile.open(output, "w") as spk:
        add(spk, "INFO", INFO.encode())
        add(spk, "package.tgz", package.getvalue())
        add(spk, "conf/privilege", b'{"defaults":{"run-as":"package"}}\n')
        add(spk, "conf/resource", b'{}\n')
        add(spk, "PACKAGE_ICON.PNG", (HERE / "icon.png").read_bytes())
        add(spk, "scripts/start-stop-status", START_STOP.encode(), 0o755)
        for name in ("preinst", "postinst", "preuninst", "postuninst", "preupgrade", "postupgrade"):
            add(spk, "scripts/" + name, empty, 0o755)
    print(output)


if __name__ == "__main__":
    main()
