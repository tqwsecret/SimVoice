"""板子诊断日志（2.3.0 起）：App 打开开关后，板子把脚本日志成批传上来，机主在 App 里看。

- 开关限时：30 分钟 / 2 小时 / 24 小时，到点自动关；也可以随时关。
- 「立即上传」：不开开关，让板子把缓存里最近的日志传一次（15 分钟内收）。
- 服务器只在开关开着或「立即上传」窗口内收日志，其余时候直接丢弃，不入库。
- 每台设备最多留 7 天、5 MB，超了删最旧的。
- 板子上传前已经打码（含密钥的行只留标签、电话号码只留后 4 位、短信内容不进日志）。
"""
import re
import time

DURATIONS = (30, 120, 1440)          # App 可选的分钟数；0 = 关
NOW_WINDOW = 15 * 60                 # 「立即上传」后多久内收日志
KEEP_SECONDS = 7 * 86400
KEEP_BYTES = 5 * 1024 * 1024
MAX_LINES_PER_POST = 60
MAX_LINE = 300
LEVELS = ("D", "I", "W", "E")
MIN_VERSION = "2.3.0"
GEN_VERSION = "2.4.1"   # 起支持日志归属代次

# log_until = 开关到期时间；log_now_until = 「立即上传」的收日志窗口；
# log_req_at = App 改了开关、还没送到板子；log_now_req = 「立即上传」还没送到板子。
# log_gen = 日志归属代次：换机主时加 1。板子收到新代次就丢掉缓存里的旧日志，上传时带回代次；
# 代次对不上（含不带代次的老脚本）的上传一律不存，前任机主的日志不会落到新机主名下。
COLUMNS = (("log_until", "REAL"), ("log_now_until", "REAL"), ("log_req_at", "REAL"), ("log_now_req", "INTEGER"),
           ("log_gen", "INTEGER"))


def migrate(db):
    existing = {row[1] for row in db.execute("PRAGMA table_info(device)")}
    for column, kind in COLUMNS:
        if column not in existing:
            db.execute("ALTER TABLE device ADD COLUMN %s %s" % (column, kind))
    db.execute("CREATE TABLE IF NOT EXISTS device_log ("
               "id INTEGER PRIMARY KEY AUTOINCREMENT, device_id INTEGER NOT NULL, at REAL NOT NULL,"
               "t TEXT, lv TEXT NOT NULL, line TEXT NOT NULL)")
    db.execute("CREATE INDEX IF NOT EXISTS device_log_dev ON device_log(device_id, id)")


def supported(version, gen, older):
    """App 显不显示诊断日志：脚本 2.3.0 起支持；换过机主（gen>0）后要 2.4.1 起（老脚本不带代次，传上来也会被丢弃）。
    older(current, candidate) = current 是否低于 candidate（server.fota_newer）。"""
    need = GEN_VERSION if gen else MIN_VERSION
    return bool(version) and not older(version, need)


def set_upload(db, device, minutes, now=None):
    """App 开/关开关。返回到期时间（关 = None）。"""
    now = time.time() if now is None else now
    if minutes not in DURATIONS and minutes != 0:
        raise ValueError("时长无效")
    until = now + minutes * 60 if minutes else None
    db.execute("UPDATE device SET log_until=?, log_req_at=? WHERE id=?", (until, now, device))
    return until


def request_now(db, device, now=None):
    now = time.time() if now is None else now
    db.execute("UPDATE device SET log_now_until=?, log_now_req=1 WHERE id=?", (now + NOW_WINDOW, device))
    return now + NOW_WINDOW


def state_of(row, now=None):
    """给 App 的状态：开关到期时间（关着为 None）。row 需要 log_until 列。"""
    now = time.time() if now is None else now
    until = row["log_until"]
    return until if until and until > now else None


def for_poll(db, device, now=None):
    """poll 回应里带给板子的开关状态；没有变化又没开着时返回 None（不多带字段）。

    secs = 开关还剩多少秒（0 = 关），now = 是否要立即上传缓存。送出后清掉待送标记。
    """
    now = time.time() if now is None else now
    row = db.execute("SELECT log_until, log_req_at, log_now_req, log_gen FROM device WHERE id=?", (device,)).fetchone()
    if not row:
        return None
    secs = int(row["log_until"] - now) if row["log_until"] and row["log_until"] > now else 0
    upload_now = bool(row["log_now_req"])
    pending = row["log_req_at"] is not None or upload_now
    if not pending and secs <= 0:
        return None
    if pending:
        db.execute("UPDATE device SET log_req_at=NULL, log_now_req=NULL WHERE id=?", (device,))
    state = dict(secs=secs, now=upload_now)
    if row["log_gen"]:
        state["gen"] = int(row["log_gen"])
    return state


def accepting(db, device, now=None):
    now = time.time() if now is None else now
    row = db.execute("SELECT log_until, log_now_until FROM device WHERE id=?", (device,)).fetchone()
    if not row:
        return False
    return bool((row["log_until"] and row["log_until"] > now) or
                (row["log_now_until"] and row["log_now_until"] > now))


_LINE_OK = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def store(db, device, data, now=None):
    """存板子传上来的一批日志。不在开关/立即上传窗口内就不存。返回存了几行。"""
    now = time.time() if now is None else now
    lines = data.get("lines")
    if not isinstance(lines, list) or len(lines) > MAX_LINES_PER_POST:
        raise ValueError()
    if not accepting(db, device, now):
        return 0
    gen = db.execute("SELECT log_gen FROM device WHERE id=?", (device,)).fetchone()[0]
    if gen and data.get("gen") != gen:
        return 0   # 换过机主、板子还没确认新代次（或老脚本）：可能是前任的缓存，不存
    rows = []
    for item in lines:
        if not isinstance(item, dict):
            raise ValueError()
        lv, line, t = item.get("l"), item.get("m"), item.get("t")
        if lv not in LEVELS or not isinstance(line, str):
            raise ValueError()
        if t is not None and (not isinstance(t, str) or len(t) > 24):
            raise ValueError()
        rows.append((device, now, t, lv, _LINE_OK.sub(" ", line)[:MAX_LINE]))
    db.executemany("INSERT INTO device_log(device_id, at, t, lv, line) VALUES (?,?,?,?,?)", rows)
    prune(db, device, now)
    return len(rows)


def prune(db, device, now=None):
    now = time.time() if now is None else now
    db.execute("DELETE FROM device_log WHERE device_id=? AND at<?", (device, now - KEEP_SECONDS))
    # 按 UTF-8 字节算（LENGTH 对文本是字符数，中文会少算）
    total = db.execute("SELECT COALESCE(SUM(LENGTH(CAST(line AS BLOB)))+COUNT(*)*40, 0) FROM device_log WHERE device_id=?",
                       (device,)).fetchone()[0]
    if total > KEEP_BYTES:
        # 删最旧的一部分，删到 90% 以下，避免每批都删。
        excess = total - int(KEEP_BYTES * 0.9)
        cut, acc = None, 0
        for row in db.execute("SELECT id, LENGTH(CAST(line AS BLOB))+40 FROM device_log WHERE device_id=? ORDER BY id", (device,)):
            acc += row[1]
            cut = row[0]
            if acc >= excess:
                break
        if cut is not None:
            db.execute("DELETE FROM device_log WHERE device_id=? AND id<=?", (device, cut))


def prune_expired(db, now=None):
    """后台定时：所有设备超过 7 天的日志删掉（设备不再上传时也要清）。返回删了几行。"""
    now = time.time() if now is None else now
    return db.execute("DELETE FROM device_log WHERE at<?", (now - KEEP_SECONDS,)).rowcount


def query(db, device, before=None, level=None, limit=200, now=None):
    """App 查看：新的在前。before = 上一页最小 id；level = 'W' 只看警告和错误。超过 7 天的不返回。"""
    limit = max(1, min(int(limit), 500))
    now = time.time() if now is None else now
    sql = "SELECT id, at, t, lv, line FROM device_log WHERE device_id=? AND at>=?"
    args = [device, now - KEEP_SECONDS]
    if before:
        sql += " AND id<?"
        args.append(int(before))
    if level == "W":
        sql += " AND lv IN ('W','E')"
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    items = [dict(id=row["id"], at=row["at"], t=row["t"], lv=row["lv"], line=row["line"])
             for row in db.execute(sql, args)]
    return dict(items=items, more=len(items) == limit)


def reset_owner(db, device, now=None):
    """设备换了机主（转让 / 移除 / 重新认领 / 注销账号）：前任的日志删掉，开关关掉并通知板子停传。
    之后板子缓存里没传完的旧日志会因为不在收日志窗口内被直接丢弃，不会归到新机主名下。"""
    now = time.time() if now is None else now
    db.execute("DELETE FROM device_log WHERE device_id=?", (device,))
    db.execute("UPDATE device SET log_until=NULL, log_now_until=NULL, log_now_req=0, log_req_at=?, "
               "log_gen=COALESCE(log_gen,0)+1 WHERE id=?", (now, device))


def clear(db, device):
    db.execute("DELETE FROM device_log WHERE device_id=?", (device,))
