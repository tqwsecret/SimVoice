"""Private local recordings; only finalized WAV files are exposed over the API."""
import json, os, re, sqlite3, time, uuid, wave
from pathlib import Path
from contextlib import contextmanager

# 这几项只属于「单台 SIM 设备」，没有覆盖时的固定默认值（不再继承 App 全局设置）。
DEVICE_DEFAULTS = {"answer_mode": "off", "answer_delay": 20, "recording": "off",
                   "transcribe_language": "auto", "transcribe_language_used": ""}

@contextmanager
def connection(root):
    db=sqlite3.connect(str(Path(root)/'voice.sqlite3'),timeout=10)
    db.row_factory=sqlite3.Row
    try:
        with db: yield db
    finally: db.close()

def init(root, defaults):
    root=Path(root); root.mkdir(parents=True,exist_ok=True)
    (root/'recordings').mkdir(exist_ok=True)
    with connection(root) as db:
        # recordings 加 device_id（这段录音是哪台蜂窝网关的通话）；device_settings
        # 存「单台网关的设置覆盖」（没有覆盖时用全局设置，见 settings_for）。
        db.executescript('''CREATE TABLE IF NOT EXISTS settings(id INTEGER PRIMARY KEY,data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS recordings(id TEXT PRIMARY KEY,number TEXT,direction TEXT,kind TEXT,created_at REAL,status TEXT,duration REAL DEFAULT 0,device_id INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE IF NOT EXISTS device_settings(device_id INTEGER PRIMARY KEY,data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS policy_state(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS policy_push_token(token TEXT PRIMARY KEY,owner_id INTEGER NOT NULL,disabled INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS policy_account(owner_id INTEGER PRIMARY KEY,disabled INTEGER NOT NULL DEFAULT 0,notify_app INTEGER NOT NULL DEFAULT 1,notify_telegram INTEGER NOT NULL DEFAULT 1);''')
        if 'device_id' not in {r[1] for r in db.execute("PRAGMA table_info(recordings)")}:
            db.execute('ALTER TABLE recordings ADD COLUMN device_id INTEGER NOT NULL DEFAULT 1')
        # 【设备管理 2026-11-24】录音归属到账户（录的时候设备是谁的）：转让 / 移除后，新机主看不到旧录音，
        # 原机主仍能看到自己的。老行只回填一次（按回填那一刻的机主），之后不再按当前机主改写。
        if 'owner_id' not in {r[1] for r in db.execute("PRAGMA table_info(recordings)")}:
            db.execute('ALTER TABLE recordings ADD COLUMN owner_id INTEGER')
        # 设备单独设置记保存时间：早于这台最近一次换机主的覆盖一律不生效（新机主不继承上一任的自动接听 / 录音），
        # 清理也只删早于换机主时间的那份，新机主刚保存的不会被误删。
        if 'updated_at' not in {r[1] for r in db.execute("PRAGMA table_info(device_settings)")}:
            db.execute('ALTER TABLE device_settings ADD COLUMN updated_at REAL')
            # 保存时间为空的老覆盖由主控启动时迁移（server.migrate_device_settings_stamp）：
            # 有上一任待清的就删掉，否则盖成现机主的。
        # 回收站：整行搬家（不加删除标记，现有查询都不用改）；音频移到 trash/ 目录。
        db.executescript('''CREATE TABLE IF NOT EXISTS recordings_trash(id TEXT PRIMARY KEY,number TEXT,direction TEXT,kind TEXT,created_at REAL,status TEXT,duration REAL DEFAULT 0,device_id INTEGER NOT NULL DEFAULT 1,owner_id INTEGER,trash_id TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS transcripts_trash(id TEXT PRIMARY KEY,data TEXT NOT NULL,trash_id TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS recordings_gone(id TEXT PRIMARY KEY,at REAL NOT NULL);
        -- 每批回收站固定的录音清单：部分恢复后再永久删除，也按清单把已恢复的那几段一起删。
        CREATE TABLE IF NOT EXISTS trash_manifest(trash_id TEXT NOT NULL,id TEXT NOT NULL,PRIMARY KEY(trash_id,id));
        -- 回收站批次当前的执行编号（主库 claim 时同步写过来）：语音库里每一步写入都在同一事务里核对，
        -- 被接手的旧请求即使通过了主库续租，也写不进来。
        CREATE TABLE IF NOT EXISTS trash_ops(trash_id TEXT PRIMARY KEY,token TEXT NOT NULL);''')
        # 升级前已在回收站的批次补清单（幂等）：部分恢复后永久删除也能按清单删净。
        db.execute("INSERT OR IGNORE INTO trash_manifest(trash_id,id) SELECT trash_id,id FROM recordings_trash")
        (root/'trash').mkdir(exist_ok=True)
        import transcription, tg_notify
        transcription.init(db)
        tg_notify.init(db)
        db.execute('INSERT OR IGNORE INTO settings VALUES(1,?)',(json.dumps(defaults),))
    os.chmod(root/'voice.sqlite3',0o660)

def settings(root):
    with connection(root) as db: return json.loads(db.execute('SELECT data FROM settings WHERE id=1').fetchone()[0])

POLICY_NAME = 'policy.json'

def policy(root):
    try:
        return json.loads((Path(root) / POLICY_NAME).read_text())
    except (OSError, ValueError):
        return {}

def account_for_device(root, device_id):
    """这台设备所属账号的设置（{'transcribe','retention_days'}）；查不到返回空 dict。"""
    data = policy(root)
    try:
        owner = data.get('devices', {}).get(str(int(device_id)))
    except (ValueError, TypeError):
        return {}
    if owner is None: return {}
    account = data.get('accounts', {}).get(str(owner), {})
    return {key: account[key] for key in ('transcribe', 'retention_days') if key in account}

def owner_at(root, device_id, at):
    """ 录音那一刻（at）这台设备的机主：按 policy.json 的 owner_log（时间, 原机主, 新机主）倒推；
    at 之后有过变更 → 取第一次变更的原机主；没有 → 现在的机主。无主记 0。"""
    data = policy(root)
    log = (data.get('owner_log') or {}).get(str(int(device_id))) or []
    try:
        for change_at, old, _new in log:
            if float(change_at) > float(at):
                return int(old) if old is not None else 0
    except (TypeError, ValueError):
        pass
    return owner_for_device(root, device_id)

def owner_for_device(root, device_id):
    """ 新录音的归属：policy.json 里这台设备现在的机主；设备无主记 0（系统，以后谁认领都看不到）。
    policy.json 读不到（还没生成 / 损坏）返回 None：退回「按设备现在属于谁」判断，不至于让机主看不到自己的录音。"""
    devices = policy(root).get('devices')
    if not isinstance(devices, dict):
        return None
    try:
        owner = devices.get(str(int(device_id)))
        return int(owner) if owner is not None else 0
    except (ValueError, TypeError):
        return None

def backfill_owners(root, mapping):
    """老录音（owner_id 为空）回填一次：mapping 是主库「设备 → 现在的机主」，无主设备给 0（系统）。
    只做一次（policy_state 记标记）：之后转让 / 移除了设备，也不会把旧录音改到新机主名下。"""
    with connection(root) as db:
        if db.execute("SELECT 1 FROM policy_state WHERE key='recording_owner_backfill'").fetchone():
            return False
        for device_id, owner in mapping.items():
            db.execute('UPDATE recordings SET owner_id=? WHERE owner_id IS NULL AND device_id=?',
                       (int(owner), int(device_id)))
        db.execute('UPDATE recordings SET owner_id=0 WHERE owner_id IS NULL')
        db.execute("INSERT OR REPLACE INTO policy_state(key,value) VALUES('recording_owner_backfill',?)",
                   (str(time.time()),))
    return True

def recording_owner(root, ident):
    """ (owner_id, device_id)；查不到返回 (None, None)。"""
    try:
        with connection(root) as db:
            row = db.execute('SELECT owner_id, device_id FROM recordings WHERE id=?', (ident,)).fetchone()
    except sqlite3.OperationalError:
        return None, None
    return (row['owner_id'], row['device_id']) if row else (None, None)

def device_settings(root, device_id=1):
    """ 读某台设备的**设置覆盖**（没写过/表还没建 → 空 dict）。

    绝不让「读覆盖」这一步失败把调用方（AGI/worker/接口）拖垮：任何异常都退回空覆盖。
    """
    try:
        with connection(root) as db:
            row = db.execute('SELECT data, updated_at FROM device_settings WHERE device_id=?', (int(device_id),)).fetchone()
    except (ValueError, TypeError, sqlite3.OperationalError):
        try:
            with connection(root) as db:
                row = db.execute('SELECT data, NULL FROM device_settings WHERE device_id=?', (int(device_id),)).fetchone()
        except (ValueError, TypeError, sqlite3.OperationalError):
            return {}
    if not row: return {}
    changed = last_owner_change(root, device_id)
    if changed is not None and (row[1] is None or float(row[1]) < changed):
        return {}       # 上一任机主留下的覆盖：新机主一律按默认
    try:
        values = json.loads(row[0])
    except ValueError:
        return {}
    return values if isinstance(values, dict) else {}

def last_owner_change(root, device_id):
    """policy.json 里这台设备最近一次换机主的时间；没有记录返回 None。"""
    try:
        log = (policy(root).get('owner_log') or {}).get(str(int(device_id))) or []
        return max(float(item[0]) for item in log) if log else None
    except (TypeError, ValueError):
        return None

def settings_for(root, device_id=1):
    """ 某台网关的**有效设置**。

    【2026-10-30 用户明确要求】自动接听、响铃秒数、录音范围、识别语言**只按这台 SIM 设备**：
    有覆盖就用覆盖；没有覆盖就用固定默认值（关闭接听/20 秒/不录音/自动识别），
    **绝不回落到 App 的全局设置** —— 否则「改全局没生效 / 单卡覆盖偷偷生效」会互相打架。
    （全局设置里这几项只是老接口的兼容字段，拨号计划已经不看它们了。）
    """
    result = {**settings(root), **DEVICE_DEFAULTS}
    result.update(device_settings(root, device_id))
    result.update(account_for_device(root, device_id))
    return result

def save_device_settings(root, device_id, values):
    """写入某台设备的设置覆盖；values 为空 dict 表示「清除覆盖，回到全局设置」。"""
    payload = json.dumps(values if isinstance(values, dict) else {})
    with connection(root) as db:
        if values:
            db.execute('INSERT INTO device_settings(device_id,data,updated_at) VALUES(?,?,?) '
                       'ON CONFLICT(device_id) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at',
                       (int(device_id), payload, time.time()))
        else:
            db.execute('DELETE FROM device_settings WHERE device_id=?', (int(device_id),))

def save_settings(root, values):
    with connection(root) as db: db.execute('UPDATE settings SET data=? WHERE id=1',(json.dumps(values),))

def path(root, ident):
    if not re.fullmatch(r'[0-9a-f]{32}',ident): raise ValueError('Invalid recording ID')
    return Path(root)/'recordings'/(ident+'.wav')

def recording_device(root, ident):
    """ 这段录音属于哪台网关（设备号）；查不到 / 列还没补出来时一律按设备 1。"""
    try:
        with connection(root) as db:
            row=db.execute('SELECT device_id FROM recordings WHERE id=?',(ident,)).fetchone()
    except sqlite3.OperationalError:
        return 1
    return row['device_id'] if row else 1

def start(root, number, direction, kind, device_id=1):
    ident=uuid.uuid4().hex
    number=number[:80] if isinstance(number,str) else ''
    with connection(root) as db:
        db.execute('INSERT INTO recordings(id,number,direction,kind,created_at,status,duration,device_id,owner_id) '
                   'VALUES(?,?,?,?,?,?,0,?,?)',
                   (ident,number,direction,kind,time.time(),'recording',int(device_id),owner_for_device(root, device_id)))
    return ident

def audio_status(file, strict=False):
    """按 WAV 判定 (状态, 时长)：有有效音频 ready，否则 failed。
    strict=True（恢复时用）：文件不存在、格式损坏算 failed；其他读盘错误（临时 I/O）直接抛出，让调用方重试，
    不把有效录音永久标成 failed。"""
    duration=0; status='failed'
    try:
        with wave.open(str(file),'rb') as wav:
            duration=wav.getnframes()/wav.getframerate()
            if duration>0: status='ready'
    except FileNotFoundError: pass
    except (EOFError,wave.Error): pass
    except OSError:
        if strict: raise
    return status, duration

def finish(root, ident):
    status, duration = audio_status(path(root,ident))
    with connection(root) as db:
        # Idempotent: a second hangup/finalize must never revive a deleted recording.
        db.execute("UPDATE recordings SET status=?,duration=? WHERE id=? AND status='recording'",(status,duration,ident))

def listing(root, device_ids=None, limit=200, owner_id=None):
    """录音列表（新的在前）。

    【F8 修复 2026-10-30｜审计】`device_ids` 是当前账号有权的设备：必须在 **SQL 里先过滤再 LIMIT**。
    原来先取全站最新 200 条、再在 Python 里筛设备号 —— 别人录音一多，本账号的录音就会凭空消失。
    """
    sql = ("SELECT r.id,r.number,r.direction,r.kind,r.created_at,r.duration,r.device_id,"
           "COALESCE(t.status,'not_requested') AS transcript_status,COALESCE(t.text,'') AS transcript "
           "FROM recordings r LEFT JOIN transcripts t ON t.id=r.id WHERE r.status='ready'")
    args = ()
    if owner_id is not None:
        # 按账户：录的时候属于这个账户的；老的没有归属的行，退回按「这台设备现在是我的」。
        ids = sorted({int(item) for item in (device_ids or [])})
        cond = "r.owner_id=?"
        args = (int(owner_id),)
        if ids:
            cond = "(r.owner_id=? OR (r.owner_id IS NULL AND r.device_id IN (%s)))" % ",".join("?" * len(ids))
            args = (int(owner_id),) + tuple(ids)
        sql += " AND " + cond
    elif device_ids is not None:
        ids = sorted({int(item) for item in device_ids})
        if not ids: return []
        sql += " AND r.device_id IN (%s)" % ",".join("?" * len(ids))
        args = tuple(ids)
    sql += " ORDER BY r.created_at DESC LIMIT %d" % int(limit)
    with connection(root) as db:
        return [dict(r) for r in db.execute(sql, args)]

def open_audio(root, ident):
    file=path(root,ident)
    with connection(root) as db:
        if not db.execute("SELECT 1 FROM recordings WHERE id=? AND status='ready'",(ident,)).fetchone(): raise FileNotFoundError()
        # Open while holding DB lock; deletion after open is safe on POSIX.
        return file.open('rb')

def delete(root, ident):
    file=path(root,ident)
    with connection(root) as db:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute('SELECT status FROM recordings WHERE id=?',(ident,)).fetchone()
        if row and row['status']=='recording': raise ValueError('Recording in progress')
        file.unlink(missing_ok=True)
        db.execute('DELETE FROM transcripts WHERE id=?',(ident,))
        db.execute('DELETE FROM tg_outbox WHERE id=?',(ident,))
        db.execute('DELETE FROM recordings WHERE id=?',(ident,))
        mark_gone(db, [ident])

def delete_devices(root, device_ids):
    """【R8-1】注销账号：删掉这些设备名下的全部录音（含进行中的）、转写与 Telegram 待发表。

    账号注销是「立即删除」，不理会保留天数、也不跳过正在录的那一段；文件先删、索引后删，
    中途失败最多留下无主的孤儿文件，不会让索引指向已删除的音频。
    返回实际删掉的录音段数。
    """
    ids = sorted({int(item) for item in device_ids})
    if not ids: return 0
    marks = ",".join("?" * len(ids))
    with connection(root) as db:
        rows = [row[0] for row in db.execute(
            "SELECT id FROM recordings WHERE device_id IN (%s)" % marks, ids)]
        for ident in rows:
            path(root, ident).unlink(missing_ok=True)
        if rows:
            idmarks = ",".join("?" * len(rows))
            for table in ("transcripts", "tg_outbox"):
                try:
                    db.execute("DELETE FROM %s WHERE id IN (%s)" % (table, idmarks), rows)
                except sqlite3.OperationalError:
                    pass   # 老库还没建这张附属表：没有数据可删
        db.execute("DELETE FROM recordings WHERE device_id IN (%s)" % marks, ids)
        db.execute("DELETE FROM device_settings WHERE device_id IN (%s)" % marks, ids)
    return len(rows)

def delete_owner(root, owner_id, legacy_device_ids=()):
    """注销账号：删掉归属这个账号的全部录音（含转让 / 移除后留下的历史）；legacy_device_ids 里的设备上
    归属为空的极老录音也算他的。别的账户在同一台设备上的录音不动。返回删掉的段数。"""
    legacy = sorted({int(item) for item in legacy_device_ids})
    cond = "owner_id=?"
    args = [int(owner_id)]
    if legacy:
        cond = "(owner_id=? OR (owner_id IS NULL AND device_id IN (%s)))" % ",".join("?" * len(legacy))
        args += legacy
    with connection(root) as db:
        rows = [row[0] for row in db.execute("SELECT id FROM recordings WHERE " + cond, args)]
        trashed = [row[0] for row in db.execute("SELECT id FROM recordings_trash WHERE owner_id=?", (int(owner_id),))]
        for ident in rows:
            path(root, ident).unlink(missing_ok=True)
        for ident in trashed:
            # 进回收站时搬文件失败的，音频还在原目录：两处都删。
            trash_path(root, ident).unlink(missing_ok=True)
            path(root, ident).unlink(missing_ok=True)
        for ids in (rows,):
            if ids:
                marks = ",".join("?" * len(ids))
                for table in ("transcripts", "tg_outbox"):
                    try:
                        db.execute("DELETE FROM %s WHERE id IN (%s)" % (table, marks), ids)
                    except sqlite3.OperationalError:
                        pass
        if trashed:
            db.execute("DELETE FROM transcripts_trash WHERE id IN (%s)" % ",".join("?" * len(trashed)), trashed)
        db.execute("DELETE FROM recordings WHERE " + cond, args)
        db.execute("DELETE FROM recordings_trash WHERE owner_id=?", (int(owner_id),))
        mark_gone(db, rows + trashed)
    return len(rows)

def set_trash_op(root, trash_id, token):
    """主库取得执行权后同步到语音库（之前的编号随之作废）。"""
    with connection(root) as db:
        db.execute("INSERT OR REPLACE INTO trash_ops(trash_id,token) VALUES(?,?)", (trash_id, token))

def _check_op(db, trash_id, token):
    if token is None:
        return
    row = db.execute("SELECT token FROM trash_ops WHERE trash_id=?", (trash_id,)).fetchone()
    if not row or row[0] != token:
        raise RuntimeError('lost trash operation')

def mark_gone(db, ids):
    """记下已删除的录音 id：语音节点重传同一段时不再入库（见 node_ingest）。"""
    now = time.time()
    for ident in ids:
        db.execute("INSERT OR REPLACE INTO recordings_gone(id,at) VALUES(?,?)", (ident, now))

def is_gone(root, ident):
    """这段录音已删除或在回收站里：节点重传只确认，不重新入库。"""
    with connection(root) as db:
        return bool(db.execute("SELECT 1 FROM recordings_gone WHERE id=? UNION ALL "
                               "SELECT 1 FROM recordings_trash WHERE id=?", (ident, ident)).fetchone())

def trash_path(root, ident):
    if not re.fullmatch(r'[0-9a-f]{32}',ident): raise ValueError('Invalid recording ID')
    return Path(root)/'trash'/(ident+'.wav')

def trash_device(root, device_id, owner_id, trash_id, legacy_device_owned=False, before=None, token=None):
    """回收站：把「这台设备、这个机主」的已完成录音（连同转写）整行搬进 *_trash，删掉待发 TG。
    legacy_device_owned=True 时，owner_id 为空的老行也算这个机主的（这台设备当前就是他的）。
    先改数据库、提交后再移动音频文件；返回搬走的录音 id 列表（调用方据此写删除通知）。"""
    # 不跳过 status='recording' 的残留（通话中的设备 busy_reason 已挡住移除；剩下的是异常残留），整段搬走，
    # 免得永久删除漏掉、之后又被 finish 变成 ready。
    cond = "device_id=? AND (owner_id=?" + (" OR owner_id IS NULL)" if legacy_device_owned else ")")
    args = (int(device_id), int(owner_id))
    if before is not None:
        # 只搬移除那一刻之前的：补做时原机主若已重新认领，不能把认领后的新录音也卷进旧批次。
        cond += " AND created_at<=?"
        args += (float(before),)
    with connection(root) as db:
        db.execute('BEGIN IMMEDIATE')
        _check_op(db, trash_id, token)
        ids = [row[0] for row in db.execute("SELECT id FROM recordings WHERE " + cond, args)]
        if ids:
            marks = ",".join("?" * len(ids))
            db.executemany("INSERT OR IGNORE INTO trash_manifest(trash_id,id) VALUES(?,?)", [(trash_id, i) for i in ids])
            db.execute("INSERT OR REPLACE INTO recordings_trash(id,number,direction,kind,created_at,status,duration,device_id,owner_id,trash_id) "
                       "SELECT id,number,direction,kind,created_at,status,duration,device_id,?,? FROM recordings WHERE id IN (%s)" % marks,
                       (int(owner_id), trash_id, *ids))
            for row in db.execute("SELECT * FROM transcripts WHERE id IN (%s)" % marks, ids).fetchall():
                db.execute("INSERT OR REPLACE INTO transcripts_trash(id,data,trash_id) VALUES(?,?,?)",
                           (row['id'], json.dumps(dict(row)), trash_id))
            for table in ("transcripts", "tg_outbox"):
                try:
                    db.execute("DELETE FROM %s WHERE id IN (%s)" % (table, marks), ids)
                except sqlite3.OperationalError:
                    pass
            db.execute("DELETE FROM recordings WHERE id IN (%s)" % marks, ids)
    for ident in ids:
        try:
            if path(root, ident).exists():
                os.replace(path(root, ident), trash_path(root, ident))
        except OSError as error:
            print("trash move failed %s: %s" % (ident, type(error).__name__))
    return ids

def restore_trash(root, trash_id, keep_going=None, token=None):
    """回收站恢复：逐段处理——先把音频挪回原目录，确认就位后再把这一段的行（含转写）搬回原表。
    任何一段出错就抛出，已处理的保持完成，没处理的留在回收站，重试同一个恢复会接着做。返回恢复的 id 列表。"""
    with connection(root) as db:
        rows = db.execute("SELECT * FROM recordings_trash WHERE trash_id=?", (trash_id,)).fetchall()
    done = []
    for row in rows:
        if keep_going is not None and not keep_going():
            raise RuntimeError('lost trash operation')     # 执行权已被接手：停下，交给新的执行者
        ident = row['id']
        status = row['status']
        duration = row['duration']
        with connection(root) as db:
            # 文件操作前在语音库里核对一次：编号还是我的、这段还在这一批回收站里、没有被删除（墓碑）。
            db.execute('BEGIN IMMEDIATE')
            _check_op(db, trash_id, token)
            still = db.execute("SELECT 1 FROM recordings_trash WHERE id=? AND trash_id=?", (ident, trash_id)).fetchone()
            gone = db.execute("SELECT 1 FROM recordings_gone WHERE id=?", (ident,)).fetchone()
        if not still or gone:
            continue
        if trash_path(root, ident).exists():
            os.replace(trash_path(root, ident), path(root, ident))
        if status == 'recording':
            # 录音已结束但当时没收尾（进程已退出，不会再有人调 finish）：按音频定状态和时长，
            # 和恢复这一段写在同一个事务里——收尾失败就整段没恢复，重试会再做；临时读盘错误抛出重试。
            status, duration = audio_status(path(root, ident), strict=True)
        elif not path(root, ident).exists() and status == 'ready':
            # 两处都没有音频（丢了）：行照样恢复但标成 failed，列表和播放都不显示，不会出现「恢复了却放不了」。
            status = 'failed'
        with connection(root) as db:
            db.execute('BEGIN IMMEDIATE')
            # 写入前在同一事务里再核对：被接手、已被永久删除（墓碑）或已不在这一批的，一律不写。
            _check_op(db, trash_id, token)
            if not db.execute("SELECT 1 FROM recordings_trash WHERE id=? AND trash_id=?", (ident, trash_id)).fetchone() \
                    or db.execute("SELECT 1 FROM recordings_gone WHERE id=?", (ident,)).fetchone():
                continue
            db.execute('INSERT OR REPLACE INTO recordings(id,number,direction,kind,created_at,status,duration,device_id,owner_id) '
                       'VALUES(?,?,?,?,?,?,?,?,?)',
                       (ident, row['number'], row['direction'], row['kind'], row['created_at'], status,
                        duration, row['device_id'], row['owner_id']))
            saved = db.execute("SELECT data FROM transcripts_trash WHERE id=?", (ident,)).fetchone()
            if saved:
                data = json.loads(saved['data'])
                cols = [c for c in data if re.fullmatch(r'[a-z_]+', c)]
                db.execute("INSERT OR REPLACE INTO transcripts(%s) VALUES(%s)" % (",".join(cols), ",".join("?" * len(cols))),
                           [data[c] for c in cols])
            db.execute("DELETE FROM transcripts_trash WHERE id=?", (ident,))
            db.execute("DELETE FROM recordings_trash WHERE id=?", (ident,))
        done.append(ident)
    return done

def purge_trash(root, trash_id, keep_going=None, token=None):
    """永久删除回收站里这一批录音：按这批固定的清单（含部分恢复后已回到原表的那几段）逐段删音频
    （trash/ 和原目录两处）、删行和转写、记墓碑。每段前核对执行权；出错抛出，剩下的下次接着删。"""
    with connection(root) as db:
        ids = [row[0] for row in db.execute("SELECT id FROM trash_manifest WHERE trash_id=?", (trash_id,))]
        ids += [row[0] for row in db.execute("SELECT id FROM recordings_trash WHERE trash_id=? AND id NOT IN "
                                             "(SELECT id FROM trash_manifest WHERE trash_id=?)", (trash_id, trash_id))]
    for ident in ids:
        if keep_going is not None and not keep_going():
            raise RuntimeError('lost trash operation')
        with connection(root) as db:
            db.execute('BEGIN IMMEDIATE')
            _check_op(db, trash_id, token)
        trash_path(root, ident).unlink(missing_ok=True)
        path(root, ident).unlink(missing_ok=True)
        with connection(root) as db:
            db.execute('BEGIN IMMEDIATE')
            _check_op(db, trash_id, token)
            for table in ("transcripts", "tg_outbox"):
                try:
                    db.execute("DELETE FROM %s WHERE id=?" % table, (ident,))
                except sqlite3.OperationalError:
                    pass
            db.execute("DELETE FROM recordings WHERE id=?", (ident,))
            db.execute("DELETE FROM transcripts_trash WHERE id=?", (ident,))
            db.execute("DELETE FROM recordings_trash WHERE id=?", (ident,))
            mark_gone(db, [ident])
    if keep_going is not None and not keep_going():
        raise RuntimeError('lost trash operation')
    with connection(root) as db:
        db.execute('BEGIN IMMEDIATE')
        _check_op(db, trash_id, token)
        db.execute("DELETE FROM trash_manifest WHERE trash_id=?", (trash_id,))
        db.execute("DELETE FROM trash_ops WHERE trash_id=?", (trash_id,))
    return len(ids)

def _live(root, ident):
    with connection(root) as db:
        return bool(db.execute("SELECT 1 FROM recordings WHERE id=?", (ident,)).fetchone())

def trash_count(root, trash_id):
    with connection(root) as db:
        return db.execute("SELECT COUNT(*) FROM recordings_trash WHERE trash_id=?", (trash_id,)).fetchone()[0]

def trash_recordings(root, trash_id):
    with connection(root) as db:
        return [dict(r) for r in db.execute(
            "SELECT id,number,direction,kind,created_at,duration,device_id,owner_id FROM recordings_trash "
            "WHERE trash_id=? ORDER BY created_at DESC", (trash_id,))]

def device_recordings(root, device_id, limit=200):
    """管理员后台：这台设备的录音元数据（不含音频、不含转写正文）。"""
    with connection(root) as db:
        return [dict(r) for r in db.execute(
            "SELECT id,number,direction,created_at,duration,owner_id FROM recordings "
            "WHERE device_id=? AND status='ready' ORDER BY created_at DESC LIMIT ?", (int(device_id), int(limit)))]

def delete_device_settings(root, device_id, older_than=None):
    """删这台的单独设置。older_than 给了就只删保存时间早于它的（条件删除在语音库里一步完成，
    新机主刚保存的不会被旧任务删掉）。"""
    with connection(root) as db:
        if older_than is None:
            db.execute("DELETE FROM device_settings WHERE device_id=?", (int(device_id),))
        else:
            db.execute("DELETE FROM device_settings WHERE device_id=? AND (updated_at IS NULL OR updated_at<=?)",
                       (int(device_id), float(older_than)))

def delete_account(root, owner_id):
    """【安全 2026-11-02】注销账号：清掉这个账号的 Telegram 配置（含 bot 密钥）与全部待发队列。

    不删的话：tg_account 里的 bot token 残留、tg_outbox 里排队的通知还会被发送器继续处理。
    与设备无关（没领过设备的账号也可能配过 TG），所以注销时必须无条件调用。
    """
    with connection(root) as db:
        for table in ("tg_account", "tg_outbox", "notify_channel", "notify_outbox"):
            try:
                db.execute("DELETE FROM %s WHERE owner_id=?" % table, (int(owner_id),))
            except sqlite3.OperationalError:
                pass   # 老库还没建这张附属表：没有数据可删

def retention_for(root, owner_id, device_id, default_days, data=None):
    """这段录音的保留天数：按录音归属的账户（录的时候设备是谁的）；归属为空 / 0 时按设备现在的设置。
    转让 / 移除后，原机主的历史录音仍按原机主自己的保留设置，不会被新机主的设置删掉。"""
    data = policy(root) if data is None else data
    if owner_id == 0:
        return default_days      # 系统（无主时录的）：按全局默认，不看设备现在是谁的
    if owner_id:
        days = (data.get('accounts') or {}).get(str(int(owner_id)), {}).get('retention_days')
        if isinstance(days, int):
            return days
        return default_days
    days = settings_for(root, device_id).get('retention_days', default_days)
    return days if days is not None else default_days

def cleanup(root, now=None):
    now=time.time() if now is None else now
    # retention_days=0 表示「永久保留」：直接不清理任何录音。
    # 用 .get 兜底：万一 settings 行是极老的版本、缺这个键，也不该让清理定时任务报错。
    default_days=settings(root).get('retention_days', 30)
    data = policy(root)
    with connection(root) as db:
        # Active media is untouched; failed recordings can be removed after retention too.
        rows=[(r[0], r[1], r[2]) for r in db.execute(
            "SELECT id, device_id, owner_id FROM recordings WHERE status!='recording' AND created_at<?",
            (now,))]
    removed=0
    cache={}
    for ident, device_id, owner_id in rows:
        key = ('owner', owner_id) if owner_id is not None else ('device', device_id)
        if key not in cache:
            cache[key] = retention_for(root, owner_id, device_id, default_days, data)
        days = cache[key]
        if days <= 0: continue           # 这个账号选了「永久保留」
        if now - days*86400 <= _created_at(root, ident): continue
        delete(root, ident); removed += 1
    return removed

def _created_at(root, ident):
    with connection(root) as db:
        row = db.execute('SELECT created_at FROM recordings WHERE id=?', (ident,)).fetchone()
    return float(row[0]) if row and row[0] is not None else 0.0
