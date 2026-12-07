#!/usr/bin/python3
"""节点自助注册：主控侧唯一入口，只监听 127.0.0.1:8789，由 nginx 在 /v1/node/enroll 转发。

节点脚本（vps/scripts/node_install.sh）生成自己的 SSH 公钥后 POST 到这里，
校验一次性 token 通过，就把公钥以受限方式追加进 xdnode 的 authorized_keys：

    restrict,command="/opt/simvoice/node_ingest.py" ssh-ed25519 AAAA... <名称>

token 由 vps/scripts/enroll_node.sh 在主控上生成，1 小时过期、用一次即删。
这里不返回任何凭据，只返回 ok 和节点名。

2026-12-02 起注册时一并把 App / 网页到节点的 WSS 通道配好（以前要手工做，us3 就漏了）：
节点报上自己的域名和 SSH 主机公钥 → 核对域名确实解析到来访 IP → 登记到 nodes.json →
钉住主机公钥（写 known_hosts）→ 分配本机隧道端口、建 simvoice-<名>ws-tunnel 服务 →
生成 nginx 的 location = /ws-<名>（nginx -t 不过就回滚）→ 重启 simvoice 让 site_config 合并新节点。
"""
import fcntl
import json
import os
import re
import socket
import subprocess
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TOKEN_DIR = Path('/var/lib/simvoice/enroll')
KEY_FILE = Path('/var/lib/xdnode/.ssh/authorized_keys')
LOCK_FILE = Path('/var/lib/simvoice/enroll/.lock')
FORCED = 'restrict,command="/opt/simvoice/node_ingest.py"'
KEY_RE = re.compile(r'^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp256)\s+[A-Za-z0-9+/=]{40,600}(\s+[^\r\n]{0,80})?$')
NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,40}$')
TOKEN_RE = re.compile(r'^[a-f0-9]{48}$')
MAX_BODY = 4096

# ---- WSS 通道（App / 网页 → 主控 nginx → SSH 隧道 → 节点 127.0.0.1:8088）----
NODES_FILE = Path('/var/lib/simvoice/nodes.json')
SITE_FILE = Path('/opt/simvoice/site_config.json')
KNOWN_HOSTS = Path('/root/.ssh/known_hosts')
TUNNEL_KEY = '/root/.ssh/id_ed25519_us2ws'
UNIT_DIR = Path('/etc/systemd/system')
NGINX_INC = Path('/www/server/nginx/conf/simvoice-ws-nodes.inc')
NGINX_SITE_DIR = Path('/www/server/panel/vhost/nginx')
FIRST_PORT = 18090
WEB_NAME_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,27}$')        # 进 ws_path，App 只认 /[A-Za-z0-9_-]{1,32}
HOST_RE = re.compile(r'^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$')
HOST_KEY_RE = re.compile(r'^ssh-ed25519 [A-Za-z0-9+/=]{60,100}$')


def log(text):
    line = '[%s] %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), text)
    try:
        with open('/var/log/simvoice/enroll.log', 'a') as fp:
            fp.write(line)
    except OSError:
        pass


def take_token(token):
    """校验并消费一次性 token；成功返回 True。"""
    if not TOKEN_RE.fullmatch(token):
        return False
    path = TOKEN_DIR / token
    with open(LOCK_FILE, 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            raw = path.read_text().strip()
        except OSError:
            return False
        try:
            expires = float(raw)
        except ValueError:
            path.unlink(missing_ok=True)
            return False
        if expires < time.time():
            path.unlink(missing_ok=True)
            return False
        path.unlink(missing_ok=True)
        return True


def enroll(public_key, name):
    """追加到 authorized_keys；同一把公钥重复注册视为成功。"""
    blob = public_key.split()[1]
    with open(LOCK_FILE, 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        lines = []
        if KEY_FILE.exists():
            lines = [line for line in KEY_FILE.read_text().splitlines() if line.strip()]
        if any(blob in line for line in lines):
            return False          # 已存在，不重复写
        lines.append('%s %s %s' % (FORCED, public_key.strip(), name))
        KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = KEY_FILE.with_suffix('.tmp')
        tmp.write_text('\n'.join(lines) + '\n')
        os.chmod(tmp, 0o600)
        tmp.replace(KEY_FILE)
        try:
            import pwd
            info = pwd.getpwnam('xdnode')
            os.chown(KEY_FILE, info.pw_uid, info.pw_gid)
        except (KeyError, PermissionError):
            pass
        return True


def used_tunnel_ports(unit_dir=UNIT_DIR, registry=None):
    """本机已占用的隧道端口：现有 *-tunnel 服务里的 -L 127.0.0.1:端口 + 已登记节点的端口。"""
    ports = set()
    for unit in Path(unit_dir).glob('simvoice-*-tunnel.service'):
        try:
            ports.update(int(p) for p in re.findall(r'-L 127\.0\.0\.1:(\d+):', unit.read_text()))
        except OSError:
            pass
    for info in (registry or {}).values():
        if isinstance(info.get('ws_port'), int):
            ports.add(info['ws_port'])
    return ports


def pick_port(used, first=FIRST_PORT):
    port = first
    while port in used:
        port += 1
    return port


def load_registry(path=NODES_FILE):
    try:
        data = json.loads(Path(path).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_registry(data, path=NODES_FILE):
    path = Path(path)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
    os.chmod(tmp, 0o644)        # 只有域名 / 端口 / 主机公钥，没有凭据；server.py（simvoice 用户）要能读
    tmp.replace(path)


def resolves_to(host, ip):
    try:
        return ip in {info[4][0] for info in socket.getaddrinfo(host, None, socket.AF_INET)}
    except OSError:
        return False


def tunnel_unit(name, host, port):
    return """[Unit]
Description=SimVoice web SIP tunnel to %(name)s (created by node_enroll.py)
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/bin/ssh -N -i %(key)s -o BatchMode=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=15 -o ServerAliveCountMax=3 -o StrictHostKeyChecking=yes -L 127.0.0.1:%(port)d:127.0.0.1:8088 wstunnel@%(host)s
Restart=always
RestartSec=10
User=root

[Install]
WantedBy=multi-user.target
""" % dict(name=name, host=host, port=port, key=TUNNEL_KEY)


def nginx_locations(registry, inline_text=''):
    """已登记节点的 location 块；站点配置里已经手写了同名 location 的跳过（避免 nginx 报重复）。"""
    out = ['# 由 node_enroll.py 按 /var/lib/simvoice/nodes.json 生成，不要手改\n']
    for name in sorted(registry):
        info = registry[name]
        if not info.get('ws_port') or ('location = /ws-%s ' % name) in inline_text:
            continue
        out.append("""location = /ws-%s {
    proxy_pass http://127.0.0.1:%d/ws;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_read_timeout 3600s;
    proxy_send_timeout 3600s;
    proxy_buffering off;
    access_log off;
}
""" % (name, int(info['ws_port'])))
    return '\n'.join(out)


def ensure_include(site_text, inc_path=NGINX_INC):
    """在站点配置的 location ^~ /v1/ 之前插一行 include（已有就原样返回）。"""
    line = '    include %s;\n' % inc_path
    if line.strip() in site_text:
        return site_text
    anchor = '    location ^~ /v1/ {'
    if anchor not in site_text:
        raise ValueError('站点配置里找不到 %r，无法自动插入 include' % anchor)
    return site_text.replace(anchor, line + '\n' + anchor, 1)


def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=60)


def setup_web(name, host, host_key, client_ip):
    """为节点配好 WSS 通道；成功返回 None，失败返回原因（不影响节点注册本身）。"""
    if not WEB_NAME_RE.fullmatch(name):
        return '节点名只能用小写字母、数字、- 和 _（要放进 /ws-<名>）'
    if not HOST_RE.fullmatch(host or ''):
        return '节点域名不合法：%s' % host
    if not HOST_KEY_RE.fullmatch(host_key or ''):
        return '没收到节点的 ssh-ed25519 主机公钥'
    if not resolves_to(host, client_ip):
        return '%s 没有解析到来访 IP %s（先把 DNS 指到这台节点）' % (host, client_ip)
    try:
        api_host = json.loads(SITE_FILE.read_text())['api_host']
    except (OSError, ValueError, KeyError):
        return '读不到主控的 site_config.json'
    site_conf = NGINX_SITE_DIR / ('%s.conf' % api_host)
    if not site_conf.is_file():
        return '找不到主控的 nginx 站点配置 %s' % site_conf

    with open(LOCK_FILE, 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        registry = load_registry()
        old = registry.get(name) or {}
        if old.get('host') and old['host'] != host:
            return '节点名 %s 已登记给 %s，换名字或先在主控上删掉登记' % (name, old['host'])
        # 主机公钥：钉住第一次注册时报上来的；同一域名换了主机公钥要人工处理（防止被冒名顶替）
        known = KNOWN_HOSTS.read_text() if KNOWN_HOSTS.exists() else ''
        existing = [l for l in known.splitlines() if l.split(' ')[:1] == [host]]
        if existing and not any(host_key in l for l in existing):
            return '%s 在 known_hosts 里已有不同的主机公钥，需人工核对' % host
        if not existing:
            with open(KNOWN_HOSTS, 'a') as fp:
                fp.write('%s %s\n' % (host, host_key))
        port = old.get('ws_port') or pick_port(used_tunnel_ports(registry=registry) | listening_ports())
        registry[name] = dict(host=host, ip=client_ip, ws_port=port, host_key=host_key,
                              enrolled_at=int(time.time()))
        save_registry(registry)

        unit = UNIT_DIR / ('simvoice-%sws-tunnel.service' % name)
        if not unit.exists():
            unit.write_text(tunnel_unit(name, host, port))
            run(['systemctl', 'daemon-reload'])
        run(['systemctl', 'enable', '--now', unit.name])

        # nginx：重写 include 文件 + 确保站点配置里有 include；nginx -t 不过就两份都还原
        old_site, old_inc = site_conf.read_text(), (NGINX_INC.read_text() if NGINX_INC.exists() else None)
        try:
            NGINX_INC.write_text(nginx_locations(registry, old_site))
            site_conf.write_text(ensure_include(old_site))
            test = run(['nginx', '-t'])
            if test.returncode != 0:
                raise RuntimeError('nginx -t 失败：%s' % (test.stderr or test.stdout)[-300:])
            run(['nginx', '-s', 'reload'])
        except Exception as error:
            site_conf.write_text(old_site)
            if old_inc is None:
                NGINX_INC.unlink(missing_ok=True)
            else:
                NGINX_INC.write_text(old_inc)
            return 'nginx 配置失败，已还原：%s' % error

    # site_config.py 启动时合并 nodes.json：重启后 App 拉配置就会连 /ws-<名>
    run(['systemctl', 'restart', 'simvoice'])
    return None


def listening_ports():
    try:
        out = run(['ss', '-Hltn']).stdout
        return {int(m) for m in re.findall(r'127\.0\.0\.1:(\d+)\s', out)}
    except Exception:
        return set()


class Handler(BaseHTTPRequestHandler):
    server_version = 'SimVoiceEnroll'

    def reply(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path.split('?')[0] not in ('/v1/node/enroll', '/enroll'):
            return self.reply(404, {'ok': False, 'error': 'not found'})
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            return self.reply(400, {'ok': False, 'error': 'bad body'})
        try:
            data = json.loads(self.rfile.read(length).decode())
        except (ValueError, UnicodeDecodeError):
            return self.reply(400, {'ok': False, 'error': 'bad json'})

        token = str(data.get('token') or '')
        key = str(data.get('key') or '').strip()
        name = str(data.get('name') or 'node').strip()
        if not NAME_RE.fullmatch(name):
            return self.reply(400, {'ok': False, 'error': 'bad name'})
        if not KEY_RE.fullmatch(key):
            return self.reply(400, {'ok': False, 'error': 'bad key'})
        if not take_token(token):
            log('拒绝：token 无效或已使用（name=%s）' % name)
            return self.reply(403, {'ok': False, 'error': 'token 无效、过期或已使用'})

        added = enroll(key, name)
        log('节点 %s %s' % (name, '已加入' if added else '公钥已存在'))
        # 老版节点脚本不报 host：只做注册，WSS 通道留给人工
        host = str(data.get('host') or '').strip().lower()
        host_key = ' '.join(str(data.get('host_key') or '').split()[:2])
        client_ip = (self.headers.get('X-Real-IP') or self.client_address[0]).strip()
        web_error = setup_web(name, host, host_key, client_ip) if host else '节点没报域名（节点脚本太旧）'
        log('节点 %s WSS 通道：%s' % (name, web_error or '已配好 /ws-%s' % name))
        self.reply(200, {'ok': True, 'node': name, 'added': added, 'web': web_error is None,
                         'web_error': web_error or ''})

    def do_GET(self):
        self.reply(405, {'ok': False, 'error': 'method not allowed'})

    def log_message(self, *args):
        pass


def main():
    TOKEN_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(TOKEN_DIR, 0o700)
    ThreadingHTTPServer(('127.0.0.1', 8789), Handler).serve_forever()


if __name__ == '__main__':
    main()
