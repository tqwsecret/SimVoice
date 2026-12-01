#!/usr/bin/python3
"""Telegram notification outbox (shared by transcripts, SMS and call events).

The transcription worker is network-denied, so it may only append to `tg_outbox`.
This module's `run()` is the separate sender process that owns the network calls.
【2026-10-17 方案A】短信/来电的通知也走这条队列：设备侧不再直接连 Telegram（大陆网络到不了
api.telegram.org），改由 server.py 收到设备上报后往这里排队，由本发送器统一发出。

【每账号独立 TG 2026-10-31】从「全局一套 bot」升级为「每个账号自己的 bot/chat」：
  · `tg_account` 存每个账号的 bot token、chat id 与开关（由 App 通过 /v1/telegram 配置）；
  · `tg_outbox.owner_id` 记下这条消息属于哪个账号，发送时按该账号的配置投递；
  · 管理员账号没配置自己的 bot 时回落进程环境变量（老部署行为不变）；普通账号没配置就不发，
    绝不借用管理员或别人的 bot —— 这是跨账号泄露的最后一道闸。

去重只保证「同一个 id 只排一行」：录音用 32 位录音 id 当主键，短信/来电用事件 id
（device:…、device:…#state）当主键，重复上报不会重复通知。
**但「接收方绝不会重复收到」是不成立的**：外部发送（Telegram 已接受）与本地落库（sent）之间
有一个无法消除的窗口，进程若在此窗口崩溃，那条消息只能标成 'unknown' 而不再重发
（宁可漏一条，不重复发）。Credentials come from the database / environment, never from code.
"""
import json, os, sqlite3, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
import voice_storage as storage
import apns
import notify_channels

ATTEMPTS = 3
LIMIT = 3500  # Telegram accepts 4096 characters per message.
CST = timezone(timedelta(hours=8))  # Phone and user live in China (no DST).

def init(db):
    db.execute('''CREATE TABLE IF NOT EXISTS tg_outbox (
        id TEXT PRIMARY KEY, message TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
        attempts INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL,
        sent_at REAL, error TEXT NOT NULL DEFAULT '', owner_id INTEGER)''')
    # 老库补列：没有 owner_id 的历史行一律按「管理员/全局 env」的旧路径发送。
    if 'owner_id' not in {row[1] for row in db.execute('PRAGMA table_info(tg_outbox)')}:
        db.execute('ALTER TABLE tg_outbox ADD COLUMN owner_id INTEGER')
    # 每账号自己的 Telegram 配置（token/chat 属于该账号，不与其他账号共用）。
    db.execute('''CREATE TABLE IF NOT EXISTS tg_account (
        owner_id INTEGER PRIMARY KEY, bot_token TEXT NOT NULL DEFAULT '',
        chat_id TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL DEFAULT 0)''')

    db.execute('''CREATE TABLE IF NOT EXISTS policy_state (
        key TEXT PRIMARY KEY, value TEXT NOT NULL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS policy_push_token (
        token TEXT PRIMARY KEY, owner_id INTEGER NOT NULL,
        disabled INTEGER NOT NULL DEFAULT 0)''')
    db.execute('''CREATE TABLE IF NOT EXISTS policy_account (
        owner_id INTEGER PRIMARY KEY, disabled INTEGER NOT NULL DEFAULT 0,
        notify_app INTEGER NOT NULL DEFAULT 1, notify_telegram INTEGER NOT NULL DEFAULT 1)''')

    # Preserve uncertain legacy sends rather than replaying old phone alerts.
    fresh = not db.execute("SELECT 1 FROM sqlite_master WHERE name='transcript_push'").fetchone()
    db.execute("CREATE TABLE IF NOT EXISTS transcript_push (id TEXT PRIMARY KEY, state TEXT NOT NULL, attempted_at REAL NOT NULL)")
    if fresh:
        db.execute("INSERT INTO transcript_push SELECT id,'unknown',? FROM tg_outbox WHERE length(id)=32", (time.time(),))

def push_transcript_once(root, owner_id, ident):
    # Commit before network I/O. Interrupted attempts must not be retried by TG.
    with storage.connection(root) as db:
        claimed = db.execute("INSERT OR IGNORE INTO transcript_push VALUES(?,'attempting',?)",
                             (ident, time.time())).rowcount
    if not claimed:
        return
    push_transcript_apns(root, owner_id, ident)
    with storage.connection(root) as db:
        db.execute("UPDATE transcript_push SET state='attempted' WHERE id=?", (ident,))

def compose(row):
    stamp = datetime.fromtimestamp(row['created_at'], CST).strftime('%Y-%m-%d %H:%M')
    text = row['text'].strip()
    if len(text) > LIMIT:
        text = text[:LIMIT] + '…（内容过长，已截断）'
    direction = '来电' if row['direction'] == 'inbound' else '去电'
    return ('📞 通话转写\n'
            '号码: ' + (row['number'] or '未知') + '\n'
            '方向: ' + direction + '\n'
            '时间: ' + stamp + '\n'
            '时长: ' + '%.0f' % (row['duration'] or 0) + ' 秒\n'
            '内容:\n' + text)

def admin_id(root):
    """管理员账号 id（由服务端写进 policy.json）；读不到返回 None。"""
    try:
        return int(storage.policy(root).get('admin'))
    except (TypeError, ValueError):
        return None

def owner_of(root, ident):
    """这段录音属于哪个账号。策略缺失 / 设备不在表里 → None（宁可漏发，绝不回退管理员）。"""
    policy = storage.policy(root)
    if not policy:
        return None
    device = storage.recording_device(root, ident)
    owner = policy.get('devices', {}).get(str(device))
    if owner is None:
        return None
    try:
        return int(owner)
    except (TypeError, ValueError):
        return None

def account(db, owner_id):
    """某账号的 TG 配置行（没有就 None）。"""
    try:
        return db.execute('SELECT bot_token,chat_id,enabled FROM tg_account WHERE owner_id=?',
                          (int(owner_id),)).fetchone()
    except Exception:
        return None

def save_account(db, owner_id, bot_token, chat_id, enabled):
    db.execute('INSERT INTO tg_account(owner_id,bot_token,chat_id,enabled,updated_at) VALUES(?,?,?,?,?) '
               'ON CONFLICT(owner_id) DO UPDATE SET bot_token=excluded.bot_token, chat_id=excluded.chat_id, '
               'enabled=excluded.enabled, updated_at=excluded.updated_at',
               (int(owner_id), bot_token, chat_id, 1 if enabled else 0, time.time()))

def api_url(token):
    return 'https://api.telegram.org/bot' + token + '/sendMessage'

def target(root, owner_id=None):
    """这个账号发 TG 用的 (api, chat_id)。

    顺序：账号自己的配置（启用且 token/chat 齐全）→ 管理员回落进程环境变量 → 其余一律空。
    普通账号永远拿不到管理员或别人的 bot，避免跨账号泄露。
    """
    if owner_id is not None and root:
        try:
            # 只读：发送/轮询进程可能没有建表权限；表不存在时按「未配置」处理即可。
            with storage.connection(root) as db:
                row = account(db, owner_id)
            if row and row['bot_token'] and row['chat_id']:
                # 明确配置过：启用就用自己的 bot；关掉就不发（管理员也不再回落全局，避免「关了还收到」）。
                return (api_url(row['bot_token']), row['chat_id']) if row['enabled'] else ('', '')
        except Exception:
            pass
        if owner_id != admin_id(root):
            return '', ''
    return os.environ.get('SIMVOICE_TELEGRAM_API', ''), os.environ.get('SIMVOICE_TELEGRAM_CHAT_ID', '')

def has_target(root, owner_id):
    api, chat = target(root, owner_id)
    return bool(api and chat)

def wants_telegram(root, owner_id):
    """这个账号要不要收 Telegram 通知：账号自己的偏好优先，没设过就用全局开关。

    【N1-B 2026-11-02】改读 voice 库 policy_account 权威表（不再依赖 policy.json），
    表里没有该行时才回落到 policy.json（升级窗口兼容）。
    【N2 2026-11-02】已停用账户一律不发：disabled=1 时直接返回 False。
    """
    try:
        if owner_id is not None:
            with storage.connection(root) as db:
                init(db)
                acc = db.execute("SELECT disabled, notify_telegram FROM policy_account WHERE owner_id=?",
                                 (int(owner_id),)).fetchone()
            if acc is not None:
                if acc["disabled"]:
                    return False
                return bool(acc["notify_telegram"])
            # 回落：老 policy.json（升级窗口 / 尚未跑过 write_policy）
            policy = storage.policy(root)
            prefs = (policy.get('accounts') or {}).get(str(int(owner_id))) or {}
            if prefs.get('disabled'):
                return False
            if 'notify_telegram' in prefs:
                return bool(prefs['notify_telegram'])
            # 普通账号没设过 → 默认开；只有管理员沿用全局设置（老部署行为不变）。
            if int(owner_id) != admin_id(root):
                return True
        with storage.connection(root) as db:
            row = db.execute('SELECT data FROM settings WHERE id=1').fetchone()
        return bool(json.loads(row[0]).get('notify_telegram', True)) if row else True
    except Exception:
        return True

def notify(root, ident):
    """Queue one transcript notification. Called by the network-denied worker; never raises.

    【转写 APNs 2026-10-31】只要转写完成且有文字就入队（不再用 Telegram 开关挡住）：
    APNs 推送与 TG 是两条独立通道，用户可能关了 TG 但仍想收到手机通知。
    TG 发不发由 run() 里的 wants_telegram 决定；APNs 总是发。
    """
    try:
        owner = owner_of(root, ident)
        if owner is None:
            return
        with storage.connection(root) as db:
            row = db.execute("SELECT r.number,r.direction,r.created_at,r.duration,t.text,t.status "
                             "FROM recordings r JOIN transcripts t ON t.id=r.id WHERE r.id=? AND r.status='ready'",
                             (ident,)).fetchone()
            if not row or row['status'] != 'done' or not row['text'].strip():
                return
            # Idempotent: one notification per recording, however often this runs.
            db.execute('INSERT OR IGNORE INTO tg_outbox(id,message,created_at,owner_id) VALUES(?,?,?,?)',
                       (ident, compose(row), time.time(), owner))
            notify_channels.enqueue(db, ident, compose(row), owner)
    except Exception:
        # A notification is best effort and must never fail a finished transcription.
        pass

def wants_app_push(root, owner_id):
    """这个账号要不要收「转写完成」的 App 推送。读 voice 库 policy_account 权威表。

    【R2 2026-11-01】关掉时必须真的不发；没记录/缺失一律按开（老行为）。
    【N2 2026-11-02】已停用账户一律不发转写推送。
    【N1-B 2026-11-02】权威来源是 voice 库 policy_account，policy.json 仅作升级窗口回落。
    """
    try:
        with storage.connection(root) as db:
            init(db)
            acc = db.execute("SELECT disabled, notify_app FROM policy_account WHERE owner_id=?",
                             (int(owner_id),)).fetchone()
        if acc is not None:
            if acc["disabled"]:
                return False
            return bool(acc["notify_app"])
        # 回落：老 policy.json
        policy = storage.policy(root) or {}
        prefs = (policy.get('accounts') or {}).get(str(int(owner_id))) or {}
        if prefs.get('disabled'):
            return False
        return bool(prefs.get('notify_app', True))
    except Exception:
        return True

def _read_main_push(db_path, owner_id):
    """发送前从主库（唯一权威）复核账号资格与当前有效的 alert token。

    返回 (tokens, allowed)。主库不可读/不存在会抛异常，由调用方失败关闭。
    【N1/C2 2026-11-02】voice 库副本可能因连接失败而陈旧，且它自己无法判断是否已过期；
    只有这里读到的归属、停用标志与 notify_app 才允许投递。
    """
    uri = "file:%s?mode=ro" % urllib.parse.quote(os.path.abspath(db_path), safe="/")
    db = sqlite3.connect(uri, uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        user = db.execute("SELECT disabled FROM users WHERE id=?", (int(owner_id),)).fetchone()
        if user is None or user["disabled"]:
            return [], False
        row = db.execute("SELECT data FROM user_preferences WHERE owner_id=?",
                         (int(owner_id),)).fetchone()
        prefs = {}
        if row is not None:
            try:
                prefs = json.loads(row["data"])
            except (TypeError, ValueError):
                prefs = {}
        if isinstance(prefs, dict) and prefs.get("notify_app") is False:
            return [], False
        tokens = [r["token"] for r in db.execute(
            "SELECT token FROM push_tokens WHERE user_id=? AND kind='alert'",
            (int(owner_id),))]
        return tokens, True
    finally:
        db.close()

def push_transcript_apns(root, owner_id, ident):
    """把「转写完成」推到这个账号的手机。

    【N1 2026-11-02】voice 库 policy_* 只是缓存：可能因为「主库已提交、副本写入失败」
    而陈旧（status 仍是 ok），它自身无法证明新鲜度。因此发送前必须从主库重读
    token 归属、账户停用与 notify_app；读不到主库或复核不通过就失败关闭，
    绝不按旧归属投递。policy_state.status != 'ok' 时同样停发（保留两阶段失败关闭）。
    """
    try:
        if owner_id is None:
            return
        owner_id = int(owner_id)
        with storage.connection(root) as db:
            init(db)
            state = {row["key"]: row["value"]
                     for row in db.execute("SELECT key,value FROM policy_state")}
            if state.get("status") != "ok":
                return   # 失败关闭：策略缓存未就绪，绝不投递
            row = db.execute("SELECT number,direction FROM recordings WHERE id=?", (ident,)).fetchone()
        main_db = state.get("main_db", "")
        if not main_db:
            return       # 无法确认权威归属 → 失败关闭
        tokens, allowed = _read_main_push(main_db, owner_id)
        if not allowed or not tokens:
            return
        number = (row['number'] if row and row['number'] else '未知号码')
        direction = '来电' if (row and row['direction'] == 'inbound') else '去电'
        apns.enqueue(tokens, '通话转写完成', '%s · %s' % (direction, number),
                     ident=ident, background=False)
    except Exception as error:
        print("push_transcript_apns: %s: %s" % (type(error).__name__, error))

def send(message, owner_id=None, root=None):
    """Post one message. Returns None on success, otherwise a short non-secret code."""
    api, chat = target(root, owner_id)
    if not api or not chat:
        return 'not_configured'
    body = json.dumps(dict(chat_id=chat, text=message, disable_web_page_preview=True)).encode()
    request = urllib.request.Request(api, data=body, headers={'Content-Type': 'application/json'}, method='POST')
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return None if response.status == 200 else 'http_' + str(response.status)
    except urllib.error.HTTPError as failure:
        return 'http_' + str(failure.code)
    except (urllib.error.URLError, OSError):
        return 'network'

def run(root):
    """Send at most one due notification. Bounded retries, then failed."""
    with storage.connection(root) as db:
        init(db)
        db.execute("DELETE FROM transcript_push WHERE id NOT IN (SELECT id FROM recordings)")
        db.execute("UPDATE tg_outbox SET status='unknown' WHERE status='sending'")  # Interrupted send: do not resend.
        # 只清理「看起来是录音 id（32 位十六进制）且录音已不存在」的行，别误删短信/来电通知。
        db.execute("DELETE FROM tg_outbox WHERE length(id)=32 AND id NOT IN (SELECT id FROM recordings)")
        rows = [dict(row) for row in db.execute(
            "SELECT id,message,owner_id FROM tg_outbox WHERE status='queued' ORDER BY created_at LIMIT 200")]
    # 先给每条排队的转写推一次手机通知（与 TG 独立）。
    # 短信/来电的通知 id 不是 32 位录音 id，跳过（它们的 APNs 由 server.py 直接推）。
    for row in rows:
        if len(row['id']) == 32:
            push_transcript_once(root, row['owner_id'], row['id'])
    keep = []
    for row in rows:
        if wants_telegram(root, row['owner_id']) and has_target(root, row['owner_id']):
            keep.append(row)
        else:
            with storage.connection(root) as db:
                db.execute("DELETE FROM tg_outbox WHERE id=? AND status='queued'", (row['id'],))
    if not keep:
        return
    row = keep[0]
    with storage.connection(root) as db:
        db.execute("UPDATE tg_outbox SET status='sending' WHERE id=?", (row['id'],))
    error = send(row['message'], row['owner_id'], root)
    with storage.connection(root) as db:
        if error is None:
            db.execute("UPDATE tg_outbox SET status='sent',sent_at=?,error='' WHERE id=?", (time.time(), row['id']))
        else:
            db.execute("UPDATE tg_outbox SET status=CASE WHEN attempts+1>=? THEN 'failed' ELSE 'queued' END,"
                       "attempts=attempts+1,error=? WHERE id=?", (ATTEMPTS, error, row['id']))

def account_active(root, owner_id):
    """第三方转发只看账户是否停用；每个渠道有自己的开关。"""
    try:
        with storage.connection(root) as db:
            init(db)
            row = db.execute("SELECT disabled FROM policy_account WHERE owner_id=?", (int(owner_id),)).fetchone()
        return not (row and row["disabled"])
    except (sqlite3.Error, TypeError, ValueError):
        return False

def run_channels(root):
    notify_channels.run(lambda: storage.connection(root), lambda owner: account_active(root, owner))

if __name__ == '__main__':
    voice_root = os.environ.get('SIMVOICE_VOICE_ROOT', '/var/lib/simvoice-voice')
    # 两条通道互不影响：一条出错不能挡住另一条。
    try:
        run(voice_root)
    finally:
        run_channels(voice_root)
