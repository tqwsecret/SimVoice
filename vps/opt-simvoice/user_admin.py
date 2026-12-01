"""账号管理 CLI（只在服务器上由管理员运行）。

用法：
  python3 user_admin.py owner you@example.com [密码]   # 把内置管理员改成你的邮箱（可指定密码）
  python3 user_admin.py reset you@example.com [密码]   # 忘记密码时重置（不给密码就生成随机临时密码）
  python3 user_admin.py list                    # 列出账号（不含密码）
  python3 user_admin.py disable user@x.com
  python3 user_admin.py enable  user@x.com

密文只写进数据库；随机生成的临时密码只打印这一次，请立刻在 App 里改成自己的密码。
（命令行里直接给密码会留在 shell 历史里，自己权衡。）
"""
from __future__ import annotations

import os
import sys

import auth
import server

DEFAULT_OWNER = "owner@simvoice.local"

def open_db():
    path = os.environ.get("SIMVOICE_APP_DB", "simvoice.sqlite3")
    # server.init 会建表、做迁移、保证有一个管理员账号；返回值是管理员 user id。
    server.init(path)
    return path

def print_credentials(email: str, password: str) -> None:
    print("邮箱：%s" % email)
    print("临时密码：%s" % password)
    print("请打开 App 用这组邮箱/密码登录，登录后立刻在设置里改密码；这串密码不会再显示。")

def password_argument(argv, index):
    """给了第 index 个参数就当密码用（并校验长度），否则生成随机临时密码。"""
    if len(argv) > index:
        return auth.validate_password(argv[index])
    return auth.generate_password()

def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 2
    command = argv[1]
    path = open_db()
    with server.connect(path) as db:
        if command == "owner":
            if len(argv) < 3:
                print("用法：python3 user_admin.py owner <email> [密码]")
                return 2
            email = auth.normalize_email(argv[2])
            # 首次设置：把内置占位管理员「改名」，保留 user id，
            # 这样既有 device/messages 的 owner_id 不用迁移也能继续归你。
            default_row = db.execute("SELECT id FROM users WHERE email=?", (DEFAULT_OWNER,)).fetchone()
            existing = db.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
            if default_row and not existing:
                db.execute("UPDATE users SET email=?, role='admin' WHERE id=?", (email, default_row["id"]))
                user_id = int(default_row["id"])
            else:
                user_id = auth.ensure_owner(db, email)
            password = password_argument(argv, 3)
            auth.set_password(db, email, password)
            sip_changed = server.revoke_user_access(db, user_id, "admin_reset")
            db.commit()
            if sip_changed:
                server.write_asterisk(path)
            server.write_policy(path, os.environ.get("SIMVOICE_VOICE_ROOT"))
            print_credentials(email, password)
            return 0
        if command == "reset":
            if len(argv) < 3:
                print("用法：python3 user_admin.py reset <email> [密码]")
                return 2
            email = auth.normalize_email(argv[2])
            password = password_argument(argv, 3)
            auth.set_password(db, email, password)
            row = db.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
            sip_changed = server.revoke_user_access(db, int(row["id"]), "admin_reset")
            db.commit()
            if sip_changed:
                server.write_asterisk(path)
            server.write_policy(path, os.environ.get("SIMVOICE_VOICE_ROOT"))
            print_credentials(email, password)
            return 0
        if command == "list":
            rows = db.execute("SELECT id,email,role,disabled,created_at FROM users ORDER BY id").fetchall()
            print("id  email                          role   disabled  created")
            for row in rows:
                print("%-3d %-30s %-6s %-8s %s" % (
                    row["id"], row["email"], row["role"], row["disabled"],
                    row["created_at"]))
            return 0
        if command in ("disable", "enable"):
            if len(argv) < 3:
                print("用法：python3 user_admin.py %s <email>" % command)
                return 2
            email = auth.normalize_email(argv[2])
            row = db.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
            if not row:
                print("账号不存在：%s" % email)
                return 1
            disabled = 1 if command == "disable" else 0
            db.execute("UPDATE users SET disabled=? WHERE id=?", (disabled, row["id"]))
            sip_changed = False
            if disabled:
                auth.revoke_user_sessions(db, int(row["id"]))
                # 停用同时作废旧 SIP 凭据与推送绑定（启用时不恢复，重新登录后重新领取）。
                sip_changed = server.revoke_user_access(db, int(row["id"]), "disabled")
                server.cancel_account_queued_tasks(db, int(row["id"]))
            db.commit()
            if sip_changed:
                server.write_asterisk(path)
            server.write_policy(path, os.environ.get("SIMVOICE_VOICE_ROOT"))
            print("%s：%s" % ("已停用" if disabled else "已启用", email))
            return 0
        print("未知命令：%s" % command)
        print(__doc__)
        return 2

if __name__ == "__main__":
    sys.exit(main(sys.argv))
