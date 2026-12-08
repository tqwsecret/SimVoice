#!/usr/bin/env python3
"""给语音线路换域名（在主控上以 root 运行）。线路名（us1、hk…）不变，板子和 App 下次心跳 / 登录就拿到新域名。

    python3 /opt/simvoice/node_rename.py <线路名> <新域名>          # 先列出会做什么，不改任何东西
    python3 /opt/simvoice/node_rename.py <线路名> <新域名> --yes    # 真的改
    python3 /opt/simvoice/node_rename.py <线路名> <新域名> --old=<旧域名> --yes
                                    # 线路已经是新域名（上次中途停了）时，补做 nginx / 证书 / 重启

做的事：
  1. site_config.json：线路表、网页 / App 的 WSS 列表里的旧域名换成新域名，旧域名记进 retired_voice_hosts；
     simvoice 重启时，sip_server 还是旧域名的卡自动迁到 us1（server.py 的已停用地址迁移）——所以改 us1 以外的线路前，
     先确认没有卡还停在它的旧域名上（下面会列出张数）。
  2. nodes.json（自助注册的节点）：登记的域名一起换。
  3. 只对 us1（主控自己）：通话账号文件（/etc/simvoice.env 的 SIMVOICE_VOICE_CONFIG）的 host 跟着换
     （server.py 要求它等于 voice_routes.us1，否则拒绝启动）；nginx 的 server_name 去掉旧域名；
     证书里有旧域名就按原来的续签方式重签一张不含它的（旧域名没了 DNS，留着会让续签失败）。
  4. 重启 simvoice。
本机 vps/config.local.jsonc 的 nodes.<线路名>.host 也要改成新域名，否则下次 configure.py render 会改回去。
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

SITE_FILE = Path(os.environ.get("SIMVOICE_SITE_CONFIG") or "/opt/simvoice/site_config.json")
NODES_FILE = Path("/var/lib/simvoice/nodes.json")
ENV_FILE = Path("/etc/simvoice.env")
NGINX_DIRS = [Path("/www/server/panel/vhost/nginx"), Path("/etc/nginx/sites-enabled"), Path("/etc/nginx/conf.d")]
LE_DIR = Path("/etc/letsencrypt")
DB_FILE = Path(os.environ.get("SIMVOICE_APP_DB") or "/var/lib/simvoice/sms.sqlite3")
MASTER = "us1"
HOST_RE = re.compile(r"^(?=.{1,253}$)([A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$")


def plan_site(site, name, new_host):
    """返回换域名后的 site（不改入参）和旧域名。"""
    site = json.loads(json.dumps(site))
    routes = dict(site.get("voice_routes") or {})
    old = routes.get(name)
    routes[name] = new_host
    site["voice_routes"] = routes
    site["web_servers"] = [dict(s, host=new_host) if old and s.get("host") == old else s
                           for s in site.get("web_servers") or []]
    retired = [h for h in site.get("retired_voice_hosts") or [] if h != new_host]
    if old and old != new_host and old not in retired:
        retired.append(old)
    site["retired_voice_hosts"] = retired
    if name == MASTER and site.get("node_sync_ssh", "").endswith("@" + str(old)):
        site["node_sync_ssh"] = site["node_sync_ssh"].rsplit("@", 1)[0] + "@" + new_host
    return site, old


def drop_server_name(text, host):
    """nginx 配置里 server_name 去掉 host（还剩别的名字时才去；只剩它一个就不动）。返回新文本和改了几行。"""
    changed = 0

    def fix(match):
        nonlocal changed
        names = match.group(2).split()
        kept = [n for n in names if n != host]
        if kept == names or not kept:
            return match.group(0)
        changed += 1
        return match.group(1) + " ".join(kept) + ";"
    return re.sub(r"(^\s*server_name\s+)([^;]*);", fix, text, flags=re.M), changed


def env_value(key):
    try:
        for line in ENV_FILE.read_text().splitlines():
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return ""


def nginx_bin():
    """宝塔装的 nginx 不在 PATH 里（2026-12-07 新主控上第一次运行就卡在这）。"""
    return shutil.which("nginx") or next((p for p in ("/www/server/nginx/sbin/nginx", "/usr/sbin/nginx")
                                          if os.path.exists(p)), "nginx")


def run(cmd, timeout=120):
    if cmd and cmd[0] == "nginx":
        cmd = [nginx_bin()] + cmd[1:]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        return subprocess.CompletedProcess(cmd, 127, "", str(error))


def count_devices(host):
    if not host:
        return 0
    try:
        import sqlite3
        with sqlite3.connect("file:%s?mode=ro" % DB_FILE, uri=True) as db:
            return db.execute("SELECT COUNT(*) FROM device WHERE sip_server=?", (host,)).fetchone()[0]
    except Exception:
        return "?"


def cert_names(cert):
    out = run(["openssl", "x509", "-in", str(cert), "-noout", "-ext", "subjectAltName"]).stdout
    return re.findall(r"DNS:([^,\s]+)", out)


def certs_with(host):
    """含 host 的 Let's Encrypt 证书：[(证书名, 全部域名)]。"""
    found = []
    for cert in sorted((LE_DIR / "live").glob("*/cert.pem")):
        names = cert_names(cert)
        if host in names:
            found.append((cert.parent.name, names))
    return found


def reissue(cert_name, names):
    """按 renewal 里原来的方式（webroot / nginx）重签，域名去掉要停用的那个。"""
    conf = (LE_DIR / "renewal" / (cert_name + ".conf"))
    text = conf.read_text() if conf.exists() else ""
    cmd = ["certbot", "certonly", "--cert-name", cert_name, "--non-interactive", "--agree-tos", "--force-renewal"]
    auth = re.search(r"^authenticator\s*=\s*(\S+)", text, re.M)
    if auth and auth.group(1) == "webroot":
        root = re.search(r"^webroot_path\s*=\s*([^,\n]+)", text, re.M)
        if not root:
            return False, "renewal 里没有 webroot_path"
        cmd += ["--webroot", "-w", root.group(1).strip()]
    elif auth and auth.group(1) == "nginx":
        cmd += ["--nginx"]
    else:
        return False, "不认识的续签方式 %s" % (auth.group(1) if auth else "?")
    for n in names:
        cmd += ["-d", n]
    result = run(cmd, timeout=300)
    return result.returncode == 0, (result.stdout + result.stderr).strip()[-600:]


def write_json(path, value):
    stat = path.stat()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    os.chmod(tmp, stat.st_mode & 0o777)
    os.chown(tmp, stat.st_uid, stat.st_gid)
    tmp.replace(path)


def main(argv):
    args = [a for a in argv if not a.startswith("--")]
    if len(args) != 2:
        raise SystemExit(__doc__)
    name, new_host, really = args[0], args[1].strip().lower(), "--yes" in argv
    given_old = next((a.split("=", 1)[1].strip().lower() for a in argv if a.startswith("--old=")), "")
    if not HOST_RE.match(new_host):
        raise SystemExit("新域名不对：%s" % new_host)
    site = json.loads(SITE_FILE.read_text())
    try:
        registry = json.loads(NODES_FILE.read_text())
    except (OSError, ValueError):
        registry = {}
    if name not in (site.get("voice_routes") or {}) and name not in registry:
        raise SystemExit("没有叫 %s 的线路。现有：%s" % (name, ", ".join(sorted(set(site.get("voice_routes") or {}) | set(registry)))))
    new_site, old = plan_site(site, name, new_host)
    old = old or (registry.get(name) or {}).get("host")
    if old == new_host and given_old:
        old = given_old   # 线路已经改好，只补做和旧域名有关的 nginx / 证书
    elif old == new_host and new_site == site:
        print("线路 %s 已经是 %s，不用改" % (name, new_host))
        return 0
    voice_file = Path(env_value("SIMVOICE_VOICE_CONFIG")) if name == MASTER and env_value("SIMVOICE_VOICE_CONFIG") else None
    nginx_files = []
    certs = []
    if name == MASTER and old:
        for d in NGINX_DIRS:
            for f in sorted(d.glob("*.conf")) if d.is_dir() else []:
                if drop_server_name(f.read_text(), old)[1]:
                    nginx_files.append(f)
        certs = certs_with(old)
    print("线路 %s：%s → %s" % (name, old, new_host))
    print("  sip_server 还是旧域名的卡：%s 张（重启后迁到 us1 = %s）" % (count_devices(old), new_site["voice_routes"].get(MASTER)))
    print("  已停用名单加上：%s" % (old or "无"))
    print("  自助注册登记：%s" % ("有，一起改" if name in registry else "无"))
    if voice_file:
        print("  通话账号文件：%s" % voice_file)
    for f in nginx_files:
        print("  nginx server_name 去掉 %s：%s" % (old, f))
    for cert_name, names in certs:
        print("  证书 %s 重签：%s → %s" % (cert_name, " ".join(names), " ".join(n for n in names if n != old)))
    if not really:
        print("\n确认无误后加 --yes 再运行一次。")
        return 0

    backup = SITE_FILE.with_name(SITE_FILE.name + ".bak")   # 只留最近一份
    backup.write_text(SITE_FILE.read_text())
    write_json(SITE_FILE, new_site)
    print("site_config.json 已更新（旧的留在 %s）" % backup.name)
    if name in registry:
        registry[name]["host"] = new_host
        write_json(NODES_FILE, registry)
        print("nodes.json 登记已更新")
    if voice_file and voice_file.exists():
        account = json.loads(voice_file.read_text())
        account["host"] = new_host
        write_json(voice_file, account)
        print("%s 已更新" % voice_file)

    if nginx_files:
        saved = {f: f.read_text() for f in nginx_files}
        for f in nginx_files:
            f.write_text(drop_server_name(saved[f], old)[0])
        if run(["nginx", "-t"]).returncode != 0:
            for f, text in saved.items():
                f.write_text(text)
            print("警告：nginx -t 不通过，server_name 没改（不影响使用）")
        else:
            run(["nginx", "-s", "reload"])
            print("nginx server_name 已去掉 %s" % old)
    for cert_name, names in certs:
        ok, detail = reissue(cert_name, [n for n in names if n != old])
        if ok:
            run(["nginx", "-s", "reload"])
            print("证书 %s 已重签（不含 %s）" % (cert_name, old))
        else:
            print("警告：证书 %s 重签失败，现有证书到期前仍可用，请处理：\n%s" % (cert_name, detail))

    run(["systemctl", "restart", "simvoice"])
    time.sleep(3)
    print("simvoice 已重启（%s）" % run(["systemctl", "is-active", "simvoice"]).stdout.strip())
    print("记得改本机 vps/config.local.jsonc 的 nodes.%s.host = %s；%s 的 DNS 可以删了。" % (name, new_host, old))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
