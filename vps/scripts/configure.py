#!/usr/bin/env python3
"""统一配置工具：所有部署配置都来自 vps/config.local.jsonc。

  render                生成服务器、Asterisk、nginx、App 需要的配置
  get <键>              读取一个值，例如 get nodes.us1.host
  import-boards         把现有 config.lua 导入统一配置，不显示任何值
  write-boards [--check] 用统一配置生成 config.lua；--check 只比较不写入
  import-server         通过 SSH 把服务器 env 文件导入统一配置，不显示任何值
  speed-servers swift|csharp  输出桥接程序「线路测速」的服务器列表源码（编译时生成）
"""
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOCAL = ROOT / "vps" / "config.local.jsonc"
EXAMPLE = ROOT / "vps" / "config.example.jsonc"
BUILD = ROOT / "build"
TEMPLATES = {
    "vps/etc-asterisk/pjsip.conf.tmpl": "vps/etc-asterisk/pjsip.conf",
    "vps/etc-asterisk/http.conf.tmpl": "vps/etc-asterisk/http.conf",
    "vps/etc-asterisk/rtp.conf.tmpl": "vps/etc-asterisk/rtp.conf",
    "vps/etc-asterisk/simvoice-web.conf.tmpl": "vps/etc-asterisk/simvoice-web.conf",
    "vps/etc-asterisk/simvoice-web-us2.conf.tmpl": "vps/etc-asterisk/simvoice-web-us2.conf",
    "vps/etc-asterisk/simvoice-web-hk.conf.tmpl": "vps/etc-asterisk/simvoice-web-hk.conf",
    "vps/nginx/site.conf.tmpl": "vps/nginx/site.conf",
    "app/ios/ExportOptions.plist.tmpl": "app/ExportOptions.plist",
}
# 统一配置里登记的板子（boards 的键）→ air/ 下的脚本文件夹和板型（写进 config.lua 的 BOARD_PROFILE）。
# 同一块板可以有几个文件夹（加拿大：普通版、只走电脑版），用同一份身份和凭据。
# Air8000W 用通用身份，不在这里：config.lua 由 make_generic_flash.py air8000w --write-config 生成。
AIR = ROOT / "air"
BOARD_FOLDERS = {
    "canada": [("780-canada", "air780"), ("780-canada-usb-only", "air780_usb_only")],
    "china": [("780-china", "air780")],
}
PLACEHOLDER = re.compile(r"\{\{([A-Za-z0-9_.]+)\}\}")
LUA_LINE = re.compile(r"^\s*(?:[A-Za-z_][A-Za-z0-9_]*\.)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+?)\s*,?\s*(?:--.*)?$")
LUA_WRAPPERS = re.compile(r"^\s*(?:$|--|local\s+[A-Za-z_][A-Za-z0-9_]*\s*=\s*\{\s*\}\s*$|return\b|\}\s*$|[A-Za-z_][A-Za-z0-9_]*\s*=\s*\{\s*$)")


def load_config(path=None):
    path = Path(path) if path else (LOCAL if LOCAL.exists() else EXAMPLE)
    lines = [line for line in path.read_text(encoding="utf-8").splitlines()
             if not line.lstrip().startswith("//")]
    return json.loads("\n".join(lines))


def save_local(config):
    """导入时写回本地配置。注释会丢失，字段说明以模板为准。"""
    if LOCAL.exists():
        shutil.copy2(LOCAL, LOCAL.with_name("config.local.%s.bak" % time.strftime("%Y%m%d-%H%M%S")))
    text = "// 真实配置，已被 .gitignore 排除，不要发布。字段说明见 config.example.jsonc。\n"
    LOCAL.write_text(text + json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    LOCAL.chmod(0o600)


def lookup(config, dotted):
    value = config
    for part in dotted.split("."):
        value = value[part]
    return value


def fill(text, config, source):
    def replace(match):
        try:
            return str(lookup(config, match.group(1)))
        except (KeyError, TypeError):
            raise SystemExit("%s 用了不存在的配置项：%s" % (source, match.group(1)))
    return PLACEHOLDER.sub(replace, text)


def site_json(config):
    """服务器运行时读取的公开配置，不含密钥。"""
    nodes = config["nodes"]
    return dict(
        api_host=config["api"]["host"],
        voice_routes={name: node["host"] for name, node in nodes.items()},
        # 线路显示名：节点自己的域名第一段（主控这台按节点域名 speed_host，如 us.simvoice.top → US）。
        node_hosts={name: node["speed_host"] for name, node in nodes.items() if node.get("speed_host")},
        route_labels={name: (node.get("speed_host") or node["host"]).split(".")[0].upper() for name, node in nodes.items()},
        # 中转线路（阿里云 Windows 上的 tools/relay（SimVoice 国内节点））：{"cn": {"host": 中转 IP, "node": 背后的节点名}}
        voice_relay=config.get("voice_relay") or {},
        # "web": false 的节点（只跑 App/SIP、没配 nginx + 证书）不进网页版列表，
        # 否则网页会列出一个 wss 连不上的服务器。
        web_servers=[dict(host=node["host"], ws_path=node["ws_path"])
                     for node in nodes.values() if node.get("web", True)],
        retired_voice_hosts=config["retired_voice_hosts"],
        privacy_email=config["site"]["privacy_email"],
        apns_topic=config["ios"]["bundle_id"],
        node_sync_ssh=config["node_sync_ssh"],
        nginx_extension_conf=config["api"]["nginx_extension_conf"],
        sip_port=config["ports"]["sip"],
        stun_port=config["ports"]["stun"],
    )


def xcconfig(config):
    return "\n".join([
        "// 由 vps/scripts/configure.py 生成，不要手改。",
        "PRODUCT_BUNDLE_IDENTIFIER = %s" % config["ios"]["bundle_id"],
        "DEVELOPMENT_TEAM = %s" % config["ios"]["team_id"],
        "SIMVOICE_SERVER_HOST = %s" % config["api"]["host"],
        "SIMVOICE_ROUTE_SUFFIX = %s" % config["site"]["route_domain_suffix"],
        "SIMVOICE_LEGACY_HOST = %s" % config["site"]["legacy_app_host"],
        "SIMVOICE_PRIVACY_EMAIL = %s" % config["site"]["privacy_email"],
        "SIMVOICE_SIP_PORT = %s" % config["ports"]["sip"],
        # 后台静音音频保活：App Store 审核 2.5.4 不允许，上架构建必须为 NO
        "SIMVOICE_BACKGROUND_KEEPALIVE = %s" % ("YES" if config["ios"].get("background_keepalive") else "NO"),
        "",
    ])


def write(path, text, mode=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if mode:
        path.chmod(mode)


def render(config):
    for source, target in TEMPLATES.items():
        write(BUILD / target, fill((ROOT / source).read_text(encoding="utf-8"), config, source))
    write(BUILD / "vps/opt-simvoice/site_config.json",
          json.dumps(site_json(config), ensure_ascii=False, indent=2) + "\n")
    write(ROOT / "app/ios/Config.generated.xcconfig", xcconfig(config))
    written = 0
    for node, files in config.get("server_env", {}).items():
        for name, values in files.items():
            body = "".join("%s=%s\n" % item for item in values.items())
            write(BUILD / "vps/env" / node / name, body, 0o600)
            written += 1
    print("已生成 %d 个模板、site_config.json、App 配置和 %d 个 env 文件。" % (len(TEMPLATES), written))


def lua_literal(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if value is None:
        return "nil"
    if isinstance(value, dict) and "__lua__" in value:
        return value["__lua__"]
    text = str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return '"%s"' % text


def parse_lua_value(raw):
    if raw in ("true", "false"):
        return raw == "true"
    if raw == "nil":
        return None
    if re.fullmatch(r"-?\d+", raw):
        return int(raw)
    if re.fullmatch(r"-?\d+\.\d+", raw):
        return float(raw)
    match = re.fullmatch(r'"((?:[^"\\]|\\.)*)"|\'((?:[^\'\\]|\\.)*)\'', raw)
    if match:
        text = match.group(1) if match.group(1) is not None else match.group(2)
        return text.replace('\\"', '"').replace("\\'", "'").replace("\\n", "\n").replace("\\\\", "\\")
    return {"__lua__": raw}    # 表达式保持原样


def parse_lua(text):
    values, unknown = {}, 0
    for line in text.splitlines():
        match = LUA_LINE.match(line)
        if match and not line.lstrip().startswith("--") and not line.lstrip().startswith("local "):
            raw = match.group(2)
            if raw != "{":
                values[match.group(1)] = parse_lua_value(raw)
                continue
        if not LUA_WRAPPERS.match(line):
            unknown += 1
    return values, unknown


def render_lua(name, values):
    lines = ["-- 由 vps/scripts/configure.py 从统一配置生成：%s。不要手改，也不要发布。" % name,
             "local config = {}"]
    lines += ["config.%s = %s" % (key, lua_literal(values[key])) for key in sorted(values)]
    lines += ["return config", ""]
    return "\n".join(lines)


def import_boards(config):
    for name, board in config["boards"].items():
        folder = BOARD_FOLDERS[name][0][0]
        path = AIR / folder / "config.lua"
        values, unknown = parse_lua(path.read_text(encoding="utf-8"))
        if unknown:
            raise SystemExit("%s：有 %d 行无法自动识别，未导入。请把行号以外的内容留在本机。" % (name, unknown))
        values.pop("BOARD_PROFILE", None)   # 板型跟文件夹走，不存进统一配置
        board["lua"] = values
        print("%s：从 air/%s 导入 %d 个配置项。" % (name, folder, len(values)))
    save_local(config)


def write_boards(config, check_only):
    different = 0
    for name, board in config["boards"].items():
        if not board.get("lua"):
            print("%s：统一配置里没有 lua 配置，跳过。" % name)
            continue
        for folder, profile in BOARD_FOLDERS.get(name, []):
            values = dict(board["lua"], BOARD_PROFILE=profile)
            different += write_board_file("%s(%s)" % (name, folder), AIR / folder / "config.lua",
                                          dict(board, lua=values), check_only)
    if check_only and different:
        raise SystemExit(1)


def write_board_file(name, path, board, check_only):
    different = 0
    current, _ = parse_lua(path.read_text(encoding="utf-8")) if path.exists() else ({}, 0)
    changed = sorted(key for key in set(current) | set(board["lua"]) if current.get(key) != board["lua"].get(key))
    different += len(changed)
    print("%s：%d 项不同%s" % (name, len(changed), ("：" + ", ".join(changed)) if changed else ""))
    if not check_only:
        if path.exists():
            # 备份不能放脚本目录，否则会被打进升级包
            backup = ROOT / "Backups" / "config-lua"
            backup.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, backup / ("%s-%s.lua" % (name, time.strftime("%Y%m%d-%H%M%S"))))
        write(path, render_lua(name.split("(")[0], board["lua"]), 0o600)
    return different


def import_server(config):
    names = ("simvoice.env", "simvoice-telegram.env")
    for node, spec in config["nodes"].items():
        files = {}
        for name in names:
            result = subprocess.run(["ssh", "-o", "BatchMode=yes", spec["ssh"], "cat", "/etc/" + name],
                                    capture_output=True, text=True, timeout=30)
            if result.returncode:
                continue
            values = {}
            for line in result.stdout.splitlines():
                if line.strip() and not line.lstrip().startswith("#") and "=" in line:
                    key, value = line.split("=", 1)
                    values[key.strip()] = value.strip()
            files[name] = values
            print("%s/%s：导入 %d 个配置项。" % (node, name, len(values)))
        config.setdefault("server_env", {})[node] = files
    save_local(config)


def speed_servers(config, language):
    """桥接程序测速用的服务器列表：域名第一段大写作标题（user.simvoice.top → USER，和用户在 DNS 里看到的一致，
    不用内部代号 us1/us3），us1 是主控（额外测 HTTPS）。只有域名，没有密钥。"""
    # speed_host：节点测速用的域名，可和通话 / API 域名不同（主控这台既是主控 user.simvoice.top，又是节点 us.simvoice.top）。
    nodes = [(node.get("speed_host", node["host"]).split(".")[0].upper(), node.get("speed_host", node["host"]), name == "us1")
             for name, node in config["nodes"].items()]
    for _, host, _ in nodes:
        if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host):
            raise SystemExit("节点域名不合法：%s" % host)
    if language == "swift":
        items = ",\n".join('    SpeedServer(name: "%s", host: "%s", isMain: %s)' % (n, h, "true" if m else "false")
                           for n, h, m in nodes)
        return "// 由 vps/scripts/configure.py speed-servers 生成，不要手改。\nlet speedTestServers: [SpeedServer] = [\n%s,\n]\n" % items
    items = ",\n".join('            new SpeedServer("%s", "%s", %s)' % (n, h, "true" if m else "false") for n, h, m in nodes)
    server, url, ca = builtin_mirror(config)
    return ("// 由 vps/scripts/configure.py speed-servers 生成，不要手改。\nnamespace SimVoiceBridge\n{\n    static class SpeedServers\n    {\n"
            "        public static readonly SpeedServer[] All = {\n%s\n        };\n    }\n"
            "    // 辅助工具第一次登录时主站就连不上（夜里国际线路断）：用这个中转地址登录和下载，只认这张根证书。\n"
            "    // 只在登录的服务器是 Server 时用；没配中转就是空串。\n"
            "    static class BuiltinMirror\n    {\n"
            "        public const string Server = \"%s\";\n        public const string Url = \"%s\";\n        public const string Ca = \"%s\";\n"
            "    }\n}\n" % (items, server, url, ca))


def builtin_mirror(config):
    """辅助工具内置的备用入口：主站地址、国内中转地址（大陆板子的 APP_RELAY_URL）、中转私有根证书（base64 DER）。
    都不是密钥（根证书是公开的那一半）；缺任何一样就全给空串，辅助工具就只走主站。"""
    host = (config.get("api") or {}).get("host") or ""
    url = (((config.get("boards") or {}).get("china") or {}).get("lua") or {}).get("APP_RELAY_URL") or ""
    ca_file = ROOT / "air" / "8000-china" / "relay_ca.lua"
    blocks = re.findall(r"-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----",
                        ca_file.read_text(encoding="utf-8") if ca_file.exists() else "", re.S)
    ca = "".join(blocks[0].split()) if blocks else ""
    if not (re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host) and re.fullmatch(r"https://[0-9.]{7,15}:[0-9]{2,5}", url)
            and re.fullmatch(r"[A-Za-z0-9+/=]{100,}", ca)):
        return "", "", ""
    return "https://" + host, url, ca


def main():
    args = sys.argv[1:]
    command = args[0] if args else ""
    if command == "render":
        render(load_config())
    elif command == "get" and len(args) == 2:
        print(lookup(load_config(), args[1]))
    elif command == "import-boards":
        import_boards(load_config(LOCAL))
    elif command == "write-boards":
        write_boards(load_config(LOCAL), "--check" in args)
    elif command == "speed-servers" and len(args) == 2 and args[1] in ("swift", "csharp"):
        sys.stdout.write(speed_servers(load_config(), args[1]))
    elif command == "import-server":
        import_server(load_config(LOCAL))
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main()
