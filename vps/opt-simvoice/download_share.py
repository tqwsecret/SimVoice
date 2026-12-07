#!/usr/bin/python3
"""下载区文件的临时分享链接：给不登录的人（例如帮忙烧板子的卖家）下一个文件。

- 链接 = https://<主控域名>/v1/share/<随机码>；库里只存随机码的 sha256，随机码只在生成时显示一次。
- 限时（默认 72 小时）+ 限次（默认 5 次）；到期、用完、撤销后打开都是 410。
- 「一次下载」= 从第 0 字节开始的请求；断点续传（Range 从中间开始）不算次数，
  但总共发出的字节不能超过「次数 × 文件大小」，所以靠续传绕不过次数限制。
- 只能分享自己下载区（user-<id>/ 和 all/）里现有的文件；文件被删了链接就失效。

生成 / 查看 / 撤销在主控上跑（vps/scripts/downloads.sh share / shares / unshare 会 ssh 过来调用）：
    python3 download_share.py create --db 库 --email 邮箱 --file 相对路径 [--hours 72] [--max 5]
    python3 download_share.py list   --db 库 --email 邮箱
    python3 download_share.py revoke --db 库 --email 邮箱 --id 编号
"""
import argparse
import hashlib
import os
import secrets
import sqlite3
import time

DEFAULT_HOURS = 72
DEFAULT_MAX = 5
MAX_HOURS = 30 * 24
MAX_DOWNLOADS = 100


def migrate(db):
    db.execute("CREATE TABLE IF NOT EXISTS download_share ("
               "id INTEGER PRIMARY KEY AUTOINCREMENT, token_hash TEXT NOT NULL UNIQUE, owner_id INTEGER NOT NULL,"
               "rel TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL,"
               "max_downloads INTEGER NOT NULL, downloads INTEGER NOT NULL DEFAULT 0, revoked INTEGER NOT NULL DEFAULT 0,"
               "bytes_served INTEGER NOT NULL DEFAULT 0)")


def token_hash(token):
    return hashlib.sha256(token.encode("ascii", "replace")).hexdigest()


def valid_token(token):
    return isinstance(token, str) and 20 <= len(token) <= 64 and all(c.isalnum() or c in "-_" for c in token)


def create(db, owner, rel, hours=DEFAULT_HOURS, max_downloads=DEFAULT_MAX, now=None):
    """生成一条链接，返回 (编号, 随机码)。调用方负责确认 rel 是这个账号能下载的文件。"""
    if not (0 < hours <= MAX_HOURS):
        raise ValueError("有效期要在 1 小时到 30 天之间")
    if not (0 < max_downloads <= MAX_DOWNLOADS):
        raise ValueError("下载次数要在 1 到 %d 之间" % MAX_DOWNLOADS)
    now = time.time() if now is None else now
    token = secrets.token_urlsafe(24)
    cursor = db.execute("INSERT INTO download_share(token_hash, owner_id, rel, created_at, expires_at, max_downloads) "
                        "VALUES(?,?,?,?,?,?)", (token_hash(token), int(owner), rel, now, now + hours * 3600,
                                                int(max_downloads)))
    return cursor.lastrowid, token


def check(db, token, now=None):
    """链接现在能不能用：返回 (行, None) 或 (None, 给下载人看的原因)。"""
    if not valid_token(token):
        return None, "链接无效"
    now = time.time() if now is None else now
    row = db.execute("SELECT * FROM download_share WHERE token_hash=?", (token_hash(token),)).fetchone()
    if not row:
        return None, "链接无效"
    if row["revoked"]:
        return None, "链接已被撤销"
    if row["expires_at"] <= now:
        return None, "链接已过期"
    if row["downloads"] >= row["max_downloads"]:
        return None, "下载次数已用完"
    return row, None


def count_download(db, share_id):
    """从头开始的下载记一次；并发时也不会超过上限。返回 True = 记上了（可以发文件）。"""
    cursor = db.execute("UPDATE download_share SET downloads=downloads+1 WHERE id=? AND downloads<max_downloads",
                        (int(share_id),))
    return cursor.rowcount == 1


def within_budget(row, size, wanted):
    """已发的加上这次要发的，不超过「次数 × 文件大小」：续传不记次数，靠这个兜住总量。"""
    return row["bytes_served"] + int(wanted) <= row["max_downloads"] * int(size)


def add_bytes(db, share_id, sent):
    db.execute("UPDATE download_share SET bytes_served=bytes_served+? WHERE id=?", (max(int(sent), 0), int(share_id)))


def list_shares(db, owner):
    return db.execute("SELECT id, rel, created_at, expires_at, max_downloads, downloads, revoked "
                      "FROM download_share WHERE owner_id=? ORDER BY id DESC", (int(owner),)).fetchall()


def revoke(db, owner, share_id):
    return db.execute("UPDATE download_share SET revoked=1 WHERE id=? AND owner_id=?",
                      (int(share_id), int(owner))).rowcount == 1


def owner_file(downloads, owner, rel):
    """rel 在这个账号下载区里对应的文件（user-<id>/ 优先，其次 all/）；不在、隐藏、符号链接、越界都返回 None。"""
    if not rel or rel.startswith("/") or "\\" in rel or any(part in ("", ".", "..") or part.startswith(".")
                                                            for part in rel.split("/")):
        return None
    for sub in ("user-%d" % int(owner), "all"):
        base = os.path.realpath(os.path.join(downloads, sub))
        full = os.path.join(base, rel)
        if os.path.isfile(full) and not os.path.islink(full) and os.path.realpath(full).startswith(base + os.sep):
            return full
    return None


def _when(value):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(value))


def main():
    parser = argparse.ArgumentParser(description="下载区临时分享链接")
    parser.add_argument("action", choices=["create", "list", "revoke"])
    parser.add_argument("--db", required=True)
    parser.add_argument("--email", required=True)
    parser.add_argument("--file", default="")
    parser.add_argument("--hours", type=float, default=DEFAULT_HOURS)
    parser.add_argument("--max", type=int, default=DEFAULT_MAX)
    parser.add_argument("--id", type=int, default=0)
    parser.add_argument("--host", default=os.environ.get("SIMVOICE_HOST", ""))
    args = parser.parse_args()
    db = sqlite3.connect(args.db, timeout=10)
    db.row_factory = sqlite3.Row
    migrate(db)
    user = db.execute("SELECT id FROM users WHERE lower(email)=lower(?)", (args.email,)).fetchone()
    if not user:
        raise SystemExit("主控上没有这个账号")
    owner = user["id"]
    if args.action == "create":
        downloads = os.environ.get("SIMVOICE_DOWNLOADS", "/var/lib/simvoice/downloads")
        if not owner_file(downloads, owner, args.file):
            raise SystemExit("这个账号的下载区里没有：%s（先用 downloads.sh push 放进去）" % args.file)
        try:
            share_id, token = create(db, owner, args.file, args.hours, args.max)
        except ValueError as error:
            raise SystemExit(str(error))
        db.commit()
        row = db.execute("SELECT expires_at FROM download_share WHERE id=?", (share_id,)).fetchone()
        print("编号 %d：%s，%s 前有效，最多下载 %d 次" % (share_id, args.file, _when(row["expires_at"]), args.max))
        print("https://%s/v1/share/%s" % (args.host or "<主控域名>", token))
    elif args.action == "list":
        now = time.time()
        for row in list_shares(db, owner):
            state = ("已撤销" if row["revoked"] else "已过期" if row["expires_at"] <= now
                     else "已用完" if row["downloads"] >= row["max_downloads"] else "可用")
            print("%3d  %s  下载 %d/%d  到期 %s  %s" % (row["id"], state, row["downloads"], row["max_downloads"],
                                                    _when(row["expires_at"]), row["rel"]))
    else:
        if not revoke(db, owner, args.id):
            raise SystemExit("没有这条链接：%d" % args.id)
        db.commit()
        print("已撤销编号 %d" % args.id)


if __name__ == "__main__":
    main()
