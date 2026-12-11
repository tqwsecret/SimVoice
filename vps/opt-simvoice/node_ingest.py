#!/usr/bin/python3
"""美国主控这边：语音节点（如香港）通过受限 SSH 密钥调用的唯一入口。

只有两个动作，由 authorized_keys 的 command= 强制进入这里：
  state                          把账号策略和录音/接听设置发给节点
  recording <id> <设备> <方向> <类型> <时间> <号码hex>   收一段录音（wav 走 stdin）
收到的录音和本机录音走同一套流程：转写、通知、App 列表都不用区分来源。
"""
import json, os, re, sys, tempfile
from pathlib import Path
import voice_storage as storage

ROOT = '/var/lib/simvoice-voice'
MAX_AUDIO = 256 * 1024 * 1024
ASTERISK = '/etc/asterisk'
ENDPOINT_FILES = ('pjsip.conf', 'simvoice-app.conf', 'simvoice-gateways.conf', 'simvoice-apps.conf',
                  'simvoice-web-endpoints.conf')


def voice_endpoints(policy, conf_dir=ASTERISK):
    """导出节点要配置的账号：已分配的网关端点和 App 端点。

    节点只负责转发，账号的权威来源是主控；这样新加的 SIM 和账号不用再去节点手工配。
    """
    sections = []
    for name in ENDPOINT_FILES:
        try:
            text = (Path(conf_dir) / name).read_text()
        except OSError:
            continue
        current = None
        for line in text.splitlines():
            line = line.split(';', 1)[0].strip()
            found = re.fullmatch(r'\[([^\]]+)\]', line)
            if found:
                current = dict(_name=found.group(1))
                sections.append(current)
            elif current is not None and '=' in line:
                key, _, value = line.partition('=')
                current[key.strip()] = value.strip()
    auths = {s['_name']: s for s in sections if s.get('type') == 'auth'}
    gateways = set((policy.get('device_endpoints') or {}).values())
    # 网页版 WebRTC 端点（3001 起）单独一类：节点要用 WSS 传输 + DTLS/ICE，不能当普通 App 端点渲染。
    web = set((policy.get('web_endpoints') or {}).values())
    apps = set(policy.get('endpoints') or {}) - web
    # 走中转线路（阿里云）的网关：节点在 SDP 里报中转 IP，板子的语音先到中转机再转来。
    relays = policy.get('relay_endpoints') or {}
    # 语音加密（DTLS-SRTP）的网关：板子报了能力、主控判定要开（server.dtls_on）。
    dtls = set(policy.get('dtls_endpoints') or [])
    result = dict(gateways=[], apps=[], web=[])
    for section in sections:
        name = section['_name']
        if section.get('type') != 'endpoint' or name not in gateways | apps | web:
            continue
        auth = auths.get(section.get('auth'))
        if not auth or not auth.get('password'):
            continue
        kind = 'gateways' if name in gateways else ('web' if name in web else 'apps')
        item = dict(endpoint=name, username=auth.get('username', name), password=auth['password'],
                    dtmf_mode=section.get('dtmf_mode', 'rfc4733'))
        if kind == 'gateways' and relays.get(name):
            item['media_address'] = relays[name]
        if kind == 'gateways' and name in dtls:
            item['dtls'] = True
        result[kind].append(item)
    return result


def state(root, conf_dir=ASTERISK):
    with storage.connection(root) as db:
        ids = [row['device_id'] for row in db.execute('SELECT device_id FROM device_settings')]
    # 只发生效的覆盖：上一任机主留下的（早于换机主）不发给节点。
    overrides = {str(device): values for device in ids
                 for values in [storage.device_settings(root, device)] if values}
    # 只发节点振铃和授权要用的归属信息；推送 token、账号详情不离开主控。
    policy = storage.policy(root)
    shared = {key: policy[key] for key in ('version', 'admin', 'devices', 'device_endpoints') if key in policy}
    if 'endpoints' in policy:
        shared['endpoints'] = {name: {'owner': info.get('owner')} for name, info in policy['endpoints'].items()}
    # 网页端点映射也必须给节点：节点来电时才能知道该振铃哪个网页分机。
    if 'web_endpoints' in policy:
        shared['web_endpoints'] = policy['web_endpoints']
    return dict(policy=shared, settings=storage.settings(root), device_settings=overrides,
                endpoints=voice_endpoints(policy, conf_dir))


def ingest(root, args, stream):
    ident, device, direction, kind, created, number_hex = args
    if not re.fullmatch(r'[0-9a-f]{32}', ident) or not re.fullmatch(r'[0-9]{1,6}', device) \
            or direction not in ('inbound', 'outbound') or kind not in ('manual', 'automatic') \
            or not re.fullmatch(r'[0-9]{1,12}(\.[0-9]{1,6})?', created) \
            or not re.fullmatch(r'([0-9a-f]{2}){0,80}', number_hex):
        raise ValueError('invalid recording metadata')
    number = bytes.fromhex(number_hex).decode('utf-8', 'replace')
    # 已经删除或进了回收站的录音（节点没收到上次的确认、又重传）：只确认，不重新入库。
    if storage.is_gone(root, ident):
        while stream.read(65536):
            pass
        return
    target = storage.path(root, ident)
    # 先收进临时文件（只动自己建的临时文件）；持写锁复核墓碑后才发布到正式路径，
    # 绝不在复核失败时删正式路径上的文件——那可能是回收站搬迁还没挪走的唯一一份音频。
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as temp:
            tmp = Path(temp.name)
            total = 0
            while True:
                block = stream.read(min(65536, MAX_AUDIO - total + 1))
                if not block:
                    break
                total += len(block)
                if total > MAX_AUDIO:
                    raise ValueError('recording too large')
                temp.write(block)
        os.chmod(tmp, 0o660)
        # 文件 rename 与 SQLite 提交在同一把写锁里：若上次在两者之间崩溃，重传会补全数据库，
        # 不会只因 wav 已存在就让节点删除唯一剩余副本。
        owner = storage.owner_at(root, device, float(created))
        with storage.connection(root) as db:
            # 和删除 / 搬回收站共用写锁：检查、发布、入库之间不会插进删除。已删 / 在回收站 → 只确认。
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT 1 FROM recordings_gone WHERE id=? UNION ALL SELECT 1 FROM recordings_trash WHERE id=?",
                          (ident, ident)).fetchone() and not db.execute(
                              "SELECT 1 FROM recordings WHERE id=?", (ident,)).fetchone():
                return
            if not target.exists():
                os.replace(tmp, target)
                tmp = None
            db.execute('INSERT OR IGNORE INTO recordings(id,number,direction,kind,created_at,status,duration,device_id,owner_id) '
                       'VALUES(?,?,?,?,?,?,0,?,?)',
                       (ident, number, direction, kind, float(created), 'recording', int(device), owner))
            # 重传同一段：上次没算出归属的才补上，已有归属不改。
            db.execute('UPDATE recordings SET owner_id=? WHERE id=? AND owner_id IS NULL', (owner, ident))
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
    storage.finish(root, ident)


def main():
    os.umask(0o007)
    args = os.environ.get('SSH_ORIGINAL_COMMAND', '').split()
    if args == ['state']:
        print(json.dumps(state(ROOT)))
    elif len(args) in (6, 7) and args[0] == 'recording':
        # 号码为空时 split 会少一段，这里补回空串。
        ingest(ROOT, (args[1:] + [''])[:6], sys.stdin.buffer)
    else:
        raise SystemExit('unknown command')


if __name__ == '__main__':
    main()
