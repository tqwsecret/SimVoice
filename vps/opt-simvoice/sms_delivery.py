"""短信送达报告（2026-12-08）。

板子 2.4.24 起发短信时向运营商要「送达报告」：
  · 发送成功后，板子在 /v1/device/result 里带上每一段的消息编号 refs（TP-MR，0–255，会回绕；长短信每段一个）。
  · 运营商回执到达后，板子经 /v1/device/report 上报 {ref, st, st_str, phone}。
主控按「设备 + 编号 + 号码」把回执对到那一段，所有段都成功 → 短信 delivered；任一段永久失败 / 过期 → undelivered。
回执可能比结果先到（结果上报失败重试时），所以回执先落库，有了编号再补对。

TP-ST（3GPP 23.040 9.2.3.15）：0–31 已完成（送达 / 转发但未确认 / 被替换）；32–63 暂时失败、短信中心还在重试；
64–127 永久失败或不再重试。只有终态才改短信状态。
"""
import re
import time

KEEP_SECONDS = 7 * 86400
MATCH_WINDOW = 3 * 86400


def init_schema(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS sms_part (
          device_id INTEGER NOT NULL, ref INTEGER NOT NULL, message_id TEXT NOT NULL,
          number TEXT NOT NULL, at REAL NOT NULL, st INTEGER,
          PRIMARY KEY (device_id, ref, message_id));
        CREATE TABLE IF NOT EXISTS sms_report (
          id INTEGER PRIMARY KEY AUTOINCREMENT, device_id INTEGER NOT NULL, ref INTEGER NOT NULL,
          st INTEGER NOT NULL, st_str TEXT, phone TEXT, at REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS sms_report_open ON sms_report(device_id, used);
    ''')
    if "delivered_at" not in {row[1] for row in db.execute("PRAGMA table_info(messages)")}:
        db.execute("ALTER TABLE messages ADD COLUMN delivered_at REAL")


def clean_refs(refs):
    """板子报上来的编号：最多 16 段，每个 0–255。不合法的整组丢掉（不影响结果本身）。"""
    if not isinstance(refs, list) or not 0 < len(refs) <= 16:
        return []
    out = []
    for ref in refs:
        if isinstance(ref, bool) or not isinstance(ref, int) or not 0 <= ref <= 255:
            return []
        out.append(ref)
    return out


def note_parts(db, device_id, message_id, number, refs, now=None):
    """短信提交成功：记下每一段的编号，再试着用已经到了的回执补对。"""
    refs = clean_refs(refs)
    if not refs:
        return
    now = time.time() if now is None else now
    for ref in refs:
        db.execute("INSERT OR IGNORE INTO sms_part(device_id,ref,message_id,number,at) VALUES(?,?,?,?,?)",
                   (device_id, ref, message_id, number, now))
    apply_reports(db, device_id, now)


def store_report(db, device_id, data, now=None):
    """存一条回执；格式不对返回 False（板子收到 400 会丢掉这条，不会卡住队列）。"""
    ref, st = data.get("ref"), data.get("st")
    if isinstance(ref, bool) or not isinstance(ref, int) or not 0 <= ref <= 255:
        return False
    if isinstance(st, bool) or not isinstance(st, int) or not 0 <= st <= 255:
        return False
    st_str = data.get("st_str") if isinstance(data.get("st_str"), str) else None
    phone = data.get("phone") if isinstance(data.get("phone"), str) else None
    now = time.time() if now is None else now
    db.execute("INSERT INTO sms_report(device_id,ref,st,st_str,phone,at) VALUES(?,?,?,?,?,?)",
               (device_id, ref, st, (st_str or "")[:40], (phone or "")[:40], now))
    apply_reports(db, device_id, now)
    return True


def _digits(text):
    return re.sub(r"[^0-9]", "", text or "")


def same_number(a, b):
    """回执里的号码格式由运营商决定（95533 / +8613… / 8613… / 13…）：比较末尾 7 位，短号整串比较。"""
    da, db_ = _digits(a), _digits(b)
    if not da or not db_:
        return True          # 回执没带号码：只按编号对
    if len(da) >= 7 and len(db_) >= 7:
        return da[-7:] == db_[-7:]
    return da == db_


def apply_reports(db, device_id, now=None):
    now = time.time() if now is None else now
    reports = db.execute("SELECT * FROM sms_report WHERE device_id=? AND used=0 ORDER BY id", (device_id,)).fetchall()
    touched = set()
    for report in reports:
        # 同一编号会回绕：取这台设备上、回执到达前最近一次发出、还没有终态的那一段。
        parts = db.execute("SELECT * FROM sms_part WHERE device_id=? AND ref=? AND at>=? AND at<=? "
                           "AND (st IS NULL OR st BETWEEN 32 AND 63) ORDER BY at DESC",
                           (device_id, report["ref"], report["at"] - MATCH_WINDOW, report["at"] + 600)).fetchall()
        part = next((p for p in parts if same_number(p["number"], report["phone"])), None)
        if part is None:
            continue
        db.execute("UPDATE sms_part SET st=? WHERE device_id=? AND ref=? AND message_id=?",
                   (report["st"], device_id, report["ref"], part["message_id"]))
        # 暂时失败的回执只记下，不消耗：短信中心重试后还会再来一条终态回执。
        db.execute("UPDATE sms_report SET used=1 WHERE id=?", (report["id"],))
        touched.add(part["message_id"])
    for message_id in touched:
        settle(db, message_id, now)


def settle(db, message_id, now):
    sts = [row["st"] for row in db.execute("SELECT st FROM sms_part WHERE message_id=?", (message_id,))]
    if not sts:
        return
    if any(st is not None and st >= 64 for st in sts):
        status = "undelivered"
    elif all(st is not None and st < 32 for st in sts):
        status = "delivered"
    else:
        return
    db.execute("UPDATE messages SET status=?, delivered_at=? WHERE id=? AND status IN ('submitted','unknown')",
               (status, now, message_id))


def prune(db, now=None):
    now = time.time() if now is None else now
    db.execute("DELETE FROM sms_part WHERE at<?", (now - KEEP_SECONDS,))
    db.execute("DELETE FROM sms_report WHERE at<?", (now - KEEP_SECONDS,))
