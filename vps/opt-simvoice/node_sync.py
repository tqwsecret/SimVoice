#!/usr/bin/python3
"""语音节点（如香港）这边：每 15 秒从美国主控同步设置，并把录完的录音传回去。

来电和录音逻辑在节点上跑和美国同一份 voice_agi.py / voice_storage.py；
区别只是设置来自主控、录音传完后本地不留。主控连不上时沿用上次的设置，录音留在本地下次再传。
"""
import json, os, re, subprocess, sys, tempfile, time
from pathlib import Path
import site_config
from site_config import SITE
import voice_storage as storage

ROOT = '/var/lib/simvoice-voice'
KEY = '/etc/simvoice-node/id_ed25519'
ENDPOINT_CONF = '/etc/asterisk/simvoice-node-endpoints.conf'
MAIN = SITE['node_sync_ssh']
SSH = ['ssh', '-i', KEY, '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10',
       '-o', 'StrictHostKeyChecking=accept-new', MAIN]


def apply_state(root, data):
    """把主控发来的状态写到本地；policy.json 原子替换，读到一半也不会是坏文件。"""
    if not isinstance(data.get('policy'), dict) or not data['policy']:
        raise ValueError('empty policy')    # 绝不用空策略覆盖：空策略等于谁的电话都不振铃
    storage.save_settings(root, data['settings'])
    wanted = data.get('device_settings') or {}
    with storage.connection(root) as db:
        current = {str(row['device_id']) for row in db.execute('SELECT device_id FROM device_settings')}
    for device in current - set(wanted):
        storage.save_device_settings(root, int(device), {})
    for device, values in wanted.items():
        storage.save_device_settings(root, int(device), values)
    with tempfile.NamedTemporaryFile('w', dir=root, delete=False) as temp:
        json.dump(data['policy'], temp)
    os.chmod(temp.name, 0o640)
    os.chown(temp.name, -1, Path(root).stat().st_gid)
    os.replace(temp.name, Path(root) / storage.POLICY_NAME)


def render_endpoints(endpoints):
    """把主控发来的账号生成 pjsip 配置；内容不合法就报错，绝不写半份配置。"""
    out = ['; 由 node_sync.py 按主控数据生成，不要手改\n']
    # 网关自己每 25 秒发 OPTIONS 保活，服务器只低频兜底，省 SIM 流量；App 分机不变。
    for kind, context, contacts, qualify in (('gateways', 'from-device', 1, 300), ('apps', 'from-simvoice-voice', 5, 30)):
        for item in endpoints[kind]:
            if not re.fullmatch(r'[0-9]{4}', item['endpoint']) or not re.fullmatch(r'[0-9]{4}', item['username']) \
                    or not re.fullmatch(r'[A-Za-z0-9_-]{8,128}', item['password']) \
                    or not re.fullmatch(r'[a-z0-9_]{1,20}', item['dtmf_mode']):
                raise ValueError('invalid endpoint %r' % item.get('endpoint'))
            media = item.get('media_address')
            if media is not None and not re.fullmatch(r'[0-9]{1,3}(\.[0-9]{1,3}){3}', str(media)):
                raise ValueError('invalid media_address %r' % item.get('endpoint'))
            # 走中转线路（阿里云）的网关：SDP 里报中转 IP，板子的语音发往中转机，由它转给本节点。
            media_line = 'media_address=%s\n' % media if media else ''
            # 语音加密：DTLS-SRTP，密钥在语音通道里协商，信令里只有证书指纹（旁听拿不到密钥）。
            # optimistic：板子发来不加密的 offer 也接（切换过程中板子晚一步开时不断线）；
            # 节点发给板子的 offer 一律要求加密，所以只给报了能力的板子开。
            if item.get('dtls') is True:
                media_line += ('media_encryption=dtls\nmedia_encryption_optimistic=yes\n'
                               'dtls_verify=fingerprint\ndtls_setup=actpass\ndtls_auto_generate_cert=yes\n')
            name = item['endpoint']
            out.append(f'''
[{name}]
type=endpoint
transport=transport-simvoice-udp
context={context}
disallow=all
allow=ulaw,alaw
auth=auth-{name}
aors={name}
direct_media=no
rtp_symmetric=yes
force_rport=yes
rewrite_contact=yes
dtmf_mode={item['dtmf_mode']}
rtp_timeout=90
{media_line}[auth-{name}]
type=auth
auth_type=userpass
username={item['username']}
password={item['password']}
[{name}]
type=aor
max_contacts={contacts}
remove_existing=yes
qualify_frequency={qualify}
qualify_timeout=8
''')
    # 网页版 WebRTC 端点：节点也必须有一份，浏览器才能在 US2 注册。
    # 传输走 WSS + DTLS-SRTP；浏览器媒体仍直连节点公网 IP。
    for item in (endpoints.get('web') or []):
        # 账号分机号 = 账号编号 × 10000 + 1（10001、20001…），老的是 4 位；和 App 一样认 4～9 位。
        if not re.fullmatch(r'[0-9]{4,9}', item['endpoint']) or not re.fullmatch(r'[0-9]{4,9}', item['username']) \
                or not re.fullmatch(r'[A-Za-z0-9_-]{8,128}', item['password']):
            raise ValueError('invalid web endpoint %r' % item.get('endpoint'))
        name = item['endpoint']
        out.append(f'''
[{name}]
type=endpoint
transport=transport-simvoice-ws
context=from-simvoice-voice
disallow=all
allow=ulaw,alaw,opus
auth=auth-{name}
aors={name}
direct_media=no
rtp_symmetric=yes
force_rport=yes
rewrite_contact=yes
dtmf_mode=rfc4733
webrtc=yes
ice_support=yes
rtp_timeout=90
timers=no
[auth-{name}]
type=auth
auth_type=userpass
username={item['username']}
password={item['password']}
[{name}]
type=aor
max_contacts=5
remove_existing=yes
qualify_frequency=0
''')
    return ''.join(out)


def reload_confirmed(output):
    """`module reload res_pjsip.so` 的输出里每一行都是「reloaded successfully」，且有 res_pjsip.so 那一行。"""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return (any(line.startswith("Module 'res_pjsip.so' reloaded successfully") for line in lines)
            and all(line.rstrip('.').endswith('reloaded successfully') for line in lines))


def missing_endpoints(endpoints):
    """主控发来的端点里，Asterisk 运行态没有的（重载后核对用）。"""
    wanted = {item['endpoint'] for kind in ('gateways', 'apps', 'web') for item in (endpoints.get(kind) or [])}
    result = subprocess.run(['asterisk', '-rx', 'pjsip show endpoints'], capture_output=True, timeout=30)
    text = result.stdout.decode(errors='replace') if isinstance(result.stdout, bytes) else (result.stdout or '')
    loaded = {parts[1] for parts in (line.split() for line in text.splitlines())
              if len(parts) > 1 and parts[0] == 'Endpoint:'}
    return sorted(wanted - loaded)


def apply_endpoints(endpoints, conf=ENDPOINT_CONF, reload=True):
    """账号有变化才写文件并重载；返回是否变化。主控发来空列表时保留现有配置。"""
    if not endpoints or not endpoints.get('gateways') or not endpoints.get('apps'):
        return False
    text = render_endpoints(endpoints)
    path = Path(conf)
    pending = path.with_name(path.name + '.reload-pending')
    if path.exists() and path.read_text() == text and not pending.exists():
        return False
    with tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False) as temp:
        temp.write(text)
    os.chmod(temp.name, 0o640)
    os.chown(temp.name, -1, path.parent.stat().st_gid)
    os.replace(temp.name, path)
    if reload:
        # 重载失败（或超时）留个标记，下一轮即使文件没变也再重载，直到成功。
        pending.touch()
        result = subprocess.run(['asterisk', '-rx', 'module reload res_pjsip.so'], capture_output=True, timeout=30)
        output = result.stdout.decode(errors='replace') if isinstance(result.stdout, bytes) else (result.stdout or '')
        # asterisk -rx 的退出码不反映模块重载结果：要看输出明确写着成功，失败 / 排队 / 正在重载都留标记下轮再试
        if result.returncode != 0 or not reload_confirmed(output):
            raise RuntimeError('pjsip reload not confirmed: %s' % (output or str(result.stderr))[:200])
        # 配置写错时 Asterisk 会保留旧对象、照样回成功：再核对每个端点都已加载
        missing = missing_endpoints(endpoints)
        if missing:
            raise RuntimeError('endpoints not loaded after reload: %s' % ' '.join(missing[:10]))
        pending.unlink(missing_ok=True)
    return True


def pending(root):
    with storage.connection(root) as db:
        return [dict(row) for row in db.execute(
            "SELECT id,number,direction,kind,created_at,device_id FROM recordings WHERE status='ready'")]


def forget(root, ident):
    storage.path(root, ident).unlink(missing_ok=True)
    with storage.connection(root) as db:
        db.execute('DELETE FROM recordings WHERE id=?', (ident,))


def upload(root, item):
    number = (item['number'] or '').encode()[:80].hex()
    command = SSH + [' '.join(['recording', item['id'], str(item['device_id']), item['direction'],
                               item['kind'], '%.3f' % item['created_at'], number])]
    with storage.path(root, item['id']).open('rb') as audio:
        return subprocess.run(command, stdin=audio, capture_output=True, timeout=600).returncode == 0


def sync_state(root):
    result = subprocess.run(SSH + ['state'], capture_output=True, timeout=30)
    if result.returncode != 0:
        print('state failed: %s' % result.stderr[:200], file=sys.stderr, flush=True)
        return
    data = json.loads(result.stdout)
    if data.get('endpoints'):
        render_endpoints(data['endpoints'])   # 先整份校验：坏数据既不应用策略也不写端点
    apply_state(root, data)
    apply_endpoints(data.get('endpoints'))


def cycle(root=ROOT):
    # 取状态 / 应用 / 每份录音上传各自独立：一处出错（超时、坏数据、重载失败）不挡后面的。
    try:
        sync_state(root)
    except Exception as error:
        print('state sync failed: %s: %s' % (type(error).__name__, error), file=sys.stderr, flush=True)
    for item in pending(root):
        try:
            ok = upload(root, item)
        except Exception as error:
            ok = False
            print('upload error: %s: %s' % (item['id'], type(error).__name__), file=sys.stderr, flush=True)
        if ok:
            forget(root, item['id'])
        else:
            print('upload failed: %s' % item['id'], file=sys.stderr, flush=True)
    # 录失败的空文件留着没用，也传不了。
    with storage.connection(root) as db:
        failed = [row['id'] for row in db.execute("SELECT id FROM recordings WHERE status='failed'")]
    for ident in failed:
        forget(root, ident)


def main():
    site_config.require_configured()
    # 节点上的语音库也要迁移（加列等）：和主控一样在启动时跑一次 init，幂等。
    storage.init(ROOT, {})
    while True:
        try:
            cycle()
        except Exception as error:
            print('cycle error: %s: %s' % (type(error).__name__, error), file=sys.stderr, flush=True)
        time.sleep(15)


if __name__ == '__main__':
    main()
