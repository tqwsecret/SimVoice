#!/usr/bin/env python3
"""给一块板打脚本升级包，并发布到主控。App 里的「更新脚本」下载的就是它。

用法（板子 = 烧在它上面的那个文件夹）：
    python3 vps/scripts/release_fota.py china                 # 国内 780（air/780-china）：只打包，确认能打出来
    python3 vps/scripts/release_fota.py china --publish       # 打包并发布到主控
    python3 vps/scripts/release_fota.py canada --publish      # 加拿大 780 普通版（air/780-canada）
    python3 vps/scripts/release_fota.py canada-usb --publish  # 加拿大 780 只走电脑版（air/780-canada-usb-only）
    python3 vps/scripts/release_fota.py air8000 --publish     # 所有 Air8000W 共用（通用身份，新板子不用登记 IMEI 也能升级）
    python3 vps/scripts/release_fota.py air8000 --publish --imei 86xxxxxxxxxxxxx   # 只发给这一台
    python3 vps/scripts/release_fota.py china --soc           # 另生成完整烧录包到 build/flash/（含凭据，不要外传）
    加 --local-config：直接用文件夹里的 config.lua（8000 烧录时预置过 Wi‑Fi 时要加，否则升级后 Wi‑Fi 会被冲掉）

Air8000W 用通用身份（共享设备密钥，SIP 凭据认领后存在设备里），升级包的 config.lua 与烧录用的是同一份，
由 make_generic_flash.py 生成；照样按 IMEI 登记，只发给指定的那台。

升级包里有这块板自己的 config.lua（身份和凭据），所以按 IMEI 单独发布，不按型号共用。
升级包只在系统临时目录打包，用完删除，不打印 config.lua 的内容。完整烧录包才会留在 build/flash/。
"""
import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CLI = "/Applications/Luatools.app/Contents/Resources/luatos-cli"
sys.path.insert(0, str(ROOT / "vps" / "scripts"))
import configure  # noqa: E402

import make_generic_flash  # noqa: E402

CONFIG = configure.load_config()
SERVER = CONFIG["api"]["admin_ssh"]
DATABASE = CONFIG["api"]["database"]
FIRMWARE_DIR = CONFIG["api"]["firmware_dir"]
BOARDS = CONFIG["boards"]


def run(*command, **options):
    return subprocess.run(command, check=True, capture_output=True, text=True, **options).stdout


def validate_scripts(scripts, regenerated_config=False):
    """发布前校验：必须有 config.lua、不能有子目录、关键模块齐全。
    以前直接打包目录，config.lua 被 .gitignore 忽略时可能打出没身份的残废包。"""
    if not scripts.is_dir():
        raise SystemExit("脚本目录不存在：%s" % scripts)
    subs = [p.name for p in scripts.iterdir() if p.is_dir()]
    if subs:
        raise SystemExit("脚本目录里有子目录，Luatools 会展开导致烧录失败：%s" % ", ".join(subs))
    required = ["main.lua", "board_profile.lua", "server_ca.lua", "app_sms.lua", "net_manager.lua", "api_route.lua", "relay_ca.lua",
                "voice_bridge.lua", "usb_bridge.lua", "sim_policy.lua", "wifi_link.lua",
                "log_tap.lua", "log_upload.lua", "config.lua"]
    missing = [name for name in required if not (scripts / name).is_file()]
    if missing:
        raise SystemExit("脚本目录缺少必需文件：%s" % ", ".join(missing))
    count = len(list(scripts.glob("*.lua")))
    if count < 25:
        raise SystemExit("脚本文件只有 %d 个，明显不完整（正常 30 个左右）" % count)
    if regenerated_config and not (scripts / "config.lua").is_file():
        raise SystemExit("重新生成 config.lua 失败")


def build(board, work):
    """script.bin 放进底层固件 .soc，再打成只含脚本的升级包。输出里没有脚本内容。"""
    scripts = ROOT / "air" / board["scripts"]
    if board.get("generic") and not board.get("local_config"):
        # Air8000W：脚本目录复制到临时目录，config.lua 按统一配置重新生成，保证和烧录的一致。
        # 烧录时预置过 Wi‑Fi 的板子要用 --local-config：重新生成的 config 不带 Wi‑Fi，升级后板子会掉线。
        copy = work / "scripts"
        shutil.copytree(scripts, copy, ignore=shutil.ignore_patterns("config.lua"))
        make_generic_flash.write_air8000w_config(copy / "config.lua", CONFIG)
        scripts = copy
    validate_scripts(scripts, regenerated_config=bool(board.get("generic") and not board.get("local_config")))
    soc_dir = work / "soc"
    run(CLI, "build", "filesystem", "--src", str(scripts), "--luac", "--output", str(work / "script.bin"))
    run(CLI, "soc", "unpack", str(ROOT / "air" / board["soc"]), "--output", str(soc_dir))
    shutil.copy(work / "script.bin", soc_dir / "script.bin")
    run(CLI, "soc", "pack", "--dir", str(soc_dir), "-o", str(work / "new.soc"))
    run(CLI, "fota", "build", "--script-only", "--new", str(work / "new.soc"), "-o", str(work / "update.sota"))
    return work / "update.sota"


def flash_soc(board, work):
    """完整烧录包：和出厂包一样用 soc combine 把 script.bin 注入原厂 7z 包，再用 flash-plan 校验。
    （new.soc 是 soc pack 出来的不压缩 zip，只给 fota build 当输入，Luatools 烧不了。）"""
    soc_file = ROOT / "air" / board["soc"]
    info = json.loads(run(CLI, "--format", "json", "soc", "info", str(soc_file)))
    addr = info["data"].get("script_addr") or info["data"].get("download", {}).get("script_addr")
    if not addr:
        raise SystemExit("读不到底层固件的脚本区地址")
    out = work / "flash.soc"
    run(CLI, "soc", "combine", "--soc", str(soc_file), "--bin", str(work / "script.bin"), "--addr", str(addr),
        "-o", str(out))
    plan = json.loads(run(CLI, "--format", "json", "soc", "flash-plan", str(out)))
    if plan.get("status") != "ok" or not plan["data"].get("contains_script"):
        raise SystemExit("完整烧录包校验不过（flash-plan 没看到脚本）")
    make_generic_flash.add_script_file(out, work / "script.bin")
    return out


def verify_remote(package, name, expected):
    """发布后回读远端 sha256：上传被截断/放错目录时立刻失败，别让板子下到坏包。"""
    output = run("ssh", SERVER, "sha256sum %s/%s" % (FIRMWARE_DIR, name)).strip()
    remote = output.split()[0] if output else ""
    local = hashlib.sha256(package.read_bytes()).hexdigest()
    if remote != expected or remote != local:
        raise SystemExit("发布后校验失败：远端 %s，本地 %s（包名 %s）" % (remote[:12] or "空", local[:12], name))


def publish(board, version, package, imei=None, shared_model=None):
    """imei：按这台设备单独发布（包里有它自己的身份）。shared_model：按型号共用（通用身份，所有同型号新板都能升级），
    同时清掉同平台按 IMEI 单独登记的旧条目，让这些板子也跟共用包走。"""
    if shared_model:
        return publish_shared(board, version, package, shared_model)
    if imei is None:
        imei = run("ssh", SERVER, "sqlite3 %s 'SELECT imei FROM device WHERE id=%d'" % (DATABASE, board["device"])).strip()
    if not re.fullmatch(r"[0-9]{15}", imei):
        raise SystemExit("主控上读不到这块板的 IMEI")
    name = "fw_%s_%s.sota" % (version, imei)
    entry = dict(version=version, file=name, sha256=hashlib.sha256(package.read_bytes()).hexdigest(),
                 firmware_name=board.get("firmware_name") or "air780e_forwarder_LuatOS-SoC_%s" % board["model"],
                 dtmf_core=board["dtmf_core"])
    if board.get("platform"):
        entry["platform"] = board["platform"]
    run("scp", "-q", str(package), "%s:%s/%s.tmp" % (SERVER, FIRMWARE_DIR, name))
    # 先核对上传的临时包，确认无误后才原子替换清单（清单一旦切了，板子就可能开始下载）。
    verify_remote(package, name + ".tmp", entry["sha256"])
    # 先放好包，最后才原子替换清单：服务器任何时候看到的都是完整状态。
    script = """
import json, os, sys
folder, name, imei, entry = sys.argv[1], sys.argv[2], sys.argv[3], json.loads(sys.argv[4])
target = os.path.join(folder, name)
os.replace(target + ".tmp", target)
owner = os.stat(folder)
os.chown(target, owner.st_uid, owner.st_gid)
os.chmod(target, 0o600)
path = os.path.join(folder, "manifest.json")
with open(path, encoding="utf-8") as source:
    manifest = json.load(source)
manifest.setdefault("devices", {})[imei] = entry
with open(path + ".tmp", "w", encoding="utf-8") as output:
    json.dump(manifest, output, indent=2)
os.chown(path + ".tmp", owner.st_uid, owner.st_gid)
os.chmod(path + ".tmp", 0o600)
os.replace(path + ".tmp", path)
"""
    subprocess.run(["ssh", SERVER, "python3", "-", FIRMWARE_DIR, name, imei, "'%s'" % json.dumps(entry)],
                   input=script, text=True, check=True, capture_output=True)
    verify_remote(package, name, entry["sha256"])
    print("已发布 %s：%s，%d 字节" % (version, name, package.stat().st_size))


def publish_shared(board, version, package, model):
    name = "fw_%s_%s.sota" % (version, model)
    entry = dict(version=version, file=name, sha256=hashlib.sha256(package.read_bytes()).hexdigest(),
                 firmware_name=board["firmware_name"], dtmf_core=board["dtmf_core"], platform=board["platform"])
    run("scp", "-q", str(package), "%s:%s/%s.tmp" % (SERVER, FIRMWARE_DIR, name))
    verify_remote(package, name + ".tmp", entry["sha256"])
    script = """
import json, os, sys
folder, name, model, entry = sys.argv[1], sys.argv[2], sys.argv[3], json.loads(sys.argv[4])
target = os.path.join(folder, name)
os.replace(target + ".tmp", target)
owner = os.stat(folder)
os.chown(target, owner.st_uid, owner.st_gid)
os.chmod(target, 0o600)
path = os.path.join(folder, "manifest.json")
with open(path, encoding="utf-8") as source:
    manifest = json.load(source)
manifest.setdefault("packages", {})[model] = entry
devices = manifest.get("devices") or {}
dropped = [k for k, v in devices.items() if isinstance(v, dict) and v.get("platform") == entry["platform"]]
for k in dropped:
    devices.pop(k)
with open(path + ".tmp", "w", encoding="utf-8") as output:
    json.dump(manifest, output, indent=2)
os.chown(path + ".tmp", owner.st_uid, owner.st_gid)
os.chmod(path + ".tmp", 0o600)
os.replace(path + ".tmp", path)
print(len(dropped))
"""
    result = subprocess.run(["ssh", SERVER, "python3", "-", FIRMWARE_DIR, name, model, "'%s'" % json.dumps(entry)],
                            input=script, text=True, check=True, capture_output=True)
    verify_remote(package, name, entry["sha256"])
    print("已发布 %s 共用包：%s，%d 字节；清掉按 IMEI 单独登记的 %s 条" % (model, name, package.stat().st_size, result.stdout.strip()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("board", choices=["canada", "canada-usb", "china", "air8000"])
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--soc", action="store_true")
    parser.add_argument("--imei", help="air8000：只发给这一台（包里用文件夹里的身份时用）；不填 = 发布成所有 Air8000W 共用的包")
    parser.add_argument("--local-config", action="store_true",
                        help="air8000：直接用文件夹里的 config.lua（烧录时预置了 Wi‑Fi 的板子必须用这个）")
    parser.add_argument("--bsp", default="Air8000",
                        help="air8000：开机日志 BOARD 行里的 bsp 值，用来拼 firmware_name（默认 Air8000）")
    args = parser.parse_args()
    if args.board == "air8000":
        spec = make_generic_flash.AIR8000W
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", args.bsp):
            raise SystemExit("--bsp 格式不对")
        board = {"scripts": spec["scripts"], "soc": spec["soc"], "model": spec["model"], "generic": True,
                 "dtmf_core": False, "platform": "air8000",
                 "firmware_name": "air8000w_forwarder_LuatOS-SoC_%s" % args.bsp,
                 "local_config": args.local_config}
        if args.imei and not re.fullmatch(r"[0-9]{15}", args.imei):
            raise SystemExit("--imei 要 15 位数字")
        if args.local_config and args.publish and not args.imei:
            raise SystemExit("--local-config 的包带着文件夹里的配置，只能配合 --imei 发给单独一台")
    else:
        # 780：身份和凭据来自统一配置里登记的那块板，脚本来自它烧的那个文件夹。
        key, folder = {"canada": ("canada", "780-canada"), "canada-usb": ("canada", "780-canada-usb-only"),
                       "china": ("china", "780-china")}[args.board]
        board = dict(BOARDS[key], scripts=folder)
    main_lua = (ROOT / "air" / board["scripts"] / "main.lua").read_text(encoding="utf-8")
    version = re.search(r'^VERSION = "(\d+\.\d+\.\d+)"', main_lua, re.M).group(1)
    with tempfile.TemporaryDirectory(prefix="simvoice-fota-") as folder:
        package = build(board, Path(folder))
        if args.soc:
            output = ROOT / "build" / "flash" / ("simvoice-%s-%s.soc" % (board["scripts"], version))
            output.parent.mkdir(parents=True, exist_ok=True)
            for old in output.parent.glob("simvoice-%s-*.soc" % board["scripts"]):
                old.unlink()  # 只留最新版本
            shutil.copy(flash_soc(board, Path(folder)), output)
            output.chmod(0o600)
            print("完整烧录包：%s，%d 字节" % (output.relative_to(ROOT), output.stat().st_size))
        if args.publish:
            if args.board == "air8000":
                publish(board, version, package, imei=args.imei, shared_model=None if args.imei else spec["model"])
            else:
                publish(board, version, package)
        else:
            print("打包成功：%s %s，%d 字节（未发布）" % (args.board, version, package.stat().st_size))


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        # 只显示第一行错误，避免工具输出里带出配置内容。
        message = (error.stderr or "").strip().splitlines()
        sys.exit("打包或发布失败：%s" % (message[0][:200] if message else error.returncode))
