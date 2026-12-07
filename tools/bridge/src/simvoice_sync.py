"""登录后同步升级脚本和烧录包（Linux / 群晖 / 飞牛 / macOS 命令行用；Windows 版在 C# 程序里）。

不登录：辅助工具只能桥接、看板子日志、给板子配 Wi‑Fi。登录后才能从主控的「下载」区拉文件
（和 Windows 版同一个接口：/v1/downloads/manifest + /v1/downloads/files/<路径>，支持断点续传）。

    python3 simvoice_bridge.py login --server https://主控域名 --email 你的邮箱   # 密码交互输入，不回显
    python3 simvoice_bridge.py sync [--dest 目录]                                # 默认 ~/SimVoice-下载
    python3 simvoice_bridge.py logout

登录凭据（会话 token，不是密码）存在 ~/.config/simvoice/bridge_login.json，权限 600。
"""
import getpass
import hashlib
import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

CONFIG = Path(os.environ.get("SIMVOICE_BRIDGE_LOGIN") or Path.home() / ".config" / "simvoice" / "bridge_login.json")
DEFAULT_DEST = Path.home() / "SimVoice-下载"
CHUNK = 256 * 1024


def _request(url, data=None, token=None, headers=None, timeout=30):
    req = urllib.request.Request(url, data=data, headers=dict(headers or {}))
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    return urllib.request.urlopen(req, timeout=timeout, context=ssl.create_default_context())


def load_login():
    try:
        data = json.loads(CONFIG.read_text())
        return data if data.get("server") and data.get("token") else None
    except (OSError, ValueError):
        return None


def save_login(server, email, token):
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG.with_suffix(".tmp")
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fp:
        json.dump({"server": server, "email": email, "token": token}, fp)
    tmp.replace(CONFIG)


def normalize_server(server):
    server = server.strip().rstrip("/")
    if not server.startswith("https://"):
        server = "https://" + server.split("://", 1)[-1]
    return server


def login(server, email, password):
    server = normalize_server(server)
    body = json.dumps({"email": email, "password": password}).encode()
    try:
        with _request(server + "/v1/auth/login", data=body) as resp:
            reply = json.loads(resp.read().decode())
    except urllib.error.HTTPError as error:
        try:
            message = json.loads(error.read().decode()).get("error")
        except Exception:
            message = None
        raise SystemExit("登录失败：%s" % (message or error.code))
    save_login(server, reply.get("email") or email, reply["token"])
    return reply.get("email") or email


def parse_manifest(text):
    """清单每行「sha256  相对路径」，# 开头是说明行。路径不能跳出目标目录。"""
    items = []
    for line in text.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        digest, _, rel = line.partition("  ")
        rel = rel.strip()
        parts = Path(rel).parts
        if len(digest) != 64 or not rel or rel.startswith("/") or ".." in parts:
            continue
        items.append((digest.lower(), rel))
    return items


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        for block in iter(lambda: fp.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def sync(dest=DEFAULT_DEST, out=print):
    login_info = load_login()
    if not login_info:
        raise SystemExit("还没登录：先运行 python3 simvoice_bridge.py login --server https://主控域名 --email 邮箱")
    server, token = login_info["server"], login_info["token"]
    try:
        with _request(server + "/v1/downloads/manifest", token=token) as resp:
            items = parse_manifest(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        if error.code == 401:
            raise SystemExit("登录已过期，请重新 login")
        raise SystemExit("读清单失败：HTTP %s" % error.code)
    dest = Path(dest)
    changed = 0
    for digest, rel in items:
        target = dest / rel
        if target.exists() and sha256_of(target) == digest:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(target.name + ".part")
        start = part.stat().st_size if part.exists() else 0
        url = server + "/v1/downloads/files/" + urllib.parse.quote(rel)
        headers = {"Range": "bytes=%d-" % start} if start else {}
        try:
            with _request(url, token=token, headers=headers, timeout=60) as resp:
                mode = "ab" if start and resp.status == 206 else "wb"
                with open(part, mode) as fp:
                    for block in iter(lambda: resp.read(CHUNK), b""):
                        fp.write(block)
        except urllib.error.HTTPError as error:
            out("下载失败 %s：HTTP %s" % (rel, error.code))
            continue
        if sha256_of(part) != digest:
            part.unlink()
            out("校验不对，已删掉重下：%s" % rel)
            continue
        os.chmod(part, 0o600)
        part.replace(target)
        changed += 1
        out("已更新 %s" % rel)
    out("同步完成：%d 个文件，更新 %d 个，目录 %s" % (len(items), changed, dest))
    return changed


def main(argv):
    """login / sync / logout 子命令；返回进程退出码。"""
    import argparse
    parser = argparse.ArgumentParser(prog="simvoice_bridge.py")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_login = sub.add_parser("login", help="用 SimVoice 账号登录")
    p_login.add_argument("--server", required=True)
    p_login.add_argument("--email", required=True)
    p_sync = sub.add_parser("sync", help="同步升级脚本和烧录包（要先登录）")
    p_sync.add_argument("--dest", default=str(DEFAULT_DEST))
    sub.add_parser("logout", help="退出登录")
    args = parser.parse_args(argv)
    if args.cmd == "login":
        password = os.environ.get("SIMVOICE_PASSWORD") or getpass.getpass("密码：")
        print("已登录：%s" % login(args.server, args.email, password))
    elif args.cmd == "sync":
        sync(args.dest)
    else:
        CONFIG.unlink(missing_ok=True)
        print("已退出登录")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
