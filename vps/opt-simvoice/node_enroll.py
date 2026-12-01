#!/usr/bin/python3
"""节点自助注册：主控侧唯一入口，只监听 127.0.0.1:8789，由 nginx 在 /v1/node/enroll 转发。

节点脚本（tools/node_install.sh）生成自己的 SSH 公钥后 POST 到这里，
校验一次性 token 通过，就把公钥以受限方式追加进 xdnode 的 authorized_keys：

    restrict,command="/opt/simvoice/node_ingest.py" ssh-ed25519 AAAA... <名称>

token 由 tools/enroll_node.sh 在主控上生成，1 小时过期、用一次即删。
这里不返回任何凭据，只返回 ok 和节点名。
"""
import fcntl
import hmac
import json
import os
import re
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
        self.reply(200, {'ok': True, 'node': name, 'added': added})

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
