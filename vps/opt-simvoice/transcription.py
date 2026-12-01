"""Durable, recording-ID keyed transcription jobs. Network independent."""
import time
import voice_storage as storage

def init(db):
    db.execute('''CREATE TABLE IF NOT EXISTS transcripts (
        id TEXT PRIMARY KEY, status TEXT NOT NULL, text TEXT NOT NULL DEFAULT '',
        attempts INTEGER NOT NULL DEFAULT 0, updated REAL NOT NULL, error TEXT NOT NULL DEFAULT '')''')

def enqueue(root):
    with storage.connection(root) as db:
        db.execute("INSERT OR IGNORE INTO transcripts(id,status,updated) SELECT id,'queued',? FROM recordings WHERE status='ready'",(time.time(),))

def recover(root):
    # Called only while holding the process-wide worker lock.
    with storage.connection(root) as db:
        db.execute("UPDATE transcripts SET status=CASE WHEN attempts>=3 THEN 'failed' ELSE 'queued' END,error='worker_interrupted' WHERE status='processing'")

def claim(root, allowed=None):
    """取最早的一条待转写任务。

    【F7 修复 2026-10-30｜审计】`allowed(device_id)` 用来按**账号策略**过滤：
    关闭了转写的账号，它的任务标记成 `skipped` 直接跳过，**不能堵在队首**把别人也卡住。
    `skipped` 的任务在账号重新开启转写后会再次被选中（同一个查询里也算候选）。
    """
    with storage.connection(root) as db:
        db.execute('BEGIN IMMEDIATE')
        rows = db.execute("SELECT t.id t_id, r.id, r.device_id FROM transcripts t "
                          "JOIN recordings r ON r.id=t.id "
                          "WHERE r.status='ready' AND t.status IN ('queued','skipped') "
                          "ORDER BY r.created_at").fetchall()
        for row in rows:
            if allowed is not None and not allowed(row['device_id']):
                db.execute("UPDATE transcripts SET status='skipped',error='disabled',updated=? WHERE id=?",
                           (time.time(), row['id']))
                continue
            db.execute("UPDATE transcripts SET status='processing',attempts=attempts+1,updated=?,error='' WHERE id=?",
                       (time.time(), row['id']))
            return row['id']
        return None

def complete(root, ident, text):
    with storage.connection(root) as db:
        # Deletion in flight must not resurrect content.
        db.execute("UPDATE transcripts SET status='done',text=?,updated=?,error='' WHERE id=? AND status='processing' AND EXISTS(SELECT 1 FROM recordings WHERE id=? AND status='ready')",(text,time.time(),ident,ident))

def fail(root,ident,error):
    with storage.connection(root) as db:
        db.execute("UPDATE transcripts SET status='failed',error=?,updated=? WHERE id=? AND status='processing'",(error,time.time(),ident))

def defer(root,ident):
    with storage.connection(root) as db:
        db.execute("UPDATE transcripts SET status='queued',attempts=MAX(attempts-1,0),updated=? WHERE id=? AND status='processing'",(time.time(),ident))

def retry(root,ident):
    storage.path(root,ident)
    with storage.connection(root) as db:
        db.execute("UPDATE transcripts SET status='queued',attempts=0,error='',updated=? WHERE id=? AND status='failed'",(time.time(),ident))
