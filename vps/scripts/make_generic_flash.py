#!/usr/bin/env python3
"""Air8000W 的 config.lua，以及给外部用户的「一体烧录包」（底层固件 + 脚本 + 通用身份打成一个 .soc）。

用法：
    python3 vps/scripts/make_generic_flash.py air8000w --write-config   # 写 air/8000-china/config.lua（Luatools 项目方式烧录用）
    python3 vps/scripts/make_generic_flash.py china --check              # 只检查统一配置是否齐全
    python3 vps/scripts/make_generic_flash.py china                      # 生成 build/flash/simvoice-generic-Air780EHV.soc
    python3 vps/scripts/make_generic_flash.py air8000w                   # 生成 air/Air8000W-出厂烧录.soc（新买的空板子烧这一个就行）

通用包里的 SIP 用户名/密码留空：设备认领后由服务器通过心跳自动下发。
包内含共享设备密钥，只能点对点发给内测用户，不要公开、不要提交。
"""
import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CLI = "/Applications/Luatools.app/Contents/Resources/luatos-cli"
sys.path.insert(0, str(ROOT / "vps" / "scripts"))
import configure  # noqa: E402


def run(*command):
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout


def add_script_file(soc, script_bin):
    """把 script.bin 作为单独文件放进 .soc（7z 包）。

    Luatools「使用量产文件刷机」只按 info.json 的 script.file 找包里的 script.bin 来烧脚本区；
    soc combine 注入到 luatos.binpkg 的那段（flex_combine）它不烧（2026-12-07 真板实测：
    只烧了 bootloader / ap / cp 三段，板子还跑旧脚本）。两样都留：flash-plan 认 binpkg，Luatools 认 script.bin。
    """
    seven = shutil.which("7zz") or shutil.which("7z")
    if not seven:
        raise SystemExit("找不到 7-Zip（brew install sevenzip）：烧录包里必须单独放 script.bin，否则 Luatools 不烧脚本")
    folder = Path(tempfile.mkdtemp(prefix="simvoice-script-"))
    try:
        shutil.copy(script_bin, folder / "script.bin")
        subprocess.run([seven, "a", "-t7z", str(Path(soc).resolve()), "script.bin"], cwd=folder,
                       check=True, capture_output=True, text=True)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    listing = run(CLI, "soc", "files", str(soc))
    if "script.bin" not in listing.split():
        raise SystemExit("烧录包里没有 script.bin，Luatools 会漏烧脚本")


# Air8000W（只走 Wi‑Fi）：接口地址和共享设备密钥沿用大陆板的统一配置，其余按新板单独定。
# 只带这套脚本实际用到的配置项，不把旧板的通知渠道密钥（SMTP/Telegram 等）带进新包。
AIR8000W = {
    "from": "china",
    "scripts": "8000-china",
    "soc": "LuatOS-SoC_V2056_Air8000_13.soc",
    "model": "Air8000W",
    "keep": ["APP_API_URL", "APP_DEVICE_TOKEN", "SIP_SERVER", "SIP_PORT", "SIP_TARGET", "SIP_RTP_PORT",
             "SIP_AUDIO_TIMEOUT_MS", "SIP_RING_TIMEOUT_MS", "SNTP_INTERVAL", "APP_RELAY_URL"],
    "defaults": {
        "APP_SMS_ENABLE": True, "SIP_ENABLE": True, "BOOT_NOTIFY": False, "SIM_TYPE": "", "PIN_CODE": "",
        # Wi‑Fi 留空：开机自动开热点配网（SimVoice-<IMEI后4位>，密码 12345678）。
        "WIFI_SSID": "", "WIFI_PASSWORD": "", "WIFI_DNS": "",
        # 远程升级打开：主控按 IMEI 登记了升级包才会下发（vps/scripts/release_fota.py air8000w --publish --imei ...）。
        "FOTA_ENABLE": True, "FOTA_PROBE_ONCE": False,
        "BOARD_PROFILE": "air8000",
        # 国内板子：阿里云中转（地址 APP_RELAY_URL 沿用大陆板的统一配置）为主线路，直连美国主控为备用（api_route.lua）。
        "APP_RELAY_FIRST": True,
    },
}


def air8000w_values(config):
    """Air8000W 的 config.lua 内容：通用身份（SIP 凭据认领后下发）。烧录包、项目烧录、远程升级包共用这一份。"""
    source = dict(config["boards"][AIR8000W["from"]].get("lua") or {})
    values = {key: source[key] for key in AIR8000W["keep"] if key in source}
    values.update(AIR8000W["defaults"])
    values["APP_DEVICE_ID"] = "1"
    values["SIP_USERNAME"] = ""
    values["SIP_PASSWORD"] = ""
    return values


def write_air8000w_config(path, config, wifi_ssid=""):
    """写 config.lua（权限 600），不打印内容。给了 wifi_ssid 就预置家里 Wi‑Fi（密码读环境变量 XD_WIFI_PASSWORD）。"""
    values = air8000w_values(config)
    if wifi_ssid:
        import os
        values["WIFI_SSID"] = wifi_ssid
        values["WIFI_PASSWORD"] = os.environ.get("XD_WIFI_PASSWORD", "")
        values["VOICE_RELAY_DEFAULT"] = True   # 家用包：主控第一次见到它就自动勾「经阿里云中转」
    token = values.get("APP_DEVICE_TOKEN")
    if not isinstance(token, str) or len(token) < 32:
        raise SystemExit("统一配置里缺少设备共享密钥，先运行 import-boards / import-server")
    path.write_text(configure.render_lua("generic", values), encoding="utf-8")
    path.chmod(0o600)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("board", nargs="?", default="china", choices=["china", "canada", "air8000w"])
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--write-config", action="store_true", help="只给 air8000w：写脚本目录里的 config.lua")
    parser.add_argument("--wifi-ssid", default="", help="只给 air8000w：预置家里 Wi‑Fi，密码从环境变量 XD_WIFI_PASSWORD 读；输出文件名带 SSID")
    args = parser.parse_args()
    config = configure.load_config()
    if args.write_config:
        if args.board != "air8000w":
            raise SystemExit("--write-config 只用于 air8000w（旧板用 configure.py write-boards）")
        target = ROOT / "air" / AIR8000W["scripts"] / "config.lua"
        write_air8000w_config(target, config, args.wifi_ssid)
        print("已写入 %s（权限 600，内容不显示）。Luatools 项目方式：底层固件选 air/%s，脚本目录选 air/%s/。"
              % (target.relative_to(ROOT), AIR8000W["soc"], AIR8000W["scripts"]))
        return
    if args.board == "air8000w":
        values = air8000w_values(config)
        board = {"scripts": AIR8000W["scripts"], "soc": AIR8000W["soc"], "model": AIR8000W["model"]}
        if args.wifi_ssid:
            import os
            password = os.environ.get("XD_WIFI_PASSWORD", "")
            if not (1 <= len(args.wifi_ssid.encode()) <= 32 and (password == "" or 8 <= len(password) <= 63)):
                raise SystemExit("Wi‑Fi 名称要 1–32 字节，密码要空或 8–63 位")
            values["WIFI_SSID"] = args.wifi_ssid
            values["WIFI_PASSWORD"] = password
            values["VOICE_RELAY_DEFAULT"] = True   # 家用包：主控第一次见到它就自动勾「经阿里云中转」
            board["model"] = "%s-%s" % (AIR8000W["model"], "".join(c for c in args.wifi_ssid if c.isalnum()) or "wifi")
    else:
        board = dict(config["boards"][args.board])
        board["scripts"] = configure.BOARD_FOLDERS[args.board][0][0]
        values = dict(board.get("lua") or {})
        values["BOARD_PROFILE"] = configure.BOARD_FOLDERS[args.board][0][1]
    if not values:
        raise SystemExit("统一配置里没有这块板的 config 内容：先运行 python3 vps/scripts/configure.py import-boards")
    token = values.get("APP_DEVICE_TOKEN")
    if not isinstance(token, str) or len(token) < 32:
        raise SystemExit("统一配置里缺少设备共享密钥，先运行 import-boards / import-server")
    if args.check:
        print("配置齐全：%s，%d 项；可以生成通用烧录包。" % (args.board, len(values)))
        return
    if not Path(CLI).exists():
        raise SystemExit("找不到 Luatools：%s" % CLI)
    soc_file = ROOT / "air" / board["soc"]
    if not soc_file.exists():
        raise SystemExit("找不到底层固件：%s" % soc_file.relative_to(ROOT))
    # 通用身份：设备号只是事件前缀，真实身份由 IMEI + 共享密钥解析；SIP 凭据等认领后下发。
    values["APP_DEVICE_ID"] = "1"
    values["SIP_USERNAME"] = ""
    values["SIP_PASSWORD"] = ""
    with tempfile.TemporaryDirectory(prefix="simvoice-generic-") as folder:
        work = Path(folder)
        scripts = work / "scripts"
        shutil.copytree(ROOT / "air" / board["scripts"], scripts,
                        ignore=shutil.ignore_patterns("config.lua"))
        config_file = scripts / "config.lua"
        config_file.write_text(configure.render_lua("generic", values), encoding="utf-8")
        config_file.chmod(0o600)
        run(CLI, "build", "filesystem", "--src", str(scripts), "--luac", "--output", str(work / "script.bin"))
        # 把脚本注入原厂固件的脚本区（soc combine）：输出仍是原厂的 7z 格式，Luatools 能直接烧。
        # 不用 soc unpack + pack：pack 出来是不压缩的 zip（50 多 MB），luatos-cli 自己的 flash-plan 都不认。
        info = json.loads(run(CLI, "--format", "json", "soc", "info", str(soc_file)))
        script_addr = info["data"].get("script_addr") or info["data"].get("download", {}).get("script_addr")
        if not script_addr:
            raise SystemExit("读不到底层固件的脚本区地址")
        run(CLI, "soc", "combine", "--soc", str(soc_file), "--bin", str(work / "script.bin"),
            "--addr", str(script_addr), "-o", str(work / "generic.soc"))
        plan = json.loads(run(CLI, "--format", "json", "soc", "flash-plan", str(work / "generic.soc")))
        if plan.get("status") != "ok" or not plan["data"].get("contains_script"):
            raise SystemExit("生成的烧录包校验不过（flash-plan 没看到脚本）")
        add_script_file(work / "generic.soc", work / "script.bin")
        # Air8000W 的出厂包放在 air/ 下（用户要求，和底层固件放一起）；其它的放 build/flash/。
        if args.board == "air8000w" and not args.wifi_ssid:
            output = ROOT / "air" / "Air8000W-出厂烧录.soc"
        else:
            output = ROOT / "build" / "flash" / ("simvoice-generic-%s.soc" % board["model"])
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(work / "generic.soc", output)
        output.chmod(0o600)
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    print("通用烧录包：%s，%d 字节，sha256 %s" % (output.relative_to(ROOT), output.stat().st_size, digest))
    print("底层固件：%s" % board["soc"])
    print("包内含共享设备密钥：只点对点发给内测用户，不要公开。")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        message = (error.stderr or "").strip().splitlines()
        sys.exit("打包失败：%s" % (message[0][:200] if message else error.returncode))
