"""邮箱 + 密码账号与会话（多租户基础）。

设计要点（2026-10-29，为「完全隔离 + 开放注册」打底）：
  · 密码用 PBKDF2-HMAC-SHA256 + 每用户随机盐，绝不存明文；校验用常量时间比较。
  · 会话 token 只在登录/注册时返回一次，数据库里只存它的 SHA-256，泄露库也拿不到可用 token。
  · 邮箱大小写不敏感（UNIQUE COLLATE NOCASE），对外统一小写。
  · 开放注册，但有「总人数上限 + 每 IP 注册频率 + 登录失败锁定」三道闸。
  · 忘记密码不发邮件：由管理员用 user_admin.py 重置，生成一次性临时密码。

这个模块只依赖标准库，也不 import server.py，避免循环依赖。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import threading
import time

PBKDF2_ITERATIONS = 310_000
SESSION_DAYS = 90
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 128
MAX_EMAIL_LENGTH = 254

# 只做「看起来像邮箱」的结构校验：不联网、不发信，所以不追求 RFC 5322 全集。
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,}$")

# ---------------------------------------------------------------- 密码

def normalize_email(value) -> str:
    """邮箱统一小写、去空白；非法时抛 ValueError（消息可直接回给 App）。"""
    if not isinstance(value, str):
        raise ValueError("请输入邮箱")
    email = value.strip().lower()
    if not email or len(email) > MAX_EMAIL_LENGTH or not EMAIL_RE.fullmatch(email):
        raise ValueError("邮箱格式不正确")
    return email

def validate_password(value) -> str:
    if not isinstance(value, str):
        raise ValueError("请输入密码")
    if len(value) < MIN_PASSWORD_LENGTH:
        raise ValueError("密码至少 8 位")
    if len(value) > MAX_PASSWORD_LENGTH:
        raise ValueError("密码太长")
    if value.strip() == "":
        raise ValueError("密码不能全是空格")
    return value

def hash_password(password: str) -> str:
    """返回 `pbkdf2_sha256$迭代次数$盐$哈希`，全部 base64，便于以后换算法。"""
    validate_password(password)
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return "pbkdf2_sha256$%d$%s$%s" % (
        PBKDF2_ITERATIONS,
        base64.b64encode(salt).decode(),
        base64.b64encode(digest).decode(),
    )

def verify_password(password: str, stored: str) -> bool:
    """校验密码；任何格式/长度异常都只返回 False，不抛错（避免登录接口 500）。"""
    if not isinstance(password, str) or not isinstance(stored, str):
        return False
    try:
        algorithm, iterations, salt_b64, hash_b64 = stored.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(hash_b64)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iterations))
        return hmac.compare_digest(digest, expected)
    except (ValueError, TypeError):
        return False

def generate_password() -> str:
    """管理员重置时用的临时密码：12 位 URL 安全字符（>=8，含大小写/数字）。"""
    return secrets.token_urlsafe(9)

# ---------------------------------------------------------------- 表结构

def init_schema(db: sqlite3.Connection) -> None:
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          email TEXT NOT NULL UNIQUE COLLATE NOCASE,
          password_hash TEXT NOT NULL,
          role TEXT NOT NULL DEFAULT 'user',
          created_at REAL NOT NULL,
          disabled INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS sessions (
          token_hash TEXT PRIMARY KEY,
          user_id INTEGER NOT NULL,
          created_at REAL NOT NULL,
          expires_at REAL NOT NULL,
          last_seen REAL,
          ip TEXT
        );
        CREATE INDEX IF NOT EXISTS sessions_user_idx ON sessions(user_id);
        CREATE INDEX IF NOT EXISTS sessions_expiry_idx ON sessions(expires_at);
        """
    )

def ensure_owner(db: sqlite3.Connection, email: str) -> int:
    """保证存在一个管理员账号，用于旧 App 密钥映射与人工重置。

    密码是**随机且不打印**的：老用户继续用访问密钥；要用邮箱登录时，
    运行 `python3 user_admin.py reset <email>` 拿一次性临时密码即可。
    """
    email = normalize_email(email)
    row = db.execute("SELECT id, role FROM users WHERE email=?", (email,)).fetchone()
    if row:
        if row["role"] != "admin":
            db.execute("UPDATE users SET role='admin' WHERE id=?", (row["id"],))
        return int(row["id"])
    db.execute(
        "INSERT INTO users(email,password_hash,role,created_at,disabled) VALUES(?,?,?,?,0)",
        (email, hash_password(secrets.token_urlsafe(24)), "admin", time.time()),
    )
    return int(db.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()["id"])

def create_user(db: sqlite3.Connection, email: str, password: str, role: str = "user",
                max_users: int = 0) -> int:
    """开放注册入口。max_users > 0 时超限抛 ValueError。"""
    email = normalize_email(email)
    password = validate_password(password)
    if max_users > 0:
        total = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        if total >= max_users:
            raise ValueError("注册人数已满，请联系管理员")
    if db.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
        raise ValueError("这个邮箱已经注册")
    db.execute(
        "INSERT INTO users(email,password_hash,role,created_at,disabled) VALUES(?,?,?,?,0)",
        (email, hash_password(password), "user" if role != "admin" else "admin", time.time()),
    )
    return int(db.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()["id"])

def set_password(db: sqlite3.Connection, email: str, password: str) -> int:
    """管理员重置密码：更新哈希并踢掉该账号全部会话。"""
    email = normalize_email(email)
    row = db.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
    if not row:
        raise ValueError("账号不存在")
    db.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(password), row["id"]))
    revoke_user_sessions(db, row["id"])
    return int(row["id"])

def change_password(db: sqlite3.Connection, user_id: int, old_password: str,
                    new_password: str, keep_token: str | None = None) -> None:
    row = db.execute("SELECT password_hash FROM users WHERE id=?", (user_id,)).fetchone()
    if not row or not verify_password(old_password, row["password_hash"]):
        raise ValueError("原密码不正确")
    db.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(new_password), user_id))
    revoke_user_sessions(db, user_id, except_token=keep_token)

# ---------------------------------------------------------------- 登录 / 会话

def authenticate(db: sqlite3.Connection, email: str, password: str):
    """成功返回 user 行，失败一律返回 None（不区分「邮箱不存在」和「密码错」）。"""
    try:
        email = normalize_email(email)
    except ValueError:
        return None
    row = db.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if not row or row["disabled"]:
        return None
    if not verify_password(password, row["password_hash"]):
        return None
    return row

def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()

def issue_session(db: sqlite3.Connection, user_id: int, ip: str = "",
                  days: int = SESSION_DAYS) -> tuple[str, float]:
    """新建会话，返回 (明文 token, 过期时间)。明文只在这一次响应里出现。"""
    token = secrets.token_urlsafe(32)
    now = time.time()
    expires = now + days * 86400
    db.execute(
        "INSERT INTO sessions(token_hash,user_id,created_at,expires_at,last_seen,ip) VALUES(?,?,?,?,?,?)",
        (_token_hash(token), int(user_id), now, expires, now, ip[:64]),
    )
    return token, expires

def resolve_session(db: sqlite3.Connection, token: str):
    if not isinstance(token, str) or len(token) < 20 or len(token) > 200:
        return None
    now = time.time()
    try:
        row = db.execute(
            "SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id "
            "WHERE s.token_hash=? AND s.expires_at>? AND u.disabled=0",
            (_token_hash(token), now),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row:
        db.execute("UPDATE sessions SET last_seen=? WHERE token_hash=?", (now, _token_hash(token)))
    return row

def revoke_session(db: sqlite3.Connection, token: str) -> None:
    if isinstance(token, str) and token:
        db.execute("DELETE FROM sessions WHERE token_hash=?", (_token_hash(token),))

def revoke_user_sessions(db: sqlite3.Connection, user_id: int, except_token: str | None = None) -> None:
    if except_token:
        db.execute("DELETE FROM sessions WHERE user_id=? AND token_hash<>?",
                   (int(user_id), _token_hash(except_token)))
    else:
        db.execute("DELETE FROM sessions WHERE user_id=?", (int(user_id),))

def purge_expired_sessions(db: sqlite3.Connection) -> None:
    db.execute("DELETE FROM sessions WHERE expires_at<?", (time.time(),))

# ---------------------------------------------------------------- 限流

class Throttle:
    """进程内的简易失败计数器（单进程 ThreadingHTTPServer 足够；将来上 Redis 再替换）。

    · fail() 累计失败；达到 limit 后锁定 lockout 秒；
    · succeed() 清零；
    · retry_after() 返回还需等待的秒数（0 = 可以尝试）。
    """

    def __init__(self, limit: int, window: float, lockout: float):
        self.limit = max(1, int(limit))
        self.window = float(window)
        self.lockout = float(lockout)
        self._lock = threading.Lock()
        self._state: dict[str, tuple[int, float, float]] = {}

    def retry_after(self, key: str) -> int:
        now = time.monotonic()
        with self._lock:
            count, first, locked_until = self._state.get(key, (0, 0.0, 0.0))
            if locked_until > now:
                return int(locked_until - now) + 1
            if count and now - first > self.window:
                self._state.pop(key, None)
                return 0
            return 0

    def fail(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            count, first, locked_until = self._state.get(key, (0, now, 0.0))
            if not count or now - first > self.window:
                count, first = 0, now
            count += 1
            locked_until = now + self.lockout if count >= self.limit else 0.0
            self._state[key] = (count, first, locked_until)
            if len(self._state) > 20000:   # 防止被刷爆内存
                self._state = {k: v for k, v in self._state.items() if v[2] > now or now - v[1] <= self.window}

    def succeed(self, key: str) -> None:
        with self._lock:
            self._state.pop(key, None)

LOGIN_THROTTLE = Throttle(limit=10, window=15 * 60, lockout=15 * 60)
REGISTER_THROTTLE = Throttle(limit=5, window=60 * 60, lockout=60 * 60)

def client_ip(headers, remote: str) -> str:
    """取真实客户端 IP。nginx 已经设置 X-Real-IP；只信任这个头。"""
    real = headers.get("X-Real-IP") if headers else None
    if real and re.fullmatch(r"[0-9a-fA-F:.]{2,45}", real.strip()):
        return real.strip()
    return remote or "unknown"

def max_users_from_env() -> int:
    raw = os.environ.get("SIMVOICE_MAX_USERS", "200")
    try:
        value = int(raw)
    except ValueError:
        return 200
    return max(0, value)
