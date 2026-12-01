"""短信回收站：App 删短信先进回收站（messages.deleted_at），30 天内可恢复，到期自动彻底删除。

- 删除支持多选：按短信 id，或按会话（号码 + 可选设备）。正在排队 / 发送的短信跳过，不删。
- 软删除只改 deleted_at：messages 的 UPDATE 触发器会写 changes，新版 App 经 /v1/sync?deleted=1 收到后从列表里拿掉，
  别的手机上也会同步消失；恢复同理。老版 App 不带 deleted=1，看不到删除标记（和以前硬删除时一样）。
- 彻底删除才真正删行（连同 delivery / incoming_metadata / changes），同时在 deletions 表记一条 kind="message"：
  离线的手机还没收到软删除、changes 又被删了，靠这条删除记录（/v1/deletions）把本机缓存里的短信拿掉。
"""
import time

KEEP_SECONDS = 30 * 86400
MAX_IDS = 1000
MAX_CONVERSATIONS = 200
IN_FLIGHT = ("queued", "dispatching")


def migrate(db):
    columns = {row[1] for row in db.execute("PRAGMA table_info(messages)")}
    if "deleted_at" not in columns:
        db.execute("ALTER TABLE messages ADD COLUMN deleted_at REAL")
    db.execute("CREATE INDEX IF NOT EXISTS messages_deleted ON messages(owner_id, deleted_at)")


def _ids(value):
    if not isinstance(value, list) or not value or len(value) > MAX_IDS:
        raise ValueError("短信编号无效")
    for item in value:
        if not isinstance(item, str) or not item or len(item) > 200:
            raise ValueError("短信编号无效")
    return list(dict.fromkeys(value))


def _chunks(items, size=400):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _hard_delete(db, ids, now=None):
    now = time.time() if now is None else now
    for chunk in _chunks(ids):
        marks = ",".join("?" * len(chunk))
        db.executemany("INSERT INTO deletions(owner_id,kind,ref,at) VALUES(?,?,?,?)",
                       [(row[0], "message", row[1], now) for row in db.execute(
                           "SELECT owner_id, id FROM messages WHERE owner_id IS NOT NULL AND id IN (%s)" % marks, chunk)])
    for chunk in _chunks(ids):
        marks = ",".join("?" * len(chunk))
        for table in ("delivery", "incoming_metadata", "changes"):
            db.execute("DELETE FROM %s WHERE id IN (%s)" % (table, marks), chunk)
        db.execute("DELETE FROM messages WHERE id IN (%s)" % marks, chunk)


def rows_for(db, owner, ids=None, conversations=None, owns_device=None):
    """要删的行（还没进回收站的）。conversations = [{number, device_id?}]。"""
    rows = []
    if ids is not None:
        for chunk in _chunks(_ids(ids)):
            rows += db.execute("SELECT id, status FROM messages WHERE owner_id=? AND deleted_at IS NULL AND id IN (%s)"
                               % ",".join("?" * len(chunk)), [owner] + chunk).fetchall()
    if conversations is not None:
        if not isinstance(conversations, list) or not conversations or len(conversations) > MAX_CONVERSATIONS:
            raise ValueError("会话无效")
        for item in conversations:
            if not isinstance(item, dict):
                raise ValueError("会话无效")
            number, device = item.get("number"), item.get("device_id")
            if not isinstance(number, str) or not number or len(number) > 40:
                raise ValueError("号码无效")
            sql = "SELECT id, status FROM messages WHERE owner_id=? AND deleted_at IS NULL AND number=?"
            args = [owner, number]
            if device is not None:
                if isinstance(device, bool) or not isinstance(device, int) or device < 1 \
                        or (owns_device and not owns_device(device)):
                    raise LookupError("设备不存在")
                sql += " AND device_id=?"
                args.append(device)
            rows += db.execute(sql, args).fetchall()
    seen, unique = set(), []
    for row in rows:
        if row["id"] not in seen:
            seen.add(row["id"])
            unique.append(row)
    return unique


def move_to_trash(db, owner, rows, now=None):
    """把这些行放进回收站；正在发送的跳过。返回 (放进去的条数, 跳过的条数)。"""
    now = time.time() if now is None else now
    ids = [row["id"] for row in rows if row["status"] not in IN_FLIGHT]
    for chunk in _chunks(ids):
        db.execute("UPDATE messages SET deleted_at=? WHERE owner_id=? AND deleted_at IS NULL AND id IN (%s)"
                   % ",".join("?" * len(chunk)), [now, owner] + chunk)
    return len(ids), len(rows) - len(ids)


def list_trash(db, owner, limit=1000):
    rows = db.execute("SELECT id, number, body, direction, status, created_at, device_id, deleted_at FROM messages "
                      "WHERE owner_id=? AND deleted_at IS NOT NULL ORDER BY deleted_at DESC, created_at DESC LIMIT ?",
                      (owner, int(limit))).fetchall()
    return [dict(row) for row in rows]


def restore(db, owner, ids):
    restored = 0
    for chunk in _chunks(_ids(ids)):
        restored += db.execute("UPDATE messages SET deleted_at=NULL WHERE owner_id=? AND deleted_at IS NOT NULL "
                               "AND id IN (%s)" % ",".join("?" * len(chunk)), [owner] + chunk).rowcount
    return restored


def purge(db, owner, ids=None, everything=False):
    """彻底删除回收站里的短信（只删已在回收站的）。"""
    if everything:
        targets = [row[0] for row in db.execute("SELECT id FROM messages WHERE owner_id=? AND deleted_at IS NOT NULL",
                                                (owner,))]
    else:
        targets = []
        for chunk in _chunks(_ids(ids)):
            targets += [row[0] for row in db.execute(
                "SELECT id FROM messages WHERE owner_id=? AND deleted_at IS NOT NULL AND id IN (%s)"
                % ",".join("?" * len(chunk)), [owner] + chunk)]
    _hard_delete(db, targets)
    return len(targets)


def purge_expired(db, now=None):
    """回收站里超过 30 天的彻底删除（后台定时调用）。"""
    now = time.time() if now is None else now
    targets = [row[0] for row in db.execute("SELECT id FROM messages WHERE deleted_at IS NOT NULL AND deleted_at<?",
                                            (now - KEEP_SECONDS,))]
    _hard_delete(db, targets, now)
    return len(targets)
