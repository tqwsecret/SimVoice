#!/usr/bin/env python3
"""一键删除语音节点（在主控上以 root 运行）。

    python3 /opt/simvoice/node_remove.py <节点名>          # 先列出会做什么，不改任何东西
    python3 /opt/simvoice/node_remove.py <节点名> --yes    # 真的删

做的事：
  1. site_config.json：从线路表和网页 / App 的 WSS 列表里去掉它，域名和 IP 记进 retired_voice_hosts；
     simvoice 重启时，还选着它的卡自动迁回 us1（server.py 的已停用地址迁移）。
  2. nodes.json（自助注册的节点）：删掉登记，重写 nginx 的 /ws-<名> 入口（nginx -t 不过就还原）。
  3. 停掉并删除主控到它的 WSS 隧道 simvoice-<名>ws-tunnel.service。
  4. 删掉它上传数据用的 SSH 公钥（xdnode）和 known_hosts 里它的主机公钥。
节点那台机器本身不动：删完可以直接在云厂商那里退掉。主控 us1 自己不能删。
本机 vps/config.local.jsonc 里如果手写了这个节点，也要删掉，否则下次 configure.py render 会把它加回来。
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

SITE_FILE = Path(os.environ.get("SIMVOICE_SITE_CONFIG") or "/opt/simvoice/site_config.json")
NODES_FILE = Path("/var/lib/simvoice/nodes.json")
UNIT_DIR = Path("/etc/systemd/system")
KEY_FILE = Path("/var/lib/xdnode/.ssh/authorized_keys")
KNOWN_HOSTS = Path("/root/.ssh/known_hosts")
NGINX_INC = Path("/www/server/nginx/conf/simvoice-ws-nodes.inc")
DB_FILE = Path(os.environ.get("SIMVOICE_APP_DB") or "/var/lib/simvoice/sms.sqlite3")
MASTER = "us1"


def plan_site(site, name, extra_hosts=()):
    """返回删掉节点后的 site（不改入参）和它的域名；节点不在线路表里时域名取 extra_hosts 的第一个。"""
    site = json.loads(json.dumps(site))
    routes = dict(site.get("voice_routes") or {})
    host = routes.pop(name, None) or (extra_hosts[0] if extra_hosts else None)
    site["voice_routes"] = routes
    site["web_servers"] = [s for s in site.get("web_servers") or []
                           if s.get("ws_path") != "/ws-%s" % name and (not host or s.get("host") != host)]
    retired = list(site.get("retired_voice_hosts") or [])
    for item in (host,) + tuple(extra_hosts):
        if item and item not in retired:
            retired.append(item)
    site["retired_voice_hosts"] = retired
    return site, host


def drop_lines(path, keep):
    """按 keep(line) 过滤文本文件的行；返回删掉的行数。"""
    if not path.exists():
        return 0
    lines = path.read_text().splitlines(True)
    kept = [l for l in lines if keep(l)]
    if len(kept) != len(lines):
        path.write_text("".join(kept))
    return len(lines) - len(kept)


def run(cmd):
    if cmd and cmd[0] == "nginx":
        from node_rename import nginx_bin   # 宝塔的 nginx 不在 PATH 里
        cmd = [nginx_bin()] + cmd[1:]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as error:
        return subprocess.CompletedProcess(cmd, 127, "", str(error))


def count_devices(host):
    try:
        import sqlite3
        with sqlite3.connect("file:%s?mode=ro" % DB_FILE, uri=True) as db:
            return db.execute("SELECT COUNT(*) FROM device WHERE sip_server=?", (host,)).fetchone()[0]
    except Exception:
        return "?"


def main(argv):
    args = [a for a in argv if not a.startswith("--")]
    if len(args) != 1:
        raise SystemExit(__doc__)
    name, really = args[0], "--yes" in argv
    if name == MASTER:
        raise SystemExit("us1 是主控自己的语音节点，不能删")
    site = json.loads(SITE_FILE.read_text())
    try:
        registry = json.loads(NODES_FILE.read_text())
    except (OSError, ValueError):
        registry = {}
    info = registry.get(name) or {}
    extra = tuple(x for x in (info.get("host"), info.get("ip")) if x)
    if name not in (site.get("voice_routes") or {}) and not info:
        raise SystemExit("没有叫 %s 的节点。现有：%s" % (name, ", ".join(sorted(set(site.get("voice_routes") or {}) | set(registry)))))
    new_site, host = plan_site(site, name, extra)
    unit = UNIT_DIR / ("simvoice-%sws-tunnel.service" % name)
    print("节点 %s（%s）" % (name, host))
    print("  选着它的卡：%s 张 → 迁回 %s" % (count_devices(host), (site.get("voice_routes") or {}).get(MASTER)))
    print("  已停用名单加上：%s" % ", ".join(h for h in new_site["retired_voice_hosts"] if h not in (site.get("retired_voice_hosts") or [])))
    print("  WSS 隧道：%s" % (unit.name if unit.exists() else "无"))
    print("  自助注册登记：%s" % ("有" if info else "无"))
    if not really:
        print("\n确认无误后加 --yes 再运行一次。")
        return 0

    backup = SITE_FILE.with_name(SITE_FILE.name + ".bak")   # 只留最近一份
    backup.write_text(SITE_FILE.read_text())
    tmp = SITE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(new_site, ensure_ascii=False, indent=2) + "\n")
    os.chmod(tmp, SITE_FILE.stat().st_mode & 0o777)
    os.chown(tmp, SITE_FILE.stat().st_uid, SITE_FILE.stat().st_gid)
    tmp.replace(SITE_FILE)
    print("site_config.json 已更新（旧的留在 %s）" % backup.name)

    if info:
        registry.pop(name, None)
        tmp = NODES_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(registry, ensure_ascii=False, indent=2) + "\n")
        os.chmod(tmp, 0o644)
        tmp.replace(NODES_FILE)
        if NGINX_INC.exists():
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from node_enroll import nginx_locations
            old_inc = NGINX_INC.read_text()
            NGINX_INC.write_text(nginx_locations(registry))
            if run(["nginx", "-t"]).returncode != 0:
                NGINX_INC.write_text(old_inc)
                print("警告：nginx -t 不通过，/ws-%s 入口没删（不影响通话）" % name)
            else:
                run(["nginx", "-s", "reload"])
        print("nodes.json 登记已删")

    if unit.exists():
        run(["systemctl", "disable", "--now", unit.name])
        unit.unlink()
        run(["systemctl", "daemon-reload"])
        print("隧道 %s 已停止并删除" % unit.name)
    removed = drop_lines(KEY_FILE, lambda l: not l.rstrip().endswith(" " + name))
    if removed:
        print("xdnode 公钥删了 %d 条" % removed)
    if host:
        removed = drop_lines(KNOWN_HOSTS, lambda l: l.split(" ", 1)[0] not in (host,) + extra)
        if removed:
            print("known_hosts 删了 %d 条" % removed)

    run(["systemctl", "restart", "simvoice"])
    time.sleep(3)
    print("simvoice 已重启（%s），选着 %s 的卡已迁回 %s：现在还剩 %s 张"
          % (run(["systemctl", "is-active", "simvoice"]).stdout.strip(), name, MASTER, count_devices(host)))
    print("记得删本机 vps/config.local.jsonc 里的 nodes.%s（如果有），以及 DNS 里的 %s。" % (name, host))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
