#!/bin/sh
# 群晖 DSM：开机自动运行。先在套件中心安装 Python 3。
# 用法（SSH 登录后）：sudo sh install_synology.sh          安装
#                     sudo sh install_synology.sh remove   卸载
set -eu
[ "$(id -u)" = "0" ] || { echo "请用 sudo 运行"; exit 1; }
FOLDER="/var/packages/simvoice-bridge"
SCRIPT="/usr/local/etc/rc.d/simvoice-bridge.sh"
SOURCE="$(cd "$(dirname "$0")/.." && pwd)/simvoice_bridge.py"

[ -x "$SCRIPT" ] && "$SCRIPT" stop || true
if [ "${1:-}" = "remove" ]; then
    rm -f "$SCRIPT"
    rm -rf "$FOLDER"
    echo "已卸载"
    exit 0
fi

PYTHON="$(command -v python3 || true)"
[ -n "$PYTHON" ] || { echo "没有 python3，请先在套件中心安装 Python 3"; exit 1; }
mkdir -p "$FOLDER"
cp "$SOURCE" "$FOLDER/simvoice_bridge.py"
cp "$(dirname "$SOURCE")/simvoice_sync.py" "$FOLDER/simvoice_sync.py"
cat > "$SCRIPT" <<SCRIPT
#!/bin/sh
# 群晖部分机型默认不加载 USB 串口驱动，这里按需加载。
load_drivers() {
    for module in usbserial cdc-acm; do
        [ -f "/lib/modules/\$module.ko" ] && insmod "/lib/modules/\$module.ko" 2>/dev/null || true
    done
}
case "\$1" in
    start)
        load_drivers
        nohup $PYTHON $FOLDER/simvoice_bridge.py >> $FOLDER/bridge.log 2>&1 &
        echo \$! > $FOLDER/bridge.pid
        ;;
    stop)
        [ -f $FOLDER/bridge.pid ] && kill "\$(cat $FOLDER/bridge.pid)" 2>/dev/null || true
        rm -f $FOLDER/bridge.pid
        ;;
esac
SCRIPT
chmod 755 "$SCRIPT"
"$SCRIPT" start
sleep 2
if ! ls /dev/ttyACM* >/dev/null 2>&1; then
    echo "没有看到 /dev/ttyACM 串口。如果板子已插好，说明这台群晖缺少 cdc-acm 驱动。"
    echo "把 uname -a 的结果和机型发给开发者。"
fi
echo "已安装并启动。日志：$FOLDER/bridge.log"
