""" 邮箱 + 密码账号/会话测试。"""
import io
import json
import tempfile
import time
import unittest

import auth
import server
import tg_notify
import voice_storage as storage

LEGACY = "a" * 32


class AuthTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = self.folder.name + "/test.sqlite3"
        server.init(self.path)
        self.api = server.handler(self.path, LEGACY)
        # 限流是进程级单例，测试之间清空，避免互相影响。
        auth.LOGIN_THROTTLE._state.clear()
        auth.REGISTER_THROTTLE._state.clear()

    def tearDown(self):
        self.folder.cleanup()

    def call(self, route, body=None, token=LEGACY):
        payload = json.dumps(body).encode() if body is not None else b""
        method = "POST" if body is not None else "GET"
        authorization = ("Authorization: Bearer " + token + "\r\n") if token else ""
        raw = (f"{method} /v1/{route} HTTP/1.0\r\n"
               f"{authorization}"
               f"Content-Length: {len(payload)}\r\n\r\n").encode() + payload

        class Connection:
            output = bytearray()
            def makefile(self, *_):
                return io.BytesIO(raw)
            def sendall(self, data):
                self.output.extend(data)

        connection = Connection()
        self.api(connection, ("127.0.0.1", 1), None)
        headers, response = bytes(connection.output).split(b"\r\n\r\n", 1)
        return int(headers.split()[1]), json.loads(response)

    def register(self, email="user@example.com", password="password123"):
        return self.call("auth/register", {"email": email, "password": password}, token="")

    def test_register_login_me_and_legacy_compatibility(self):
        code, body = self.register()
        self.assertEqual(code, 201)
        self.assertEqual(body["email"], "user@example.com")
        self.assertTrue(body["token"])
        session = body["token"]

        # 会话 token 能访问 App 接口
        self.assertEqual(self.call("status", token=session)[0], 200)
        self.assertEqual(self.call("auth/me", token=session)[1]["email"], "user@example.com")

        # 旧访问密钥仍然能用（映射管理员）
        self.assertEqual(self.call("status")[0], 200)
        self.assertEqual(self.call("auth/me")[1]["role"], "admin")

        # 错误/缺失 token 一律 401
        self.assertEqual(self.call("status", token="wrong")[0], 401)
        self.assertEqual(self.call("status", token="")[0], 401)

        # 登录拿新会话
        code, logged = self.call("auth/login", {"email": "user@example.com", "password": "password123"}, token="")
        self.assertEqual(code, 200)
        self.assertTrue(logged["token"])

    def test_duplicate_wrong_password_and_email_case(self):
        self.assertEqual(self.register("User@Example.com")[0], 201)
        self.assertEqual(self.register("user@example.com")[0], 409)
        code, body = self.call("auth/login", {"email": "USER@example.com", "password": "password123"}, token="")
        self.assertEqual(code, 200)
        self.assertEqual(body["email"], "user@example.com")
        self.assertEqual(self.call("auth/login", {"email": "user@example.com", "password": "wrongpass"}, token="")[0], 401)
        self.assertEqual(self.call("auth/login", {"email": "nobody@example.com", "password": "password123"}, token="")[0], 401)

    def test_password_change_and_logout(self):
        session = self.register()[1]["token"]
        self.assertEqual(self.call("auth/password", {"old_password": "bad", "new_password": "newpassword1"}, token=session)[0], 400)
        self.assertEqual(self.call("auth/password", {"old_password": "password123", "new_password": "newpassword1"}, token=session)[0], 200)
        # 旧密码失效，新密码可登录
        self.assertEqual(self.call("auth/login", {"email": "user@example.com", "password": "password123"}, token="")[0], 401)
        fresh = self.call("auth/login", {"email": "user@example.com", "password": "newpassword1"}, token="")[1]["token"]
        # 改密后其它会话被踢；当前会话保留
        self.assertEqual(self.call("auth/me", token=session)[0], 200)
        self.assertEqual(self.call("auth/logout", {}, token=session)[0], 200)
        self.assertEqual(self.call("auth/me", token=session)[0], 401)
        self.assertEqual(self.call("auth/me", token=fresh)[0], 200)

    def test_admin_reset_kicks_sessions(self):
        session = self.register()[1]["token"]
        with server.connect(self.path) as db:
            password = auth.generate_password()
            auth.set_password(db, "user@example.com", password)
            db.commit()
        self.assertEqual(self.call("auth/me", token=session)[0], 401)
        self.assertEqual(self.call("auth/login", {"email": "user@example.com", "password": password}, token="")[0], 200)

    def seed_access(self, user_id, endpoint):
        """给一个账号造好 SIP 端点 + 推送 token，返回 SIP 密码，供撤销前后对比。"""
        with server.connect(self.path) as db:
            db.execute("INSERT INTO user_sip(owner_id,endpoint,password,created_at) VALUES(?,?,?,'now')",
                       (user_id, endpoint, "old-sip-secret"))
            for token in ("a" * 64, "b" * 64):
                db.execute("INSERT INTO push_tokens(token,user_id,name,kind,cancel_voip,created_at,updated_at) "
                           "VALUES(?,?,'iPhone','alert',0,1,1)", (token, user_id))
            db.commit()
        return "old-sip-secret"

    def user_id_of(self, email="user@example.com"):
        with server.connect(self.path) as db:
            return int(db.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()["id"])

    def test_password_change_revokes_sip_push_and_audits(self):
        """【R5b】自改密码后：旧 SIP 密码轮换、推送 token 清空、写审计；当前会话保留。"""
        session = self.register()[1]["token"]
        user_id = self.user_id_of()
        self.seed_access(user_id, "1221")
        code, _ = self.call("auth/password", {"old_password": "password123",
                                              "new_password": "newpassword1"}, token=session)
        self.assertEqual(code, 200)
        with server.connect(self.path) as db:
            sip = db.execute("SELECT endpoint,password FROM user_sip WHERE owner_id=?", (user_id,)).fetchone()
            pushes = db.execute("SELECT COUNT(*) FROM push_tokens WHERE user_id=?", (user_id,)).fetchone()[0]
            events = [row["event"] for row in db.execute(
                "SELECT event FROM security_events WHERE user_id=?", (user_id,))]
        self.assertEqual(sip["endpoint"], "1221")          # 动态端点：只换密码不换号
        self.assertNotEqual(sip["password"], "old-sip-secret")
        self.assertEqual(pushes, 0)
        self.assertEqual(events, ["password_changed"])
        self.assertEqual(self.call("auth/me", token=session)[0], 200)   # 当前会话仍在

    def test_revoke_static_endpoint_moves_to_dynamic(self):
        """【R5b】静态段（1201~1220）密码在 secrets 里改不了 → 换到动态端点，旧端点腾空。"""
        self.register()
        user_id = self.user_id_of()
        self.seed_access(user_id, "1205")
        with server.connect(self.path) as db:
            changed = server.revoke_user_access(db, user_id, "admin_reset")
            db.commit()
        self.assertTrue(changed)
        with server.connect(self.path) as db:
            row = db.execute("SELECT endpoint,password FROM user_sip WHERE owner_id=?", (user_id,)).fetchone()
        self.assertNotIn(row["endpoint"], server.STATIC_APP_ENDPOINTS)
        self.assertNotEqual(row["password"], "old-sip-secret")

    def test_revoke_without_sip_row_still_clears_push(self):
        """【R5b】没领过 SIP 端点的账号：不渲染 Asterisk，但推送照删、审计照写。"""
        session = self.register()[1]["token"]
        user_id = self.user_id_of()
        with server.connect(self.path) as db:
            db.execute("INSERT INTO push_tokens(token,user_id,name,kind,cancel_voip,created_at,updated_at) "
                       "VALUES(?,?,'iPhone','voip',1,1,1)", ("c" * 64, user_id))
            db.commit()
        code, _ = self.call("auth/password", {"old_password": "password123",
                                              "new_password": "newpassword1"}, token=session)
        self.assertEqual(code, 200)
        with server.connect(self.path) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM user_sip WHERE owner_id=?", (user_id,)).fetchone())
            self.assertEqual(db.execute("SELECT COUNT(*) FROM push_tokens WHERE user_id=?",
                                        (user_id,)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT event FROM security_events WHERE user_id=?",
                                        (user_id,)).fetchone()["event"], "password_changed")

    def test_admin_reset_revokes_sip_and_push(self):
        """【R5b】管理员重置（CLI 走的同一套）：会话全踢 + SIP 轮换 + 推送清空 + 审计。"""
        session = self.register()[1]["token"]
        user_id = self.user_id_of()
        self.seed_access(user_id, "1222")
        with server.connect(self.path) as db:
            auth.set_password(db, "user@example.com", auth.generate_password())
            changed = server.revoke_user_access(db, user_id, "admin_reset")
            db.commit()
        self.assertTrue(changed)
        self.assertEqual(self.call("auth/me", token=session)[0], 401)
        with server.connect(self.path) as db:
            sip = db.execute("SELECT password FROM user_sip WHERE owner_id=?", (user_id,)).fetchone()
            pushes = db.execute("SELECT COUNT(*) FROM push_tokens WHERE user_id=?", (user_id,)).fetchone()[0]
            event = db.execute("SELECT event FROM security_events WHERE user_id=?", (user_id,)).fetchone()
        self.assertNotEqual(sip["password"], "old-sip-secret")
        self.assertEqual(pushes, 0)
        self.assertEqual(event["event"], "admin_reset")

    def test_delete_account_removes_only_own_data(self):
        """【R8-1】注销：本账号数据/录音/凭据全清、设备解绑；另一个账号完全不受影响。"""
        session = self.register("user@example.com")[1]["token"]
        self.register("other@example.com")
        user_id = self.user_id_of("user@example.com")
        other_id = self.user_id_of("other@example.com")
        voice = tempfile.TemporaryDirectory()
        self.addCleanup(voice.cleanup)
        storage.init(voice.name, server.DEFAULTS)
        self.api = server.handler(self.path, LEGACY, voice_root=voice.name)
        with server.connect(self.path) as db:
            db.execute("INSERT INTO device(id,seen,claimed,owner_id,name,imei,token) VALUES(51,?,1,?,?,?,?)",
                       (time.time(), user_id, "Mine", "1" * 15, "t" * 64))
            db.execute("INSERT INTO device(id,seen,claimed,owner_id,name,imei,token) VALUES(52,?,1,?,?,?,?)",
                       (time.time(), other_id, "Other", "2" * 15, "u" * 64))
            db.execute("INSERT INTO messages(id,number,body,direction,status,created_at,device_id,owner_id) "
                       "VALUES('m-mine','+1555','x','inbound','received','now',51,?)", (user_id,))
            db.execute("INSERT INTO messages(id,number,body,direction,status,created_at,device_id,owner_id) "
                       "VALUES('m-other','+1666','y','inbound','received','now',52,?)", (other_id,))
            db.execute("INSERT INTO calls(id,number,direction,state,created_at,device_id,owner_id) "
                       "VALUES('c-mine','+1555','inbound','ended','now',51,?)", (user_id,))
            db.execute("INSERT INTO contacts(owner_id,number,name,updated_at) VALUES(?, '+1555', 'A', 'now')",
                       (user_id,))
            db.execute("INSERT INTO contacts(owner_id,number,name,updated_at) VALUES(?, '+1666', 'B', 'now')",
                       (other_id,))
            db.execute("INSERT INTO user_sip(owner_id,endpoint,password,created_at) VALUES(?,'1221','old-secret','now')",
                       (user_id,))
            db.execute("INSERT INTO push_tokens(token,user_id,name,kind,cancel_voip,created_at,updated_at) "
                       "VALUES(?,?,'iPhone','alert',0,1,1)", ("a" * 64, user_id))
            # TG 残留（主库）：轮询游标 + 指令回执，两个账号各一份作对照。
            db.execute("CREATE TABLE IF NOT EXISTS tg_state_account("
                       "owner_id INTEGER PRIMARY KEY, offset INTEGER NOT NULL DEFAULT 0, bot TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS tg_commands("
                       "id TEXT PRIMARY KEY, created REAL NOT NULL, notified REAL)")
            db.execute("INSERT INTO tg_state_account(owner_id,offset,bot) VALUES(?,9,'b')", (user_id,))
            db.execute("INSERT INTO tg_state_account(owner_id,offset,bot) VALUES(?,9,'b')", (other_id,))
            db.execute("INSERT INTO tg_commands VALUES('m-mine',1,NULL)")
            db.execute("INSERT INTO tg_commands VALUES('m-other',1,NULL)")
            db.commit()
        # TG 残留（voice 库）：账号 bot 配置（含密钥）+ 排队待发的通知。
        with storage.connection(voice.name) as vdb:
            tg_notify.init(vdb)
            vdb.execute("INSERT INTO tg_account(owner_id,bot_token,chat_id,enabled,updated_at) "
                        "VALUES(?,?,?,1,1)", (user_id, "bot-secret-mine", "12345"))
            vdb.execute("INSERT INTO tg_account(owner_id,bot_token,chat_id,enabled,updated_at) "
                        "VALUES(?,?,?,1,1)", (other_id, "bot-secret-other", "67890"))
            vdb.execute("INSERT INTO tg_outbox(id,message,created_at,owner_id) "
                        "VALUES('sms:mine:1','x',1,?)", (user_id,))
            vdb.execute("INSERT INTO tg_outbox(id,message,created_at,owner_id) "
                        "VALUES('sms:other:1','y',1,?)", (other_id,))
        # 故意留一段「录音中」的音频：注销要立即删除，不因进行中而跳过。
        ident = storage.start(voice.name, "+1555", "inbound", "automatic", device_id=51)
        storage.path(voice.name, ident).write_bytes(b"RIFF")
        # 口令错误、未确认都拒绝
        self.assertEqual(self.call("auth/delete", {"password": "wrong", "confirm": True}, token=session)[0], 403)
        self.assertEqual(self.call("auth/delete", {"password": "password123"}, token=session)[0], 400)
        code, body = self.call("auth/delete", {"password": "password123", "confirm": True}, token=session)
        self.assertEqual(code, 200)
        self.assertTrue(body["pending"])
        purge_at = body["purge_at"]
        self.assertAlmostEqual(purge_at - time.time(), 7 * 86400, delta=60)
        # 等待期内账号和数据都还在，登录和 me 都能看到计划删除时间。
        self.assertEqual(self.call("auth/me", token=session)[1]["deletion_purge_at"], purge_at)
        self.assertEqual(self.call("auth/login", {"email": "user@example.com", "password": "password123"},
                                   token="")[1]["deletion_purge_at"], purge_at)
        self.assertEqual(server.purge_due_accounts(self.path, voice.name, 1, now=purge_at - 60), 0)
        self.assertTrue(storage.path(voice.name, ident).exists())
        # 重复申请不重置时间。
        self.assertEqual(self.call("auth/delete", {"password": "password123", "confirm": True},
                                   token=session)[1]["purge_at"], purge_at)
        # 撤销后即使时间到了也不删。
        self.assertEqual(self.call("auth/delete/cancel", {}, token=session)[0], 200)
        self.assertIsNone(self.call("auth/me", token=session)[1]["deletion_purge_at"])
        self.assertEqual(server.purge_due_accounts(self.path, voice.name, 1, now=purge_at + 60), 0)
        # 再申请一次，到期才真正删除。
        purge_at = self.call("auth/delete", {"password": "password123", "confirm": True}, token=session)[1]["purge_at"]
        self.assertEqual(server.purge_due_accounts(self.path, voice.name, 1, now=purge_at + 1), 1)
        with server.connect(self.path) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM account_deletions WHERE user_id=?", (user_id,)).fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM users WHERE id=?", (user_id,)).fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM sessions WHERE user_id=?", (user_id,)).fetchone())
            for table, column in (("messages", "owner_id"), ("calls", "owner_id"),
                                  ("contacts", "owner_id"), ("user_sip", "owner_id"),
                                  ("push_tokens", "user_id")):
                self.assertEqual(db.execute("SELECT COUNT(*) FROM %s WHERE %s=?" % (table, column),
                                            (user_id,)).fetchone()[0], 0, table)
            device = db.execute("SELECT owner_id,claimed,token,own FROM device WHERE id=51").fetchone()
            self.assertIsNone(device["owner_id"])
            self.assertEqual(device["claimed"], 0)
            self.assertIsNone(device["token"])
            self.assertIsNone(device["own"])
            self.assertEqual(db.execute("SELECT owner_id FROM device WHERE id=52").fetchone()[0], other_id)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM messages WHERE owner_id=?",
                                        (other_id,)).fetchone()[0], 1)
            self.assertIsNotNone(db.execute("SELECT 1 FROM security_events WHERE user_id=? AND event='account_deleted'",
                                            (user_id,)).fetchone())
            # TG 主库残留：游标与指令回执都清完，另一个账号的保留。
            self.assertIsNone(db.execute("SELECT 1 FROM tg_state_account WHERE owner_id=?",
                                         (user_id,)).fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM tg_commands WHERE id='m-mine'").fetchone())
            self.assertIsNotNone(db.execute("SELECT 1 FROM tg_state_account WHERE owner_id=?",
                                            (other_id,)).fetchone())
            self.assertIsNotNone(db.execute("SELECT 1 FROM tg_commands WHERE id='m-other'").fetchone())
        # TG voice 库残留：bot 密钥与待发队列清完，另一个账号的保留。
        with storage.connection(voice.name) as vdb:
            self.assertIsNone(vdb.execute("SELECT 1 FROM tg_account WHERE owner_id=?",
                                          (user_id,)).fetchone())
            self.assertIsNone(vdb.execute("SELECT 1 FROM tg_outbox WHERE owner_id=?",
                                          (user_id,)).fetchone())
            self.assertIsNotNone(vdb.execute("SELECT 1 FROM tg_account WHERE owner_id=?",
                                             (other_id,)).fetchone())
            self.assertIsNotNone(vdb.execute("SELECT 1 FROM tg_outbox WHERE owner_id=?",
                                             (other_id,)).fetchone())
        self.assertFalse(storage.path(voice.name, ident).exists())
        self.assertEqual(storage.listing(voice.name, [51]), [])
        self.assertEqual(self.call("auth/me", token=session)[0], 401)
        self.assertEqual(self.call("auth/login", {"email": "user@example.com",
                                                  "password": "password123"}, token="")[0], 401)
        other_session = self.call("auth/login", {"email": "other@example.com",
                                                 "password": "password123"}, token="")[1]["token"]
        self.assertEqual(self.call("auth/me", token=other_session)[0], 200)

    def test_purge_skips_admin_even_if_promoted_during_grace(self):
        session = self.register()[1]["token"]
        purge_at = self.call("auth/delete", {"password": "password123", "confirm": True}, token=session)[1]["purge_at"]
        with server.connect(self.path) as db:
            db.execute("UPDATE users SET role='admin' WHERE email='user@example.com'")
            db.commit()
        self.assertEqual(server.purge_due_accounts(self.path, None, 1, now=purge_at + 1), 0)
        with server.connect(self.path) as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM users WHERE email='user@example.com'").fetchone())

    def test_delete_account_rejects_legacy_and_admin(self):
        """【R8-1】旧访问密钥（映射管理员）和 App 内管理员账号都不能走注销接口。"""
        self.assertEqual(self.call("auth/delete", {"password": "x", "confirm": True})[0], 403)
        session = self.register()[1]["token"]
        with server.connect(self.path) as db:
            db.execute("UPDATE users SET role='admin' WHERE email='user@example.com'")
            db.commit()
        code, body = self.call("auth/delete", {"password": "password123", "confirm": True}, token=session)
        self.assertEqual(code, 403)
        self.assertIn("管理员", body["error"])
        with server.connect(self.path) as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM users WHERE email='user@example.com'").fetchone())

    def test_privacy_page_is_public(self):
        """【R8-2】隐私政策页不需要凭据，返回中英双语 HTML。"""
        payload = b"GET /v1/privacy HTTP/1.0\r\n\r\n"

        class Connection:
            output = bytearray()
            def makefile(self, *_):
                return io.BytesIO(payload)
            def sendall(self, data):
                self.output.extend(data)

        connection = Connection()
        self.api(connection, ("127.0.0.1", 1), None)
        headers, body = bytes(connection.output).split(b"\r\n\r\n", 1)
        self.assertEqual(int(headers.split()[1]), 200)
        self.assertIn(b"text/html", headers)
        self.assertIn("隐私政策".encode(), body)
        self.assertIn(b"Privacy Policy", body)

    def test_register_validation(self):
        self.assertEqual(self.register("not-an-email")[0], 400)
        self.assertEqual(self.register("short@example.com", "123")[0], 400)
        # 超过上限：管理员账号已占 1 个，上限设为 2 → 只能再注册 1 个
        import os
        previous = os.environ.get("SIMVOICE_MAX_USERS")
        os.environ["SIMVOICE_MAX_USERS"] = "2"
        try:
            self.assertEqual(self.register("one@example.com")[0], 201)
            code, _ = self.register("two@example.com")
            self.assertEqual(code, 403)
        finally:
            if previous is None:
                os.environ.pop("SIMVOICE_MAX_USERS", None)
            else:
                os.environ["SIMVOICE_MAX_USERS"] = previous

    def test_init_never_duplicates_placeholder_owner(self):
        """管理员把占位邮箱改成自己的之后，重启/再跑 CLI 都不能多出一个 owner@simvoice.local。"""
        with server.connect(self.path) as db:
            db.execute("UPDATE users SET email='me@example.com' WHERE email='owner@simvoice.local'")
            db.commit()
        server.init(self.path)
        server.init(self.path, "another@example.com")
        with server.connect(self.path) as db:
            emails = [row["email"] for row in db.execute("SELECT email FROM users ORDER BY id")]
        self.assertEqual(emails, ["me@example.com"])


if __name__ == "__main__":
    unittest.main()
