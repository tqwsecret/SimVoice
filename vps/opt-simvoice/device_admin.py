"""设备管理（2026-11-24 定稿，说明见 README.md 第 7 节）：移除设备、回收站、转让、删除同步、管理员只读后台。

这里只放数据库操作（调用方传入已打开的 db，负责提交和之后的 write_policy / write_asterisk、
录音文件搬家）。所有函数都不返回任何凭据（token、device_key、SIP 密码、Wi‑Fi 密码）。
"""
import json
import secrets
import time

import device_log
from datetime import datetime, timezone

TRASH_DAYS = 30
TRANSFER_DAYS = 7
DELETIONS_KEEP_DAYS = 90
ACTIVE_CALL_WINDOW = 2 * 3600   # 「进行中」的通话只看最近 2 小时（防止异常残留的老记录永远挡住移除）


def init(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS trash (
          id TEXT PRIMARY KEY, device_id INTEGER NOT NULL, owner_id INTEGER NOT NULL, imei TEXT,
          device_name TEXT, reason TEXT NOT NULL, created_at REAL NOT NULL, purge_after REAL NOT NULL,
          restored_at REAL, messages INTEGER NOT NULL DEFAULT 0, calls INTEGER NOT NULL DEFAULT 0,
          recordings INTEGER NOT NULL DEFAULT 0, voice_pending INTEGER NOT NULL DEFAULT 1);
        -- 回收站明细：整行存 JSON（原表以后加列也不怕），恢复时按原表现有的列写回。
        CREATE TABLE IF NOT EXISTS trash_rows (
          trash_id TEXT NOT NULL, kind TEXT NOT NULL, ref TEXT NOT NULL, data TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS trash_rows_trash ON trash_rows(trash_id);
        -- 删除同步：App 拉 /v1/deletions 把本机缓存里对应的内容删掉。
        CREATE TABLE IF NOT EXISTS deletions (
          seq INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL, kind TEXT NOT NULL,
          ref TEXT NOT NULL, at REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS deletions_owner ON deletions(owner_id, seq);
        -- 清理到的最大 seq：App 游标比它小，说明中间有删除记录已经清掉了，要全量重拉。
        CREATE TABLE IF NOT EXISTS deletions_pruned (id INTEGER PRIMARY KEY CHECK (id=1), max_seq INTEGER NOT NULL);
        -- 移除时要清掉的设备单独接听设置（在语音库里，跨库）：清成功才删这一行，后台重试。
        CREATE TABLE IF NOT EXISTS pending_settings_clear (device_id INTEGER PRIMARY KEY, at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS device_transfer (
          id TEXT PRIMARY KEY, device_id INTEGER NOT NULL, from_owner INTEGER NOT NULL, to_user INTEGER NOT NULL,
          created_at REAL NOT NULL, expires_at REAL NOT NULL, status TEXT NOT NULL, done_at REAL);
        CREATE INDEX IF NOT EXISTS device_transfer_device ON device_transfer(device_id, status);
        -- 机主变更日志：语音节点延迟上传的录音按「录的那一刻」的机主归属（写进 policy.json 给 node_ingest 用）。
        CREATE TABLE IF NOT EXISTS device_owner_log (
          seq INTEGER PRIMARY KEY AUTOINCREMENT, device_id INTEGER NOT NULL, old_owner INTEGER,
          new_owner INTEGER, at REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS device_owner_log_device ON device_owner_log(device_id, at);
        CREATE INDEX IF NOT EXISTS messages_device ON messages(device_id);
        CREATE INDEX IF NOT EXISTS calls_device ON calls(device_id);
    """)
    columns = {r[1] for r in db.execute("PRAGMA table_info(trash)")}
    if "voice_pending" not in columns:
        db.execute("ALTER TABLE trash ADD COLUMN voice_pending INTEGER NOT NULL DEFAULT 1")
    # 回收站批次的执行权：恢复 / 永久删除同一时间只能有一个在做（同一种操作中断后可以重入续做）。
    if "op" not in columns:
        db.execute("ALTER TABLE trash ADD COLUMN op TEXT")
        db.execute("ALTER TABLE trash ADD COLUMN op_at REAL")
    if "op_token" not in columns:
        db.execute("ALTER TABLE trash ADD COLUMN op_token TEXT")
    # 永久删除已经动手删过东西：之后不能再改成恢复（删掉的音频找不回来）。
    if "purge_started" not in columns:
        db.execute("ALTER TABLE trash ADD COLUMN purge_started INTEGER NOT NULL DEFAULT 0")


def log_owner(db, device_id, old_owner, new_owner, at=None):
    if old_owner == new_owner:
        return
    db.execute("INSERT INTO device_owner_log(device_id,old_owner,new_owner,at) VALUES(?,?,?,?)",
               (int(device_id), old_owner, new_owner, time.time() if at is None else at))


def owner_log_for_policy(db):
    """{设备号: [[时间, 原机主, 新机主], ...]}：完整历史（不截断）。只截最近 N 条时，比最早保留记录还早的
    延迟录音会被算给错的人；机主变更很少（认领 / 转让 / 移除），全量放进 policy.json 也不大。"""
    result = {}
    for row in db.execute("SELECT device_id, old_owner, new_owner, at FROM device_owner_log ORDER BY at"):
        result.setdefault(str(row["device_id"]), []).append([row["at"], row["old_owner"], row["new_owner"]])
    return result


def audit(db, user_id, event):
    db.execute("INSERT INTO security_events(user_id,event,at) VALUES(?,?,?)", (int(user_id), event[:120], time.time()))


def busy_reason(db, device_id):
    """不能移除 / 转让的原因；可以就返回 None。"""
    # created_at 是 datetime.isoformat()（UTC，同一格式），按字符串比较即可。
    cutoff = datetime.fromtimestamp(time.time() - ACTIVE_CALL_WINDOW, timezone.utc).isoformat()
    if db.execute("SELECT 1 FROM calls WHERE device_id=? AND state IN ('ringing','answered') "
                  "AND created_at > ? LIMIT 1", (int(device_id), cutoff)).fetchone():
        return "这台设备正在通话，结束后再操作"
    if db.execute("SELECT 1 FROM messages WHERE device_id=? AND status='dispatching' LIMIT 1",
                  (int(device_id),)).fetchone():
        return "这台设备有短信正在发送，稍后再操作"
    return None


def fail_queued(db, device_id, owner_id):
    """原机主排队还没发的短信标失败（不能让下一个机主的设备替他发）；update 触发器会写 changes，App 看得到。"""
    db.execute("UPDATE messages SET status='failed' WHERE device_id=? AND owner_id=? AND status='queued'",
               (int(device_id), int(owner_id)))


def cancel_transfers(db, device_id, status="cancelled"):
    db.execute("UPDATE device_transfer SET status=?, done_at=? WHERE device_id=? AND status='pending'",
               (status, time.time(), int(device_id)))


def _move_rows(db, trash_id, kind, table, ids):
    if not ids:
        return
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        marks = ",".join("?" * len(chunk))
        for row in db.execute("SELECT * FROM %s WHERE id IN (%s)" % (table, marks), chunk).fetchall():
            db.execute("INSERT INTO trash_rows(trash_id,kind,ref,data) VALUES(?,?,?,?)",
                       (trash_id, kind, row["id"], json.dumps(dict(row))))


def _delete_ids(db, table, ids):
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        db.execute("DELETE FROM %s WHERE id IN (%s)" % (table, ",".join("?" * len(chunk))), chunk)


def release_device(db, device_id, actor_id, mode, by_admin=False, now=None):
    """移除设备（unbind / wipe）。调用前先用 busy_reason 检查。
    返回 dict(owner_id, trash_id)：trash_id 不为空时，调用方提交后要把录音搬进回收站
    （voice_storage.trash_device）并把搬走的条数写回 trash.recordings。"""
    now = time.time() if now is None else now
    row = db.execute("SELECT id, owner_id, imei, name FROM device WHERE id=?", (int(device_id),)).fetchone()
    owner = row["owner_id"]
    trash_id = None
    if owner is not None:
        fail_queued(db, device_id, owner)
    if mode == "wipe" and owner is not None:
        trash_id = secrets.token_hex(16)
        # unknown（已发但结果未知）、queued→刚标的 failed 以外的：只搬已经结束的短信；unknown 留在原表等结果。
        message_ids = [r[0] for r in db.execute(
            "SELECT id FROM messages WHERE device_id=? AND owner_id=? AND status NOT IN ('unknown','dispatching')",
            (int(device_id), int(owner)))]
        # 进行中的通话已被 busy_reason 挡住（2 小时窗口）；超过窗口还挂着 ringing/answered 的是悬挂记录，一起搬。
        cutoff = datetime.fromtimestamp(now - ACTIVE_CALL_WINDOW, timezone.utc).isoformat()
        call_ids = [r[0] for r in db.execute(
            "SELECT id FROM calls WHERE device_id=? AND owner_id=? AND "
            "(state NOT IN ('ringing','answered') OR created_at <= ?)",
            (int(device_id), int(owner), cutoff))]
        _move_rows(db, trash_id, "message", "messages", message_ids)
        _move_rows(db, trash_id, "incoming_metadata", "incoming_metadata", message_ids)
        _move_rows(db, trash_id, "call", "calls", call_ids)
        for table in ("delivery", "incoming_metadata", "changes", "messages"):
            _delete_ids(db, table, message_ids)
        try:
            _delete_ids(db, "tg_commands", message_ids)
        except Exception:
            pass   # 表由 tg_commands.py 懒建
        _delete_ids(db, "call_changes", call_ids)
        _delete_ids(db, "calls", call_ids)
        db.execute("INSERT INTO trash(id,device_id,owner_id,imei,device_name,reason,created_at,purge_after,messages,calls) "
                   "VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (trash_id, int(device_id), int(owner), row["imei"], row["name"],
                    "admin_wipe" if by_admin else "owner_wipe", now, now + TRASH_DAYS * 86400,
                    len(message_ids), len(call_ids)))
        db.execute("INSERT INTO deletions(owner_id,kind,ref,at) VALUES(?,?,?,?)",
                   (int(owner), "device_data", str(int(device_id)), now))
    # device_key_hash 清掉：板子还在跑时下一次心跳原样再绑上；重烧（清 KV、换了新 key）的板子也能绑上，
    # 否则它永远 403、不更新在线时间，新机主认领时只会看到「超过 30 分钟没上报」（2026-12-07 真板踩到）。
    # voice_relay 清回「没设置过」：中转是上一任机主的选择，新机主认领时按固件的 relay_default 重新决定。
    db.execute("UPDATE device SET claimed=0, owner_id=NULL, claim_code=NULL, claim_code_at=NULL, "
               "device_key_hash=NULL, voice_relay=NULL, relay_fb_since=NULL, relay_fb_wait=NULL WHERE id=?", (int(device_id),))
    device_log.reset_owner(db, int(device_id), now)
    log_owner(db, device_id, owner, None, now)
    if row["imei"]:
        db.execute("DELETE FROM bind_token WHERE imei=?", (row["imei"],))
    cancel_transfers(db, device_id)
    db.execute("INSERT OR REPLACE INTO pending_settings_clear(device_id, at) VALUES(?,?)", (int(device_id), now))
    audit(db, actor_id, "device_%s:%s%s" % (mode, int(device_id), ":admin" if by_admin else ""))
    return dict(owner_id=owner, trash_id=trash_id)


def device_one_retired(db):
    """管理员删过设备 1 → 主控不再自动补建它（启动时、共享密钥新板子上来时都不再接管 1 号）。"""
    try:
        return bool(db.execute("SELECT 1 FROM retired_device WHERE id=1").fetchone())
    except Exception:
        return False   # 表懒建：没删过就没有这张表


def delete_device(db, device_id, actor_id):
    """彻底删除一台未认领的设备（管理员；先收回再删）。机主的短信、通话、录音和回收站不动，
    只删设备本身和只属于它的运行记录（升级事件、设备日志、转让）。板子重新烧录后按 IMEI 重新登记。"""
    row = db.execute("SELECT owner_id FROM device WHERE id=?", (int(device_id),)).fetchone()
    if not row:
        return "设备不存在"
    if row["owner_id"] is not None:
        return "设备还有机主，先收回"
    for table in ("fota_events", "device_log", "device_transfer"):
        try:
            db.execute("DELETE FROM %s WHERE device_id=?" % table, (int(device_id),))
        except Exception:
            pass   # 有的表懒建
    db.execute("DELETE FROM device WHERE id=?", (int(device_id),))
    if int(device_id) == 1:
        # 设备 1 是「默认设备」占位，主控每次启动都会补建；删了就记下来，别再建回来。
        db.execute("CREATE TABLE IF NOT EXISTS retired_device (id INTEGER PRIMARY KEY, at REAL NOT NULL)")
        db.execute("INSERT OR REPLACE INTO retired_device(id, at) VALUES(1, ?)", (time.time(),))
    audit(db, actor_id, "device_delete:%s:admin" % int(device_id))
    return None


def _table_columns(db, table):
    return {r[1] for r in db.execute("PRAGMA table_info(%s)" % table)}


def restore_trash(db, trash_id, actor_id, now=None):
    """回收站恢复到原机主。返回 (ok, 错误说明)。短信 / 通话的 insert 触发器会自动写 changes / call_changes。"""
    now = time.time() if now is None else now
    row = db.execute("SELECT * FROM trash WHERE id=? AND restored_at IS NULL", (trash_id,)).fetchone()
    if not row:
        return False, "回收站里没有这一项"
    if row["purge_after"] < now and row["op"] != "restore":
        return False, "已超过 30 天保留期，不能恢复"
    if not db.execute("SELECT 1 FROM users WHERE id=? AND disabled=0", (row["owner_id"],)).fetchone():
        return False, "原机主账户已注销或停用，不能恢复"
    targets = {"message": "messages", "incoming_metadata": "incoming_metadata", "call": "calls"}
    columns = {table: _table_columns(db, table) for table in targets.values()}
    for kind in ("message", "incoming_metadata", "call"):
        table = targets[kind]
        for item in db.execute("SELECT data FROM trash_rows WHERE trash_id=? AND kind=?", (trash_id, kind)).fetchall():
            data = {k: v for k, v in json.loads(item["data"]).items() if k in columns[table]}
            names = list(data)
            db.execute("INSERT OR IGNORE INTO %s(%s) VALUES(%s)" % (table, ",".join(names), ",".join("?" * len(names))),
                       [data[n] for n in names])
    db.execute("DELETE FROM trash_rows WHERE trash_id=?", (trash_id,))
    db.execute("UPDATE trash SET restored_at=?, op=NULL, op_at=NULL, op_token=NULL WHERE id=?", (now, trash_id))
    audit(db, actor_id, "trash_restore:%s" % row["device_id"])
    return True, None


def restorable(db, trash_id, now=None):
    """(trash 行, 错误说明)：能恢复就返回行。接口先恢复语音库（可重复执行），再恢复主库。"""
    now = time.time() if now is None else now
    row = db.execute("SELECT * FROM trash WHERE id=? AND restored_at IS NULL", (trash_id,)).fetchone()
    if not row:
        return None, "回收站里没有这一项"
    # 到期前已经开始的恢复（中途失败在续做）允许做完。
    if row["purge_after"] < now and row["op"] != "restore":
        return None, "已超过 30 天保留期，不能恢复"
    if not db.execute("SELECT 1 FROM users WHERE id=? AND disabled=0", (row["owner_id"],)).fetchone():
        return None, "原机主账户已注销或停用，不能恢复"
    return row, None


def voice_pending(db):
    """wipe 时录音还没搬进回收站的批次（搬的时候出错 / 进程中断），定时任务补做。"""
    return [dict(r) for r in db.execute(
        "SELECT id, device_id, owner_id, created_at FROM trash WHERE voice_pending=1 AND restored_at IS NULL")]


OP_STALE = 600   # 执行者 10 分钟没续租（进程中断）就允许同一方向的新请求接手


def claim_op(db, trash_id, op, now=None):
    """取得这一批的执行权，返回执行编号（取不到返回 None），已提交。
    - 同一时间只有一个执行者（恢复、永久删除、补搬录音都算）：前一个还在（10 分钟内续过租）就拒绝；
    - 前一个退出（释放编号）或卡住 / 崩溃超过 10 分钟：任何操作都可以接手；旧执行者下一步核对编号失败就停下；
    - 永久删除一旦动手删过（purge_started），就不能再恢复（删掉的找不回来），只能继续删。"""
    now = time.time() if now is None else now
    token = secrets.token_hex(8)
    got = db.execute("UPDATE trash SET op=?, op_token=?, op_at=? WHERE id=? AND restored_at IS NULL "
                     "AND (op_token IS NULL OR op_at<?) AND NOT (?='restore' AND purge_started=1)",
                     (op, token, now, trash_id, now - OP_STALE, op)).rowcount
    db.commit()
    return token if got == 1 else None


def mark_purge_started(db, trash_id, token):
    got = db.execute("UPDATE trash SET purge_started=1 WHERE id=? AND op_token=?", (trash_id, token)).rowcount
    db.commit()
    return got == 1


def holds_op(db, trash_id, token, now=None):
    """执行编号是否还有效；有效就续租。每个不可逆步骤（挪文件、删文件、最终提交）前都要查。"""
    now = time.time() if now is None else now
    got = db.execute("UPDATE trash SET op_at=? WHERE id=? AND op_token=?", (now, trash_id, token)).rowcount
    db.commit()
    return got == 1


def release_op(db, trash_id, token):
    """退出（成功或失败）：释放执行编号和方向。之后恢复、永久删除、到期清理都可以重新来取——
    并发安全靠执行编号（holds_op），不靠永久锁定方向；否则一次失败的恢复会让这批永远删不掉。"""
    db.execute("UPDATE trash SET op=NULL, op_token=NULL, op_at=NULL WHERE id=? AND op_token=?", (trash_id, token))
    db.commit()


def op_of(db, trash_id):
    row = db.execute("SELECT op FROM trash WHERE id=?", (trash_id,)).fetchone()
    return row["op"] if row else None


def trash_batch(db, trash_id):
    row = db.execute("SELECT id, device_id, owner_id, created_at, voice_pending, restored_at FROM trash WHERE id=?",
                     (trash_id,)).fetchone()
    return dict(row) if row else None


def pending_settings(db):
    return [r[0] for r in db.execute("SELECT device_id FROM pending_settings_clear")]


def pending_settings_items(db):
    """[(设备号, 待办版本)]：清理前按版本复核，新机主自己改过设置（待办已被删）就不清。"""
    return [(r[0], r[1]) for r in db.execute("SELECT device_id, at FROM pending_settings_clear")]


def purge_trash(db, trash_id, actor_id=None):
    db.execute("DELETE FROM trash_rows WHERE trash_id=?", (trash_id,))
    db.execute("DELETE FROM trash WHERE id=?", (trash_id,))
    if actor_id is not None:
        audit(db, actor_id, "trash_purge")


def expired_trash(db, now=None):
    now = time.time() if now is None else now
    return [r[0] for r in db.execute("SELECT id FROM trash WHERE restored_at IS NULL AND purge_after<?", (now,))]


def prune(db, now=None):
    """删除同步记录只留 90 天；已恢复的回收站记录（只剩一行摘要）也清掉。"""
    now = time.time() if now is None else now
    cutoff = now - DELETIONS_KEEP_DAYS * 86400
    top = db.execute("SELECT MAX(seq) FROM deletions WHERE at<?", (cutoff,)).fetchone()[0]
    if top is not None:
        db.execute("INSERT INTO deletions_pruned(id,max_seq) VALUES(1,?) "
                   "ON CONFLICT(id) DO UPDATE SET max_seq=MAX(max_seq, excluded.max_seq)", (int(top),))
        db.execute("DELETE FROM deletions WHERE seq<=?", (int(top),))
    db.execute("DELETE FROM trash WHERE restored_at IS NOT NULL AND restored_at<?", (now - DELETIONS_KEEP_DAYS * 86400,))
    db.execute("UPDATE device_transfer SET status='expired', done_at=? WHERE status='pending' AND expires_at<?",
               (now, now))


def deletions_since(db, owner_id, after, limit=200):
    """返回 (items, cursor, more, reset)。after 落在已清理的区间（小于清理到的最大 seq）→ reset=True，App 全量重拉。"""
    pruned = db.execute("SELECT max_seq FROM deletions_pruned WHERE id=1").fetchone()
    # after=0 也算：老 App 升级前就有缓存、却还没有删除游标，清理过的删除它再也拿不到，只能全量重拉。
    reset = bool(pruned and after < pruned[0])
    rows = db.execute("SELECT seq,kind,ref FROM deletions WHERE owner_id=? AND seq>? ORDER BY seq LIMIT ?",
                      (int(owner_id), int(after), int(limit))).fetchall()
    items = [dict(kind=r["kind"], ref=r["ref"]) for r in rows]
    if rows:
        cursor = rows[-1]["seq"]
    else:
        # 没有新的：游标推进到全表当前最大 seq（别人的记录也算，下次不用再扫）。
        top = db.execute("SELECT MAX(seq) FROM deletions").fetchone()[0]
        cursor = max(int(after), int(top or 0), int(pruned[0]) if pruned else 0)
    return items, cursor, len(rows) == limit, reset


# ---------- 转让 ----------

def transfer_create(db, device_id, from_owner, to_user, now=None):
    now = time.time() if now is None else now
    cancel_transfers(db, device_id)
    ident = secrets.token_hex(12)
    db.execute("INSERT INTO device_transfer(id,device_id,from_owner,to_user,created_at,expires_at,status) "
               "VALUES(?,?,?,?,?,?,'pending')",
               (ident, int(device_id), int(from_owner), int(to_user), now, now + TRANSFER_DAYS * 86400))
    audit(db, from_owner, "transfer_create:%s" % int(device_id))
    return ident


def transfers_for(db, user_id, now=None):
    now = time.time() if now is None else now
    rows = db.execute(
        "SELECT t.id,t.device_id,t.from_owner,t.to_user,t.created_at,t.expires_at,d.name,d.imei,d.own,"
        "fu.email AS from_email, tu.email AS to_email FROM device_transfer t "
        "JOIN device d ON d.id=t.device_id LEFT JOIN users fu ON fu.id=t.from_owner LEFT JOIN users tu ON tu.id=t.to_user "
        "WHERE t.status='pending' AND t.expires_at>? AND (t.from_owner=? OR t.to_user=?) ORDER BY t.created_at DESC",
        (now, int(user_id), int(user_id))).fetchall()
    incoming, outgoing = [], []
    for r in rows:
        item = dict(id=r["id"], device_id=r["device_id"], name=r["name"] or "", imei=r["imei"] or "",
                    number=r["own"] or "", created_at=r["created_at"], expires_at=r["expires_at"])
        if r["to_user"] == int(user_id):
            item["from_email"] = r["from_email"] or ""
            incoming.append(item)
        else:
            item["to_email"] = r["to_email"] or ""
            outgoing.append(item)
    return dict(incoming=incoming, outgoing=outgoing)


def transfer_row(db, ident, now=None):
    now = time.time() if now is None else now
    return db.execute("SELECT * FROM device_transfer WHERE id=? AND status='pending' AND expires_at>?",
                      (ident, now)).fetchone()


def transfer_finish(db, ident, status, actor_id):
    db.execute("UPDATE device_transfer SET status=?, done_at=? WHERE id=?", (status, time.time(), ident))
    audit(db, actor_id, "transfer_%s" % status)


def transfer_accept(db, row, now=None):
    """接收：设备改归接收方；原机主 queued 短信标失败；历史留给原机主。调用方先检查 busy 和配额。"""
    fail_queued(db, row["device_id"], row["from_owner"])
    changed = db.execute("UPDATE device SET owner_id=?, claimed=1 WHERE id=? AND owner_id=?",
                         (int(row["to_user"]), int(row["device_id"]), int(row["from_owner"]))).rowcount
    if changed != 1:
        return False
    log_owner(db, row["device_id"], int(row["from_owner"]), int(row["to_user"]))
    device_log.reset_owner(db, int(row["device_id"]), now)
    # 旧机主给这台设的单独接听设置要清掉（跨库）：和转让同一事务写待办，失败后台重试。
    db.execute("INSERT OR REPLACE INTO pending_settings_clear(device_id, at) VALUES(?,?)",
               (int(row["device_id"]), time.time() if now is None else now))
    db.execute("UPDATE device_transfer SET status='accepted', done_at=? WHERE id=?",
               (time.time() if now is None else now, row["id"]))
    if db.execute("SELECT imei FROM device WHERE id=?", (int(row["device_id"]),)).fetchone()["imei"]:
        db.execute("DELETE FROM bind_token WHERE imei=(SELECT imei FROM device WHERE id=?)", (int(row["device_id"]),))
    audit(db, row["to_user"], "transfer_accept:%s" % int(row["device_id"]))
    return True


# ---------- 管理员后台（只读） ----------

def admin_devices(db, now=None):
    now = time.time() if now is None else now
    rows = db.execute(
        "SELECT d.id,d.name,d.imei,d.own,d.seen,d.version,d.model,d.net,d.claimed,d.owner_id,u.email AS owner_email,"
        "d.sim_mcc,d.mnc,(SELECT COUNT(*) FROM device_transfer t WHERE t.device_id=d.id AND t.status='pending' "
        "AND t.expires_at>?) AS transfers FROM device d LEFT JOIN users u ON u.id=d.owner_id ORDER BY d.id",
        (now,)).fetchall()
    return [dict(id=r["id"], name=r["name"] or "", imei=r["imei"] or "", number=r["own"] or "",
                 online=bool(r["seen"] and now - r["seen"] < 90), last_seen=r["seen"], version=r["version"] or "",
                 model=r["model"] or "", net=r["net"] or "", claimed=bool(r["claimed"]) and r["owner_id"] is not None,
                 owner_email=r["owner_email"] or "", mcc=r["sim_mcc"] or "", mnc=r["mnc"] or "",
                 transfer_pending=bool(r["transfers"])) for r in rows]


def admin_messages(db, device_id, before=None, limit=100):
    sql = ("SELECT m.id,m.number,m.body,m.direction,m.status,m.created_at,u.email AS owner_email FROM messages m "
           "LEFT JOIN users u ON u.id=m.owner_id WHERE m.device_id=?")
    args = [int(device_id)]
    if before:
        sql += " AND m.created_at<?"
        args.append(before)
    sql += " ORDER BY m.created_at DESC LIMIT ?"
    args.append(int(limit))
    return [dict(r) for r in db.execute(sql, args)]


def admin_calls(db, device_id, before=None, limit=100):
    sql = ("SELECT c.id,c.number,c.direction,c.state,c.created_at,u.email AS owner_email FROM calls c "
           "LEFT JOIN users u ON u.id=c.owner_id WHERE c.device_id=?")
    args = [int(device_id)]
    if before:
        sql += " AND c.created_at<?"
        args.append(before)
    sql += " ORDER BY c.created_at DESC LIMIT ?"
    args.append(int(limit))
    return [dict(r) for r in db.execute(sql, args)]


def admin_trash(db):
    return [dict(id=r["id"], device_id=r["device_id"], imei=r["imei"] or "", device_name=r["device_name"] or "",
                 owner_email=r["owner_email"] or "", reason=r["reason"], created_at=r["created_at"],
                 purge_after=r["purge_after"], messages=r["messages"], calls=r["calls"], recordings=r["recordings"])
            for r in db.execute("SELECT t.*, u.email AS owner_email FROM trash t LEFT JOIN users u ON u.id=t.owner_id "
                                "WHERE t.restored_at IS NULL ORDER BY t.created_at DESC")]
