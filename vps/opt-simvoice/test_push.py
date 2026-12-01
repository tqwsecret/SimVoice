""" APNs 推送相关的服务端测试。"""
import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock

import auth
import server
import voice_storage

LEGACY = "a" * 32
DEVICE = "e" * 32
TOKEN_A = "ab" * 32
TOKEN_B = "cd" * 32


class PushTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = self.folder.name + "/test.sqlite3"
        server.init(self.path)
        self.api = server.handler(self.path, LEGACY, DEVICE)
        auth.LOGIN_THROTTLE._state.clear()
        auth.REGISTER_THROTTLE._state.clear()

    def tearDown(self):
        self.folder.cleanup()

    def call(self, route, body=None, token=LEGACY):
        payload = json.dumps(body).encode() if body is not None else b""
        method = "POST" if body is not None else "GET"
        raw = (f"{method} /v1/{route} HTTP/1.0\r\n"
               f"Authorization: Bearer {token}\r\n"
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

    def register(self, email):
        return self.call("auth/register", {"email": email, "password": "password123"}, token="")[1]["token"]

    def tokens(self):
        with server.connect(self.path) as db:
            return sorted((row["token"], row["user_id"], row["kind"])
                          for row in db.execute("SELECT token,user_id,kind FROM push_tokens"))

    def test_register_and_unregister_token(self):
        owner = self.call("auth/me")[1]
        self.assertEqual(owner["role"], "admin")
        self.assertEqual(self.call("push/register", {"token": TOKEN_A, "name": "iPhone"})[0], 200)
        self.assertEqual(self.tokens(), [(TOKEN_A, 1, "alert")])
        self.assertEqual(self.call("push/unregister", {"token": TOKEN_A})[0], 200)
        self.assertEqual(self.tokens(), [])

    def test_voip_token_is_separate_from_alert(self):
        """【PushKit】VoIP token 与普通通知 token 并存、互不覆盖（同一台手机两个 token 不同）。"""
        self.assertEqual(self.call("push/register", {"token": TOKEN_A, "kind": "voip"})[0], 200)
        self.assertEqual(self.call("push/register", {"token": TOKEN_B})[0], 200)
        self.assertEqual(self.tokens(), [(TOKEN_A, 1, "voip"), (TOKEN_B, 1, "alert")])
        # 同一个 token 重新登记时 kind 跟着改（比如老版本先报了 alert）
        self.assertEqual(self.call("push/register", {"token": TOKEN_B, "kind": "voip"})[0], 200)
        self.assertEqual(self.tokens(), [(TOKEN_A, 1, "voip"), (TOKEN_B, 1, "voip")])
        self.assertEqual(self.call("push/register", {"token": TOKEN_A, "kind": "sms"})[0], 400)

    def test_ringing_sends_voip_push(self):
        """来电响铃时优先发 VoIP 推送（唤醒被挂起的 App），不再发普通通知（避免双份提醒）。"""
        self.call("push/register", {"token": TOKEN_A, "kind": "voip"})
        voip, alert = [], []
        with mock.patch.object(server.apns, "configured", return_value=True), \
             mock.patch.object(server.apns, "enqueue_voip", side_effect=lambda *a, **k: voip.append(a)), \
             mock.patch.object(server.apns, "enqueue", side_effect=lambda *a, **k: alert.append(a)):
            call = dict(id="call:1", number="+14165550002", state="ringing",
                        direction="incoming", source_time="2026-10-19 10:01")
            self.assertEqual(self.call("device/call", call, token=DEVICE)[0], 200)
            # 同一个事件重复报 ringing 不再刷第二条
            self.assertEqual(self.call("device/call", call, token=DEVICE)[0], 200)
        self.assertEqual(len(voip), 1)
        self.assertEqual(voip[0][0], [TOKEN_A])
        self.assertEqual(alert, [])

    def test_ringing_falls_back_to_alert_without_voip_token(self):
        """老版本 App 只登记了 alert token：仍然发普通通知，来电提醒不能丢。"""
        self.call("push/register", {"token": TOKEN_A})
        voip, alert = [], []
        with mock.patch.object(server.apns, "configured", return_value=True), \
             mock.patch.object(server.apns, "enqueue_voip", side_effect=lambda *a, **k: voip.append(a)), \
             mock.patch.object(server.apns, "enqueue", side_effect=lambda *a, **k: alert.append(a)):
            with server.connect(self.path) as db:
                db.execute("UPDATE sessions SET last_seen=0")
                db.commit()
            call = dict(id="call:2", number="+14165550003", state="ringing",
                        direction="incoming", source_time="2026-10-19 10:02")
            self.assertEqual(self.call("device/call", call, token=DEVICE)[0], 200)
        self.assertEqual(voip, [])
        self.assertEqual(len(alert), 1)
        self.assertEqual(alert[0][0], [TOKEN_A])

    def test_token_moves_to_new_account(self):
        self.call("push/register", {"token": TOKEN_A})
        session = self.register("user@example.com")
        self.call("push/register", {"token": TOKEN_A}, token=session)
        self.assertEqual(self.tokens(), [(TOKEN_A, 2, "alert")])

    def test_other_account_cannot_delete_token(self):
        self.call("push/register", {"token": TOKEN_A})
        session = self.register("user@example.com")
        self.call("push/unregister", {"token": TOKEN_A}, token=session)
        self.assertEqual(self.tokens(), [(TOKEN_A, 1, "alert")])   # 还在管理员名下

    def test_invalid_token_rejected(self):
        self.assertEqual(self.call("push/register", {"token": "not-a-token"})[0], 400)
        self.assertEqual(self.call("push/register", {"token": "A" * 64})[0], 200)  # 大小写都可

    # -------------------------------------------------- 通知开关
    def test_notify_app_off_suppresses_sms_alert(self):
        """关闭 App 通知后，短信的 APNs 请求必须是 0 次；打开时仍然推一次。"""
        self.call("push/register", {"token": TOKEN_A})
        sent = []
        with mock.patch.object(server.apns, "configured", return_value=True), \
             mock.patch.object(server.apns, "enqueue",
                               side_effect=lambda *a, **k: sent.append(a)):
            with server.connect(self.path) as db:
                db.execute("UPDATE user_preferences SET data=? WHERE owner_id=1",
                           (json.dumps(dict(server.DEFAULTS, notify_app=False)),))
                db.execute("UPDATE sessions SET last_seen=0")
                db.commit()
                server.notify_push(db, self.path, 1, "t", "b", "id")
                db.execute("UPDATE user_preferences SET data=? WHERE owner_id=1",
                           (json.dumps(server.DEFAULTS),))
                db.commit()
                server.notify_push(db, self.path, 1, "t", "b", "id")
        self.assertEqual(len(sent), 1)

    def test_notify_app_off_suppresses_incoming_sms_route(self):
        """真实收信路由：关掉通知时上报短信不触发 APNs，打开后触发一次。"""
        self.call("push/register", {"token": TOKEN_A})
        sent = []
        with mock.patch.object(server.apns, "configured", return_value=True), \
             mock.patch.object(server.apns, "enqueue",
                               side_effect=lambda *a, **k: sent.append(a)):
            with server.connect(self.path) as db:
                db.execute("UPDATE user_preferences SET data=? WHERE owner_id=1",
                           (json.dumps(dict(server.DEFAULTS, notify_app=False)),))
                db.execute("UPDATE sessions SET last_seen=0")
                db.commit()
            self.assertEqual(self.call("device/incoming",
                                       {"id": "off:1", "number": "+14165550001", "body": "x"},
                                       token=DEVICE)[0], 200)
            with server.connect(self.path) as db:
                db.execute("UPDATE user_preferences SET data=? WHERE owner_id=1",
                           (json.dumps(server.DEFAULTS),))
                db.commit()
            self.assertEqual(self.call("device/incoming",
                                       {"id": "on:1", "number": "+14165550001", "body": "y"},
                                       token=DEVICE)[0], 200)
        self.assertEqual(len(sent), 1)

    def test_call_push_ignores_notify_app_setting(self):
        """来电兜底推送不受普通通知开关影响：关掉不能导致来电收不到。"""
        self.call("push/register", {"token": TOKEN_A})
        sent = []
        with mock.patch.object(server.apns, "configured", return_value=True), \
             mock.patch.object(server.apns, "enqueue_voip", side_effect=lambda *a, **k: None), \
             mock.patch.object(server.apns, "enqueue",
                               side_effect=lambda *a, **k: sent.append(a)):
            with server.connect(self.path) as db:
                db.execute("UPDATE user_preferences SET data=? WHERE owner_id=1",
                           (json.dumps(dict(server.DEFAULTS, notify_app=False)),))
                db.execute("UPDATE sessions SET last_seen=0")
                db.commit()
            call = dict(id="call:3", number="+14165550004", state="ringing",
                        direction="incoming", source_time="2026-11-01 10:00")
            self.assertEqual(self.call("device/call", call, token=DEVICE)[0], 200)
        self.assertEqual(len(sent), 1)

    def test_policy_snapshot_exports_notify_app(self):
        with server.connect(self.path) as db:
            db.execute("UPDATE user_preferences SET data=? WHERE owner_id=1",
                       (json.dumps(dict(server.DEFAULTS, notify_app=False)),))
            db.commit()
            policy = server.policy_snapshot(db, 1)
        self.assertIs(policy["accounts"]["1"]["notify_app"], False)

    def test_push_only_when_app_is_idle(self):
        session = self.register("user@example.com")          # 新账号 = user id 2
        self.call("push/register", {"token": TOKEN_A}, token=session)
        sent = []
        with mock.patch.object(server.apns, "configured", return_value=True), \
             mock.patch.object(server.apns, "enqueue", side_effect=lambda *a, **k: sent.append(a)):
            with server.connect(self.path) as db:
                # 刚刚登录/轮询过（sessions.last_seen = 现在）→ App 活着，不推
                server.notify_push(db, self.path, 2, "t", "b", "id")
                self.assertEqual(sent, [])
                db.execute("UPDATE sessions SET last_seen=0")
                db.commit()
                server.notify_push(db, self.path, 2, "t", "b", "id")
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], [TOKEN_A])

    def test_push_skipped_without_apns_configuration(self):
        self.call("push/register", {"token": TOKEN_A})
        sent = []
        with mock.patch.object(server.apns, "enqueue", side_effect=lambda *a, **k: sent.append(a)):
            with server.connect(self.path) as db:
                db.execute("UPDATE sessions SET last_seen=0")
                db.commit()
                server.notify_push(db, self.path, 1, "t", "b", "id")
        self.assertEqual(sent, [])      # 没配 .p8 时什么都不发

    # --------------------------------------------------
    def test_register_cancel_capability(self):
        """voip token 声明 cancel_voip 才记 1；老版本（不带字段）重新注册会把能力清回 0。"""
        self.assertEqual(self.call("push/register",
                                   {"token": TOKEN_A, "kind": "voip", "cancel_voip": True})[0], 200)
        with server.connect(self.path) as db:
            row = db.execute("SELECT cancel_voip FROM push_tokens WHERE token=?", (TOKEN_A,)).fetchone()
        self.assertEqual(row[0], 1)
        self.assertEqual(self.call("push/register", {"token": TOKEN_A, "kind": "voip"})[0], 200)
        with server.connect(self.path) as db:
            row = db.execute("SELECT cancel_voip FROM push_tokens WHERE token=?", (TOKEN_A,)).fetchone()
        self.assertEqual(row[0], 0)

    def _drive_call(self, states, number="+14165550009", ident="call:cancel"):
        voip = []
        with mock.patch.object(server.apns, "configured", return_value=True), \
             mock.patch.object(server.apns, "enqueue_voip",
                               side_effect=lambda *a, **k: voip.append((a, k))):
            for state in states:
                call = dict(id=ident, number=number, state=state,
                            direction="incoming", source_time="2026-10-31 10:00")
                self.assertEqual(self.call("device/call", call, token=DEVICE)[0], 200)
        return voip

    def test_no_cancel_push_when_answered_after_ringing(self):
        """响铃后被接听：只发响铃推送，**不发** reason=ended 取消推送（即使 token 声明支持）。
        【2026-11-01 停用】取消推送不上报 CallKit，违反 iOS「每条 VoIP 推送必须上报」的硬规则，
        累积几次系统就掐断该设备的 VoIP 通道（重启不恢复），实测两台设备被限流到只能重装 App。
        取消界面交给 SIP CANCEL（腿到的设备）+ App 内 pushTimeout（腿没到的设备）。"""
        self.call("push/register", {"token": TOKEN_A, "kind": "voip", "cancel_voip": True})
        self.call("push/register", {"token": TOKEN_B, "kind": "voip"})
        voip = self._drive_call(["ringing", "answered"])
        self.assertEqual(len(voip), 1)                                      # 只有响铃，没有取消
        self.assertEqual(set(voip[0][0][0]), {TOKEN_A, TOKEN_B})            # 响铃两台都发
        self.assertNotIn("reason", voip[0][1])

    def test_no_cancel_push_when_missed_after_ringing(self):
        """响铃后未接：同样不发取消推送（收起界面靠 pushTimeout，不踩 VoIP 限流红线）。"""
        self.call("push/register", {"token": TOKEN_A, "kind": "voip", "cancel_voip": True})
        voip = self._drive_call(["ringing", "missed"])
        self.assertEqual(len(voip), 1)

    def test_call_state_lookup(self):
        """推送唤醒的手机靠 /v1/calls/state 轮询收起来电界面：能查到响铃→接听；别人的账号查不到；id 格式不对拒绝。"""
        self._drive_call(["ringing"], ident="call:state")
        event = "device:call:state"   # 设备 1 的事件 id 前缀
        self.assertEqual(self.call("calls/state?id=" + event), (200, {"state": "ringing"}))
        self._drive_call(["answered"], ident="call:state")
        self.assertEqual(self.call("calls/state?id=" + event), (200, {"state": "answered"}))
        other = self.register("other@example.com")
        self.assertEqual(self.call("calls/state?id=" + event, token=other), (200, {"state": None}))
        self.assertEqual(self.call("calls/state?id=bad%20id")[0], 400)

    def test_no_cancel_without_prior_ringing(self):
        """没见过响铃直接报终态（乱序/补报）：什么推送都不发——那台手机根本没弹过界面。"""
        self.call("push/register", {"token": TOKEN_A, "kind": "voip", "cancel_voip": True})
        voip = self._drive_call(["missed"])
        self.assertEqual(voip, [])

    def test_ringing_push_sent_only_once(self):
        """answered 之后又来 ended：全程只有 ringing 那一条推送，终态都不发。"""
        self.call("push/register", {"token": TOKEN_A, "kind": "voip", "cancel_voip": True})
        voip = self._drive_call(["ringing", "answered", "ended"])
        self.assertEqual(len(voip), 1)                                      # 只有响铃推送


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------- N1 推送身份同步
class PushPolicySyncTest(unittest.TestCase):
    """【N1 2026-11-02】推送 token 归属变更必须同步 policy.json，否则转写发送器会把
    A 的转写推到现在属于 B 的 token 上。"""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = self.folder.name + "/test.sqlite3"
        self.root = self.folder.name + "/voice"
        os.makedirs(self.root, exist_ok=True)
        server.init(self.path)
        voice_storage.init(self.root, server.DEFAULTS)
        self.api = server.handler(self.path, LEGACY, DEVICE, None, self.root)
        auth.LOGIN_THROTTLE._state.clear()
        auth.REGISTER_THROTTLE._state.clear()

    def tearDown(self):
        self.folder.cleanup()

    def call(self, route, body=None, token=LEGACY):
        payload = json.dumps(body).encode() if body is not None else b""
        method = "POST" if body is not None else "GET"
        raw = (f"{method} /v1/{route} HTTP/1.0\r\n"
               f"Authorization: Bearer {token}\r\n"
               f"Content-Length: {len(payload)}\r\n\r\n").encode() + payload

        class Connection:
            output = bytearray()
            def makefile(self, *_): return io.BytesIO(raw)
            def sendall(self, data): self.output.extend(data)

        connection = Connection()
        self.api(connection, ("127.0.0.1", 1), None)
        headers, response = bytes(connection.output).split(b"\r\n\r\n", 1)
        return int(headers.split()[1]), json.loads(response)

    def register(self, email):
        return self.call("auth/register", {"email": email, "password": "password123"}, token="")[1]["token"]

    def policy(self):
        with open(self.root + "/policy.json") as f:
            return json.load(f)

    def alert_tokens_of(self, uid):
        return (self.policy().get("push_tokens") or {}).get(str(uid), [])

    def test_token_reassignment_moves_in_policy(self):
        # TOKEN_A 先登记到管理员（1），再由账号 2 重新登记：策略里必须只出现在 2 名下。
        self.call("push/register", {"token": TOKEN_A})
        self.assertIn(TOKEN_A, self.alert_tokens_of(1))
        session = self.register("user@example.com")
        self.call("push/register", {"token": TOKEN_A}, token=session)
        self.assertNotIn(TOKEN_A, self.alert_tokens_of(1))   # 旧归属必须消失
        self.assertIn(TOKEN_A, self.alert_tokens_of(2))      # 新归属生效

    def test_unregister_removes_from_policy(self):
        self.call("push/register", {"token": TOKEN_A})
        self.assertIn(TOKEN_A, self.alert_tokens_of(1))
        self.call("push/unregister", {"token": TOKEN_A})
        self.assertNotIn(TOKEN_A, self.alert_tokens_of(1))

    def test_password_change_clears_tokens_in_policy(self):
        session = self.register("user@example.com")
        self.call("push/register", {"token": TOKEN_A}, token=session)
        self.assertIn(TOKEN_A, self.alert_tokens_of(2))
        # 改密会 revoke_user_access 删掉该账号所有 push token，策略必须同步清空。
        self.call("auth/password",
                  {"old_password": "password123", "new_password": "newpass123"},
                  token=session)
        self.assertEqual(self.alert_tokens_of(2), [])

    def test_disabled_account_flag_in_policy(self):
        # 停用后策略里 disabled=True，TG/转写发送器据此不再投递。
        session = self.register("user@example.com")
        with server.connect(self.path) as db:
            db.execute("UPDATE users SET disabled=1 WHERE id=2")
            db.commit()
        server.write_policy(self.path, self.root)
        self.assertIs(self.policy()["accounts"]["2"]["disabled"], True)

    # -------------------------------------------------- N1-A 管理员重置/改 owner 必须刷策略
    def test_admin_reset_clears_tokens_from_authoritative_policy(self):
        """【N1-A 2026-11-02】管理员 reset 后，旧推送 token 必须从 voice 库权威表与 policy.json 消失，
        否则旧手机继续收到转写通知。必须实际调用 user_admin.main，不能用手工 write_policy 代替。"""
        import user_admin
        session = self.register("user@example.com")
        self.call("push/register", {"token": TOKEN_A}, token=session)
        self.assertIn(TOKEN_A, self.alert_tokens_of(2))
        with mock.patch.dict(os.environ,
                             {"SIMVOICE_APP_DB": self.path, "SIMVOICE_VOICE_ROOT": self.root}):
            rc = user_admin.main(["user_admin.py", "reset", "user@example.com", "newpass123"])
        self.assertEqual(rc, 0)
        # 主库 token 已清
        with server.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM push_tokens WHERE user_id=2").fetchone()[0], 0)
        # voice 库权威表 token 已清
        with voice_storage.connection(self.root) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM policy_push_token WHERE owner_id=2").fetchone()[0], 0)
        # policy.json 也同步清空
        self.assertEqual(self.alert_tokens_of(2), [])

    def test_admin_owner_clears_tokens_from_authoritative_policy(self):
        """【N1-A】owner 分支同样必须刷新策略（与 reset 同一撤销后处理）。"""
        import user_admin
        self.call("push/register", {"token": TOKEN_A})
        self.assertIn(TOKEN_A, self.alert_tokens_of(1))
        with mock.patch.dict(os.environ,
                             {"SIMVOICE_APP_DB": self.path, "SIMVOICE_VOICE_ROOT": self.root}):
            rc = user_admin.main(["user_admin.py", "owner", "newowner@example.com", "newpass123"])
        self.assertEqual(rc, 0)
        with server.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM push_tokens").fetchone()[0], 0)
        with voice_storage.connection(self.root) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM policy_push_token").fetchone()[0], 0)

    # -------------------------------------------------- N1-B 策略写入失败必须失败关闭
    def test_sender_fail_closed_when_policy_status_not_ok(self):
        """【N1-B】policy_state.status != 'ok' 时，push_transcript_apns 绝不投递（失败关闭）。"""
        import tg_notify
        self.call("push/register", {"token": TOKEN_A})
        server.write_policy(self.path, self.root)
        # 手动把 status 置 dirty（模拟 write_policy 中途失败）
        with voice_storage.connection(self.root) as db:
            db.execute("UPDATE policy_state SET value='dirty' WHERE key='status'")
            db.commit()
        ident = voice_storage.start(self.root, "+10000000001", "inbound", "automatic")
        with mock.patch.object(tg_notify.apns, "enqueue") as enqueue:
            tg_notify.push_transcript_apns(self.root, 1, ident)
        enqueue.assert_not_called()
        # 恢复 ok 后才发
        with voice_storage.connection(self.root) as db:
            db.execute("UPDATE policy_state SET value='ok' WHERE key='status'")
            db.commit()
        with mock.patch.object(tg_notify.apns, "enqueue") as enqueue:
            tg_notify.push_transcript_apns(self.root, 1, ident)
        self.assertEqual(enqueue.call_count, 1)

    def test_write_policy_failure_leaves_dirty_and_no_send(self):
        """【N1-B】write_policy 阶段二失败时：status 停在 dirty，发送器失败关闭，恢复后只发正确归属。

        模拟：阶段二的 executemany 抛错。阶段一已把 status 置 dirty 并单独提交，
        所以即使阶段二崩溃，发送器也不会按陈旧归属发送。"""
        import contextlib
        from pathlib import Path
        import tg_notify
        # A 登记 token，write_policy 成功
        self.call("push/register", {"token": TOKEN_A})
        server.write_policy(self.path, self.root)
        with voice_storage.connection(self.root) as db:
            self.assertEqual(db.execute("SELECT value FROM policy_state WHERE key='status'").fetchone()[0], "ok")
        # 把 token 转给 B（主库已提交）
        session = self.register("user@example.com")
        self.call("push/register", {"token": TOKEN_A}, token=session)
        # 阶段二写入失败：用代理连接让 executemany 抛错（execute/commit 仍走真实连接）。
        @contextlib.contextmanager
        def failing_conn(root):
            real = sqlite3.connect(str(Path(root)/'voice.sqlite3'), timeout=10)
            real.row_factory = sqlite3.Row
            class Proxy:
                def __init__(s, r): object.__setattr__(s, '_r', r)
                def __getattr__(s, n): return getattr(s._r, n)
                def executemany(s, *a, **k): raise sqlite3.OperationalError("disk full")
            proxy = Proxy(real)
            try:
                with real:
                    yield proxy
            finally:
                real.close()
        with mock.patch.object(voice_storage, "connection", failing_conn):
            with self.assertRaises(sqlite3.OperationalError):
                server.write_policy(self.path, self.root)
        # status 停在 dirty
        with voice_storage.connection(self.root) as db:
            self.assertEqual(db.execute("SELECT value FROM policy_state WHERE key='status'").fetchone()[0], "dirty")
        # 发送器失败关闭：A、B 都不发
        ident = voice_storage.start(self.root, "+10000000001", "inbound", "automatic")
        with mock.patch.object(tg_notify.apns, "enqueue") as enqueue:
            tg_notify.push_transcript_apns(self.root, 1, ident)
            tg_notify.push_transcript_apns(self.root, 2, ident)
        enqueue.assert_not_called()
        # 恢复：write_policy 成功，token 只属 B，status=ok
        server.write_policy(self.path, self.root)
        with voice_storage.connection(self.root) as db:
            self.assertEqual(db.execute("SELECT value FROM policy_state WHERE key='status'").fetchone()[0], "ok")
            b_tokens = [r[0] for r in db.execute("SELECT token FROM policy_push_token WHERE owner_id=2")]
            a_tokens = [r[0] for r in db.execute("SELECT token FROM policy_push_token WHERE owner_id=1")]
        self.assertIn(TOKEN_A, b_tokens)
        self.assertNotIn(TOKEN_A, a_tokens)
        # 恢复后只发 B
        with mock.patch.object(tg_notify.apns, "enqueue") as enqueue:
            tg_notify.push_transcript_apns(self.root, 2, ident)
            tg_notify.push_transcript_apns(self.root, 1, ident)
        self.assertEqual(enqueue.call_count, 1)
        self.assertEqual(enqueue.call_args.args[0], [TOKEN_A])

    def test_push_register_returns_500_when_policy_sync_fails(self):
        """【N1-B】push/register 主库已提交但 write_policy 失败时，API 必须返回 500（不是 200），
        且 status=dirty 让发送器失败关闭；主库 token 归属已是新值，重试 write_policy 即可恢复。"""
        import contextlib
        from pathlib import Path
        session = self.register("user@example.com")
        @contextlib.contextmanager
        def failing_conn(root):
            real = sqlite3.connect(str(Path(root)/'voice.sqlite3'), timeout=10)
            real.row_factory = sqlite3.Row
            class Proxy:
                def __init__(s, r): object.__setattr__(s, '_r', r)
                def __getattr__(s, n): return getattr(s._r, n)
                def executemany(s, *a, **k): raise sqlite3.OperationalError("disk full")
            proxy = Proxy(real)
            try:
                with real:
                    yield proxy
            finally:
                real.close()
        with mock.patch.object(voice_storage, "connection", failing_conn):
            code, _ = self.call("push/register", {"token": TOKEN_A}, token=session)
        # 非 200：失败可见
        self.assertEqual(code, 500)
        # 主库 token 已提交（归属 B）
        with server.connect(self.path) as db:
            row = db.execute("SELECT user_id FROM push_tokens WHERE token=?", (TOKEN_A,)).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["user_id"], 2)
        # voice 库 status=dirty
        with voice_storage.connection(self.root) as db:
            self.assertEqual(db.execute("SELECT value FROM policy_state WHERE key='status'").fetchone()[0], "dirty")
        # 重试 write_policy 恢复：status=ok，token 属 B
        server.write_policy(self.path, self.root)
        with voice_storage.connection(self.root) as db:
            self.assertEqual(db.execute("SELECT value FROM policy_state WHERE key='status'").fetchone()[0], "ok")
            b_tokens = [r[0] for r in db.execute("SELECT token FROM policy_push_token WHERE owner_id=2")]
        self.assertIn(TOKEN_A, b_tokens)

    def test_old_snapshot_late_write_cannot_regress(self):
        """【N1/C1】真实双线程 + Event 屏障：旧写者读到旧快照后暂停，另一端完成切号，
        再让旧写者最后落盘。副本归属不得倒退，旧账户零推送。"""
        import tg_notify
        session = self.register("user@example.com")     # A
        other = self.register("other@example.com")      # B
        self.assertEqual(self.call("push/register", {"token": TOKEN_A}, token=session)[0], 200)
        with server.connect(self.path) as db:
            a_id = db.execute("SELECT id FROM users WHERE email='user@example.com'").fetchone()[0]
            b_id = db.execute("SELECT id FROM users WHERE email='other@example.com'").fetchone()[0]
        with voice_storage.connection(self.root) as db:
            version_before = int(db.execute(
                "SELECT value FROM policy_state WHERE key='version'").fetchone()[0])
        original = server.policy_snapshot
        read = threading.Event()
        release = threading.Event()
        errors = []

        def snapshot(db, admin_id=1):
            data = original(db, admin_id)
            if threading.current_thread().name == "old-writer":
                read.set()
                if not release.wait(10):
                    raise RuntimeError("barrier timeout")
            return data

        def old_writer():
            try:
                server.write_policy(self.path, self.root, 1)
            except Exception as error:
                errors.append(repr(error))

        with mock.patch.object(server, "policy_snapshot", side_effect=snapshot):
            worker = threading.Thread(target=old_writer, name="old-writer")
            worker.start()
            self.assertTrue(read.wait(5), "旧写者没有到达屏障")
            try:
                # 正式 API 路径：主库切号提交 + 策略缓存刷新完成
                code, _ = self.call("push/register", {"token": TOKEN_A}, token=other)
            finally:
                release.set()
                worker.join(10)
        self.assertEqual(code, 200)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        # 最终：主库与副本都归 B，没有任何旧快照回写
        with server.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT user_id FROM push_tokens WHERE token=?",
                                        (TOKEN_A,)).fetchone()[0], b_id)
        with voice_storage.connection(self.root) as db:
            self.assertEqual(db.execute("SELECT owner_id FROM policy_push_token WHERE token=?",
                                        (TOKEN_A,)).fetchone()[0], b_id)
            self.assertEqual(db.execute("SELECT value FROM policy_state WHERE key='status'").fetchone()[0], "ok")
            self.assertGreaterEqual(int(db.execute(
                "SELECT value FROM policy_state WHERE key='version'").fetchone()[0]), version_before)
        # 旧账户零推送；新账户按主库归属收到
        ident = voice_storage.start(self.root, "+10000000001", "inbound", "automatic")
        with mock.patch.object(tg_notify.apns, "enqueue") as enqueue:
            tg_notify.push_transcript_apns(self.root, a_id, ident)
        enqueue.assert_not_called()
        with mock.patch.object(tg_notify.apns, "enqueue") as enqueue:
            tg_notify.push_transcript_apns(self.root, b_id, ident)
        self.assertEqual(enqueue.call_count, 1)
        self.assertEqual(enqueue.call_args.args[0], [TOKEN_A])

    def test_policy_sync_connection_failure_never_sends_old_owner(self):
        """【N1/C2】主库切号已提交、voice 库在阶段一就不可达（连 dirty 都写不进）：
        API 500 只是失败可见；真正的失败关闭靠发送前的主库复核。
        故障期间与补偿恢复后都不得按旧归属发送。"""
        import contextlib
        import tg_notify
        session = self.register("user@example.com")     # A
        other = self.register("other@example.com")      # B
        self.assertEqual(self.call("push/register", {"token": TOKEN_A}, token=session)[0], 200)
        with server.connect(self.path) as db:
            a_id = db.execute("SELECT id FROM users WHERE email='user@example.com'").fetchone()[0]
            b_id = db.execute("SELECT id FROM users WHERE email='other@example.com'").fetchone()[0]

        @contextlib.contextmanager
        def unavailable(root):
            raise sqlite3.OperationalError("simulated voice database unavailable")
            yield

        with mock.patch.object(voice_storage, "connection", unavailable):
            code, _ = self.call("push/register", {"token": TOKEN_A}, token=other)
        self.assertEqual(code, 500)     # 失败可见
        # 主库已提交到 B；副本仍是旧归属 A 且 status=ok（dirty 根本没写进去）
        with server.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT user_id FROM push_tokens WHERE token=?",
                                        (TOKEN_A,)).fetchone()[0], b_id)
        with voice_storage.connection(self.root) as db:
            self.assertEqual(db.execute("SELECT owner_id FROM policy_push_token WHERE token=?",
                                        (TOKEN_A,)).fetchone()[0], a_id)
            self.assertEqual(db.execute("SELECT value FROM policy_state WHERE key='status'").fetchone()[0], "ok")
        # 故障期间：副本陈旧，但发送器每次都以主库复核 → 旧账户零推送
        ident = voice_storage.start(self.root, "+10000000002", "inbound", "automatic")
        with mock.patch.object(tg_notify.apns, "enqueue") as enqueue:
            tg_notify.push_transcript_apns(self.root, a_id, ident)
        enqueue.assert_not_called()
        # 补偿恢复：下一次 write_policy（或服务重启）把缓存刷新到最新
        server.write_policy(self.path, self.root)
        with voice_storage.connection(self.root) as db:
            self.assertEqual(db.execute("SELECT value FROM policy_state WHERE key='status'").fetchone()[0], "ok")
            self.assertEqual(db.execute("SELECT owner_id FROM policy_push_token WHERE token=?",
                                        (TOKEN_A,)).fetchone()[0], b_id)
        with mock.patch.object(tg_notify.apns, "enqueue") as enqueue:
            tg_notify.push_transcript_apns(self.root, a_id, ident)
            tg_notify.push_transcript_apns(self.root, b_id, ident)
        self.assertEqual(enqueue.call_count, 1)
        self.assertEqual(enqueue.call_args.args[0], [TOKEN_A])

    def test_token_switch_after_task_selected_is_rechecked_at_send(self):
        """【N1/C2】发送器已拿到任务（owner=A）后发生切号：发送前复核拒绝旧归属，
        并用最新策略把同一条转写投给合法的新账户。"""
        import tg_notify
        session = self.register("user@example.com")
        other = self.register("other@example.com")
        self.assertEqual(self.call("push/register", {"token": TOKEN_A}, token=session)[0], 200)
        with server.connect(self.path) as db:
            a_id = db.execute("SELECT id FROM users WHERE email='user@example.com'").fetchone()[0]
            b_id = db.execute("SELECT id FROM users WHERE email='other@example.com'").fetchone()[0]
        # 任务已由 A 领取（ident 与 owner=A 的组合），随后 token 转给 B。
        ident = voice_storage.start(self.root, "+10000000003", "inbound", "automatic")
        self.assertEqual(self.call("push/register", {"token": TOKEN_A}, token=other)[0], 200)
        with mock.patch.object(tg_notify.apns, "enqueue") as enqueue:
            tg_notify.push_transcript_apns(self.root, a_id, ident)
        enqueue.assert_not_called()      # 授权复核拒绝旧归属
        with mock.patch.object(tg_notify.apns, "enqueue") as enqueue:
            tg_notify.push_transcript_apns(self.root, b_id, ident)
        self.assertEqual(enqueue.call_count, 1)
        self.assertEqual(enqueue.call_args.args[0], [TOKEN_A])

    def test_policy_json_write_failure_is_best_effort(self):
        """【N1】policy.json 原子替换失败只影响非推送消费者：API 仍成功、voice 缓存照常更新，
        发送器按主库复核推给新归属；文件停留在旧的一份也不会导致发错人。"""
        import tg_notify
        session = self.register("user@example.com")     # A
        other = self.register("other@example.com")      # B
        self.assertEqual(self.call("push/register", {"token": TOKEN_A}, token=session)[0], 200)
        self.assertIn(TOKEN_A, self.alert_tokens_of(2))
        with mock.patch.object(server.os, "replace", side_effect=OSError("read-only file system")):
            code, _ = self.call("push/register", {"token": TOKEN_A}, token=other)
        self.assertEqual(code, 200)     # 文件写失败不影响主流程
        self.assertIn(TOKEN_A, self.alert_tokens_of(2))     # policy.json 仍是旧快照
        with voice_storage.connection(self.root) as db:
            self.assertEqual(db.execute("SELECT value FROM policy_state WHERE key='status'").fetchone()[0], "ok")
            self.assertEqual(db.execute("SELECT owner_id FROM policy_push_token WHERE token=?",
                                        (TOKEN_A,)).fetchone()[0], 3)
        ident = voice_storage.start(self.root, "+10000000005", "inbound", "automatic")
        with mock.patch.object(tg_notify.apns, "enqueue") as enqueue:
            tg_notify.push_transcript_apns(self.root, 2, ident)
        enqueue.assert_not_called()
        with mock.patch.object(tg_notify.apns, "enqueue") as enqueue:
            tg_notify.push_transcript_apns(self.root, 3, ident)
        self.assertEqual(enqueue.call_count, 1)
        self.assertEqual(enqueue.call_args.args[0], [TOKEN_A])

    def test_sender_rechecks_disable_and_unbind_in_main_db(self):
        """【N1/C2】停用与 token 解绑也以主库为准：即使缓存还没刷新，发送前复核也会拒绝。"""
        import tg_notify
        session = self.register("user@example.com")
        self.assertEqual(self.call("push/register", {"token": TOKEN_A}, token=session)[0], 200)
        server.write_policy(self.path, self.root)
        ident = voice_storage.start(self.root, "+10000000004", "inbound", "automatic")
        # 模拟管理员 CLI 已提交、副本尚未刷新时的窗口
        with server.connect(self.path) as db:
            db.execute("UPDATE users SET disabled=1 WHERE id=2")
            db.commit()
        with mock.patch.object(tg_notify.apns, "enqueue") as enqueue:
            tg_notify.push_transcript_apns(self.root, 2, ident)
        enqueue.assert_not_called()
        with server.connect(self.path) as db:
            db.execute("UPDATE users SET disabled=0 WHERE id=2")
            db.execute("DELETE FROM push_tokens WHERE user_id=2")
            db.commit()
        with mock.patch.object(tg_notify.apns, "enqueue") as enqueue:
            tg_notify.push_transcript_apns(self.root, 2, ident)
        enqueue.assert_not_called()

