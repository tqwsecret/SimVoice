"""多租户数据隔离测试：账号 A 看不到/动不了账号 B 的设备、短信、通话、录音、通讯录。"""
import io
import json
import hashlib
import tempfile
import time
import unittest
from unittest import mock
import wave
from pathlib import Path

import auth
import server
import transcription as jobs
import voice_storage

LEGACY = "a" * 32
DEVICE_LEGACY = "d" * 32


class IsolationTest(unittest.TestCase):
    def setUp(self):
        server._claim_failures.clear()  # 认领失败计数是进程级的，每个用例从零开始
        self.folder = tempfile.TemporaryDirectory()
        self.path = self.folder.name + "/test.sqlite3"
        self.root = Path(self.folder.name) / "voice"
        server.init(self.path)
        voice_storage.init(self.root, server.DEFAULTS)
        self.api = server.handler(self.path, LEGACY, DEVICE_LEGACY, voice_root=str(self.root))
        auth.REGISTER_THROTTLE._state.clear()
        code, body = self.call("auth/register", {"email": "user2@example.com", "password": "password123"}, token="")
        self.assertEqual(code, 201)
        self.user2 = body["token"]
        code, device = self.call("devices", {"name": "SIM-U2", "capabilities": ["sms", "voice", "recording"]}, token=self.user2)
        self.assertEqual(code, 201)
        self.device2_id = device["id"]
        self.device2_token = device["token"]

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

    def call_bytes(self, route, token=LEGACY):
        raw = (f"GET /v1/{route} HTTP/1.0\r\n"
               f"Authorization: Bearer {token}\r\n"
               f"Content-Length: 0\r\n\r\n").encode()

        class Connection:
            output = bytearray()
            def makefile(self, *_):
                return io.BytesIO(raw)
            def sendall(self, data):
                self.output.extend(data)

        connection = Connection()
        self.api(connection, ("127.0.0.1", 1), None)
        headers, response = bytes(connection.output).split(b"\r\n\r\n", 1)
        return int(headers.split()[1]), response

    def write_wav(self, ident):
        with wave.open(str(voice_storage.path(self.root, ident)), "wb") as f:
            f.setnchannels(1); f.setsampwidth(2); f.setframerate(8000); f.writeframes(b"\0\0" * 8000)

    def test_device_messages_and_status_are_isolated(self):
        code, poll = self.call("device/poll", {"ready": True}, token=self.device2_token)
        self.assertEqual(code, 200)
        self.assertEqual(poll["device_id"], self.device2_id)
        self.assertEqual(self.call("device/incoming", {"id": "u2:1", "number": "+15551234567", "body": "hello"}, token=self.device2_token)[0], 200)

        # 账号 2 只看得到自己的短信；管理员能看到所有账户的短信
        code, items = self.call("messages", token=self.user2)
        self.assertEqual(code, 200)
        self.assertEqual(len(items), 1)
        self.assertEqual(len(self.call("messages")[1]), 1)
        # 管理员可以用账号 2 的卡发短信（2026-12-02 起）；短信记在机主（账号 2）名下，设备才领得到
        code, body = self.call("messages", {"id": "11111111-1111-4111-8111-111111111111", "number": "+15551234567",
                                            "body": "x", "device_id": self.device2_id})
        self.assertEqual(code, 201)
        with server.connect(self.path) as db:
            uid = db.execute("SELECT id FROM users WHERE email='user2@example.com'").fetchone()[0]
            self.assertEqual(db.execute("SELECT owner_id FROM messages WHERE id='11111111-1111-4111-8111-111111111111'")
                             .fetchone()[0], uid)
        # 同一请求编号重发：幂等返回原记录，不报错、不重复
        self.assertEqual(self.call("messages", {"id": "11111111-1111-4111-8111-111111111111", "number": "+15551234567",
                                                "body": "x", "device_id": self.device2_id})[0], 200)

        # 设备列表：账号 2 只看到自己的；管理员能看到全部设备（只读，短信仍看不到，见上）
        self.assertEqual({d["id"] for d in self.call("devices")[1]["items"]}, {1, self.device2_id})
        self.assertEqual({d["id"] for d in self.call("devices", token=self.user2)[1]["items"]}, {self.device2_id})

        # 账号 2 在线；管理员设备 1 没心跳 → 离线
        self.assertTrue(self.call("status", token=self.user2)[1]["device_connected"])
        self.assertFalse(self.call("status")[1]["device_connected"])

        # 普通账号用别人的设备发短信必须失败
        self.assertEqual(self.call("messages", {"id": "00000000-0000-0000-0000-000000000001",
                                               "number": "+15551234567", "body": "x",
                                               "device_id": 1}, token=self.user2)[0], 400)
        # 用自己的设备发可以
        self.assertEqual(self.call("messages", {"id": "00000000-0000-0000-0000-000000000002",
                                               "number": "+15551234567", "body": "x",
                                               "device_id": self.device2_id}, token=self.user2)[0], 201)
        self.assertEqual(len(self.call("messages", token=self.user2)[1]), 3)   # 收到 1 + 管理员代发 1 + 自己发 1
        self.assertEqual(len(self.call("messages")[1]), 3)   # 管理员能看到所有账户的短信

    def test_poll_never_claims_message_after_owner_change(self):
        """【安全 2026-11-02 E2】queued 消息的 owner 与设备当前归属不一致时，设备领不到它；
        归属还原后正常领取（过滤不误伤合法任务）。"""
        code, _ = self.call("messages", {"id": "00000000-0000-0000-0000-0000000000e2",
                                         "number": "+15551234567", "body": "x",
                                         "device_id": self.device2_id}, token=self.user2)
        self.assertEqual(code, 201)
        with server.connect(self.path) as db:
            user2_id = db.execute("SELECT id FROM users WHERE email='user2@example.com'").fetchone()["id"]
        # ① 领取前设备被解绑（归属清空）：消息留在队列，绝不发给设备
        with server.connect(self.path) as db:
            db.execute("UPDATE device SET owner_id=NULL, claimed=0 WHERE id=?", (self.device2_id,))
            db.commit()
        code, poll = self.call("device/poll", {"ready": True}, token=self.device2_token)
        self.assertEqual(code, 200)
        self.assertIsNone(poll["command"])
        # ② 转让给另一个账户同样领不到
        code, _ = self.call("auth/register", {"email": "user3@example.com", "password": "password123"}, token="")
        self.assertEqual(code, 201)
        with server.connect(self.path) as db:
            other_id = db.execute("SELECT id FROM users WHERE email='user3@example.com'").fetchone()["id"]
            db.execute("UPDATE device SET owner_id=?, claimed=1 WHERE id=?", (other_id, self.device2_id))
            db.commit()
        code, poll = self.call("device/poll", {"ready": True}, token=self.device2_token)
        self.assertEqual(code, 200)
        self.assertIsNone(poll["command"])
        with server.connect(self.path) as db:
            row = db.execute("SELECT status FROM messages WHERE id='00000000-0000-0000-0000-0000000000e2'").fetchone()
            self.assertEqual(row["status"], "queued")   # 没人领走，等设备归属明了/过期清理
        # ③ 归属还原后正常领取
        with server.connect(self.path) as db:
            db.execute("UPDATE device SET owner_id=? WHERE id=?", (user2_id, self.device2_id))
            db.commit()
        code, poll = self.call("device/poll", {"ready": True}, token=self.device2_token)
        self.assertEqual(code, 200)
        self.assertIsNotNone(poll["command"])

    def test_poll_never_claims_message_for_disabled_account(self):
        """【N2 2026-11-02】账户停用后，其名下设备不再领取任何 queued 任务；
        停用时已排队的任务被标为 expired，重新启用后也不会自动补发。"""
        code, _ = self.call("messages", {"id": "00000000-0000-0000-0000-0000000000a2",
                                         "number": "+15551234568", "body": "y",
                                         "device_id": self.device2_id}, token=self.user2)
        self.assertEqual(code, 201)
        with server.connect(self.path) as db:
            user2_id = db.execute("SELECT id FROM users WHERE email='user2@example.com'").fetchone()["id"]
            # 停用账户（模拟 user_admin disable：标记 + 撤销 + 取消在途任务）
            db.execute("UPDATE users SET disabled=1 WHERE id=?", (user2_id,))
            server.cancel_account_queued_tasks(db, user2_id)
            db.commit()
        # 停用期间设备轮询领不到任务
        code, poll = self.call("device/poll", {"ready": True}, token=self.device2_token)
        self.assertEqual(code, 200)
        self.assertIsNone(poll["command"])
        with server.connect(self.path) as db:
            row = db.execute("SELECT status FROM messages WHERE id='00000000-0000-0000-0000-0000000000a2'").fetchone()
            self.assertEqual(row["status"], "expired")   # 停用即取消，不留在可领取队列
        # 重新启用不会自动补发旧命令
        with server.connect(self.path) as db:
            db.execute("UPDATE users SET disabled=0 WHERE id=?", (user2_id,))
            db.commit()
        code, poll = self.call("device/poll", {"ready": True}, token=self.device2_token)
        self.assertEqual(code, 200)
        self.assertIsNone(poll["command"])

    def test_cross_account_device_actions_and_contacts(self):
        # 账号 2 不能读/改设备 1 的设置
        self.assertEqual(self.call("devices/1/settings", token=self.user2)[0], 404)
        self.assertEqual(self.call("devices/1", {"name": "hacked"}, token=self.user2)[0], 404)
        # 自己的设备可以
        self.assertEqual(self.call(f"devices/{self.device2_id}", {"name": "我的SIM"}, token=self.user2)[0], 200)
        self.assertEqual(self.call(f"devices/{self.device2_id}/settings", {"answer_mode": "off"}, token=self.user2)[0], 200)

        # 通讯录隔离：同一个号码两个账号各自备注
        self.assertEqual(self.call("contacts", {"number": "+15550001111", "name": "账号2"}, token=self.user2)[0], 200)
        self.assertEqual(self.call("contacts", {"number": "+15550001111", "name": "管理员"})[0], 200)
        user2_contacts = self.call("contacts", token=self.user2)[1]["items"]
        owner_contacts = self.call("contacts")[1]["items"]
        self.assertEqual(user2_contacts[0]["name"], "账号2")
        self.assertEqual(owner_contacts[0]["name"], "管理员")

        # 账号 2 不能认领管理员的设备（IMEI 已登记在设备 1 名下）
        with server.connect(self.path) as db:
            db.execute("UPDATE device SET imei='123456789012345', own='+15550002222', seen=? WHERE id=1", (time.time(),))
            db.commit()
        self.assertEqual(self.call("devices/claim", {"imei": "123456789012345", "number": "+15550002222"},
                                   token=self.user2)[0], 404)

    def test_calls_and_recordings_are_isolated(self):
        self.assertEqual(self.call("device/poll", {"ready": True}, token=self.device2_token)[0], 200)
        self.assertEqual(self.call("device/call", {"id": "u2:call:1", "number": "+15551234567",
                                                  "state": "ringing"}, token=self.device2_token)[0], 200)
        self.assertEqual(len(self.call("calls?after=0", token=self.user2)[1]["items"]), 1)
        self.assertEqual(len(self.call("calls?after=0")[1]["items"]), 0)

        ident = voice_storage.start(self.root, "+15551234567", "inbound", "automatic", device_id=self.device2_id)
        self.write_wav(ident)
        voice_storage.finish(self.root, ident)
        self.assertEqual(len(self.call("recordings", token=self.user2)[1]), 1)
        self.assertEqual(len(self.call("recordings")[1]), 0)
        # 账号 2 能听自己的录音；管理员听别人的必须 404
        self.assertEqual(self.call_bytes(f"recordings/{ident}/audio", token=self.user2)[0], 200)
        self.assertEqual(self.call_bytes(f"recordings/{ident}/audio")[0], 404)
        self.assertEqual(self.call(f"recordings/{ident}/delete", {}, token=self.user2)[0], 200)


    def test_voice_credentials_are_per_account(self):
        """【F1】管理员拿 1003；普通账号各拿一个独立端点；没有带语音设备的账号直接 403。

        【安全 2026-11-02】静态段（1201~1220）已退役：即使安装 secrets 里有 1201，
        新账号也只领 1221 起的动态端点 + 现场生成的独立密码（绝不等于安装 secrets）。
        """
        import os
        credentials = dict(host="voip.example.test", port=5080, username="1003", password="s" * 48)
        os.environ["SIMVOICE_SIP_1201"] = "p" * 32
        api = server.handler(self.path, LEGACY, DEVICE_LEGACY, credentials, str(self.root))
        self.api = api
        try:
            self.assertEqual(self.call("voice/account")[0], 200)
            self.assertEqual(self.call("voice/account")[1]["username"], "1003")

            code, body = self.call("voice/account", token=self.user2)
            self.assertEqual(code, 200)
            self.assertEqual(body["username"], "1221")
            self.assertNotEqual(body["password"], "p" * 32)
            self.assertGreaterEqual(len(body["password"]), 32)

            # 再登一个账号，名下一台设备都没有 → 不再能白拿共享凭据
            code, third = self.call("auth/register",
                                    {"email": "user3@example.com", "password": "password123"}, token="")
            self.assertEqual(code, 201)
            code, body = self.call("voice/account", token=third["token"])
            self.assertEqual(code, 403)
            self.assertNotIn("password", body)
        finally:
            os.environ.pop("SIMVOICE_SIP_1201", None)

    def test_freed_static_endpoint_is_never_reassigned(self):
        """【安全 2026-11-02】A 改密腾空的静态端点（密码=安装 secrets）绝不能再发给 B。"""
        credentials = dict(host="voip.example.test", port=5080, username="1003", password="s" * 48)
        self.api = server.handler(self.path, LEGACY, DEVICE_LEGACY, credentials, str(self.root))
        # A 原先持有静态端点 1205，密码就是安装 secrets 里那个（服务端改不了）。
        with server.connect(self.path) as db:
            owner2 = db.execute("SELECT owner_id FROM device WHERE id=?", (self.device2_id,)).fetchone()[0]
            db.execute("INSERT INTO user_sip(owner_id,endpoint,password,created_at) VALUES(?,?,?,'now')",
                       (owner2, "1205", "install-secret"))
            db.commit()
        # A 改密：revoke 把 A 迁到动态端点，1205 随即腾空。
        code, _ = self.call("auth/password", {"old_password": "password123",
                                              "new_password": "newpassword1"}, token=self.user2)
        self.assertEqual(code, 200)
        # B 注册、带上语音设备，领通话凭据。
        code, user3 = self.call("auth/register",
                                {"email": "user3@example.com", "password": "password123"}, token="")
        self.assertEqual(code, 201)
        code, _ = self.call("devices", {"name": "SIM-U3", "capabilities": ["voice"]}, token=user3["token"])
        self.assertEqual(code, 201)
        code, body = self.call("voice/account", token=user3["token"])
        self.assertEqual(code, 200)
        # B 绝不能拿到 A 的旧端点，更不能拿到那个安装 secrets 密码。
        self.assertNotEqual(body["username"], "1205")
        self.assertNotIn(body["username"], server.STATIC_APP_ENDPOINTS)
        self.assertNotEqual(body["password"], "install-secret")

    def test_retention_follows_recording_owner(self):
        """【F2】账号设「永久保留」后，清理任务不能再删它的录音。"""
        with server.connect(self.path) as db:
            owner2 = db.execute("SELECT owner_id FROM device WHERE id=?", (self.device2_id,)).fetchone()[0]
            db.execute("INSERT INTO user_preferences(owner_id,data) VALUES(?,?)",
                       (owner2, json.dumps({"retention_days": 0, "transcribe": True})))
            db.commit()
        (self.root / voice_storage.POLICY_NAME).write_text(json.dumps({
            "version": 1, "admin": 1,
            "accounts": {str(owner2): {"retention_days": 0}},
            "devices": {"1": 1, str(self.device2_id): owner2},
            "endpoints": {"1003": {"owner": 1}},
        }))
        old = voice_storage.start(self.root, "+15551234567", "inbound", "automatic", device_id=self.device2_id)
        self.write_wav(old); voice_storage.finish(self.root, old)
        second = voice_storage.start(self.root, "+15551234567", "inbound", "automatic", device_id=1)
        self.write_wav(second); voice_storage.finish(self.root, second)
        with voice_storage.connection(self.root) as db:
            db.execute("UPDATE recordings SET created_at=?", (time.time() - 40 * 86400,))
        self.assertEqual(voice_storage.cleanup(self.root), 1)
        self.assertTrue(voice_storage.path(self.root, old).exists())       # 账号 2：永久保留
        self.assertFalse(voice_storage.path(self.root, second).exists())  # 管理员：默认 30 天

    def test_shared_key_device_can_be_claimed_by_normal_account(self):
        """【F5】共享密钥发现的新设备是无主的，普通账号拿正确 IMEI + 手机号 + 认领码就能认领。
        【认领码 2026-10-30】未认领设备必须先心跳上报 claim_code_hash 拿到码。"""
        imei, number = "123456789012999", "+15550003333"
        with server.connect(self.path) as db:
            db.execute("UPDATE device SET seen=? WHERE id=1", (time.time(),))   # 设备 1 不再是占位行
            db.commit()
        code, body = self.call("device/poll", {"imei": imei, "own": number, "ready": True},
                               token=DEVICE_LEGACY)
        self.assertEqual(code, 200)
        new_id = body["device_id"]
        self.assertNotEqual(new_id, 1)
        with server.connect(self.path) as db:
            self.assertIsNone(db.execute("SELECT owner_id FROM device WHERE id=?", (new_id,)).fetchone()[0])
        # 心跳上报 claim_code_hash → 服务端发码
        self.call("device/poll", {"imei": imei, "own": number, "ready": True,
                                  "claim_code_hash": hashlib.sha256(b"123456").hexdigest()},
                  token=DEVICE_LEGACY)
        with server.connect(self.path) as db:
            code_row = db.execute("SELECT claim_code FROM device WHERE id=?", (new_id,)).fetchone()
        claim_code = code_row[0]
        self.assertIsNotNone(claim_code)
        # 缺少认领码 → 400
        self.assertEqual(self.call("devices/claim", {"imei": imei, "number": number}, token=self.user2)[0], 400)
        # 正确认领码 → 200
        code, claimed = self.call("devices/claim", {"imei": imei, "number": number, "code": claim_code}, token=self.user2)
        self.assertEqual(code, 200)
        self.assertEqual(claimed["id"], new_id)
        self.assertIn(new_id, {d["id"] for d in self.call("devices", token=self.user2)[1]["items"]})


    def test_shared_key_cannot_impersonate_dedicated_device(self):
        """【F1】共享设备密钥 + 别人的 IMEI：不能领别人的待发短信。"""
        imei = "123456789012345"
        with server.connect(self.path) as db:
            owner2 = db.execute("SELECT owner_id FROM device WHERE id=?", (self.device2_id,)).fetchone()[0]
            db.execute("UPDATE device SET imei=? WHERE id=?", (imei, self.device2_id))
            db.execute("INSERT INTO messages(id,number,body,direction,status,created_at,device_id,owner_id) "
                       "VALUES(?,?,?,?,?,?,?,?)",
                       ("audit-m1", "+15551234567", "AUDIT_PRIVATE_USER2", "outbound", "queued",
                        "2026-10-30T00:00:00Z", self.device2_id, owner2))
            db.commit()
        code, body = self.call("device/poll", {"imei": imei, "ready": True}, token=DEVICE_LEGACY)
        self.assertEqual(code, 403)
        self.assertNotIn("command", body)

    def test_shared_key_cannot_poll_bound_device(self):
        """ 共享密钥 + 已绑定 device_key 的已认领设备：不带/带错 key 一律 403；
        真机带对 key 照常领任务。这就是审计复现路径的转正。"""
        imei, number, key = "123456789012888", "+15550004444", "1" * 64
        with server.connect(self.path) as db:
            db.execute("UPDATE device SET seen=? WHERE id=1", (time.time(),))   # 设备 1 不再是占位行
            db.commit()
        # 新固件首次登记：device_key 随首次心跳绑定到新建行
        code, body = self.call("device/poll", {"imei": imei, "own": number, "ready": True,
                                               "device_key": key}, token=DEVICE_LEGACY)
        self.assertEqual(code, 200)
        new_id = body["device_id"]
        self.assertNotEqual(new_id, 1)
        # 走完真实认领流程（claim code 也只能由带对 key 的真机拿到）
        self.call("device/poll", {"imei": imei, "ready": True, "device_key": key,
                                  "claim_code_hash": hashlib.sha256(b"123456").hexdigest()},
                  token=DEVICE_LEGACY)
        with server.connect(self.path) as db:
            claim_code = db.execute("SELECT claim_code FROM device WHERE id=?", (new_id,)).fetchone()[0]
        self.assertEqual(self.call("devices/claim", {"imei": imei, "number": number, "code": claim_code},
                                   token=self.user2)[0], 200)
        # 机主给这台设备排一条短信任务
        msg = {"id": "00000000-0000-0000-0000-0000000000aa", "number": "+15550009999",
               "body": "SYNTHETIC_PRIVATE", "device_id": new_id}
        self.assertEqual(self.call("messages", msg, token=self.user2)[0], 201)
        # 攻击者：共享密钥 + IMEI，不带 device_key → 403（修复前这里 200 且能领到任务）
        code, body = self.call("device/poll", {"imei": imei, "ready": True}, token=DEVICE_LEGACY)
        self.assertEqual(code, 403)
        self.assertNotIn("command", body)
        # 带错 key 同样 403；短信上报也被挡（resolve_device 管住所有设备路由）
        self.assertEqual(self.call("device/poll", {"imei": imei, "ready": True, "device_key": "2" * 64},
                                   token=DEVICE_LEGACY)[0], 403)
        self.assertEqual(self.call("device/incoming", {"id": "r1:1", "number": "+15550000001",
                                                       "body": "x", "imei": imei}, token=DEVICE_LEGACY)[0], 403)
        # 真机带对 key → 200，任务还在队列里（攻击者的 403 没有领走它）
        code, body = self.call("device/poll", {"imei": imei, "ready": True, "device_key": key},
                               token=DEVICE_LEGACY)
        self.assertEqual(code, 200)
        self.assertEqual(body["command"]["id"], msg["id"])

    def test_device_quota_is_100_per_account(self):
        """ 每个账号最多 100 台 SIM 设备，第 101 台拒绝。"""
        for index in range(99):   # setUp 里账号 2 已有 1 台
            self.assertEqual(self.call("devices", {"name": "SIM-%d" % index, "capabilities": ["sms"]},
                                       token=self.user2)[0], 201)
        self.assertEqual(self.call("devices", {"name": "SIM-101", "capabilities": ["sms"]},
                                   token=self.user2)[0], 409)
        # 别的账号不受影响
        self.assertEqual(self.call("devices", {"name": "SIM-extra", "capabilities": ["sms"]})[0], 201)

    def test_claimed_device_events_and_pushes_follow_device_owner(self):
        """ 共享密钥发现的设备被用户 2 认领后，收信归属与推送都跟设备 owner 走。
        修复前：短信写进管理员账户、推送也发给管理员。"""
        imei, number, key = "123456789012654", "+15550007777", "5" * 64
        with server.connect(self.path) as db:
            db.execute("UPDATE device SET seen=? WHERE id=1", (time.time(),))   # 设备 1 不再是占位行
            db.commit()
        code, body = self.call("device/poll", {"imei": imei, "own": number, "ready": True,
                                               "device_key": key}, token=DEVICE_LEGACY)
        self.assertEqual(code, 200)
        device_id = body["device_id"]
        self.assertNotEqual(device_id, 1)
        # 认领前上报的短信：按无主暂存，不写进管理员
        self.assertEqual(self.call("device/incoming", {"id": "p1:before", "number": "+15550008888",
                                                       "body": "BEFORE_CLAIM", "imei": imei,
                                                       "device_key": key}, token=DEVICE_LEGACY)[0], 200)
        self.assertEqual(len(self.call("messages")[1]), 0)
        # 走认领流程（认领码来自带对 key 的心跳）
        self.call("device/poll", {"imei": imei, "ready": True, "device_key": key,
                                  "claim_code_hash": hashlib.sha256(b"123456").hexdigest()},
                  token=DEVICE_LEGACY)
        with server.connect(self.path) as db:
            claim_code = db.execute("SELECT claim_code FROM device WHERE id=?", (device_id,)).fetchone()[0]
        self.assertEqual(self.call("devices/claim", {"imei": imei, "number": number, "code": claim_code},
                                   token=self.user2)[0], 200)
        # 认领后上报的短信 + 推送目标：只发给用户 2 的 token
        self.call("push/register", {"token": "ef" * 32, "name": "user2 iPhone"}, token=self.user2)
        self.call("push/register", {"token": "12" * 32, "name": "admin iPhone"})
        sent = []
        with mock.patch.object(server.apns, "configured", return_value=True), \
             mock.patch.object(server.apns, "enqueue",
                               side_effect=lambda tokens, *a, **k: sent.append(tokens)):
            with server.connect(self.path) as db:
                db.execute("UPDATE sessions SET last_seen=0")   # 两台手机都不在轮询
                db.commit()
            self.assertEqual(self.call("device/incoming", {"id": "p1:after", "number": "+15550009999",
                                                           "body": "AFTER_CLAIM", "imei": imei,
                                                           "device_key": key}, token=DEVICE_LEGACY)[0], 200)
        self.assertEqual(sent, [["ef" * 32]])
        # 归属都是用户 2（无主那条在认领时转过来）；管理员能看到所有账户的短信，推送仍只发给机主（上面 sent）
        with server.connect(self.path) as db:
            uid = db.execute("SELECT id FROM users WHERE email='user2@example.com'").fetchone()[0]
            self.assertEqual({r[0] for r in db.execute("SELECT owner_id FROM messages WHERE body IN ('BEFORE_CLAIM','AFTER_CLAIM')")},
                             {uid})
        self.assertEqual(len(self.call("messages")[1]), 2)
        self.assertEqual({row["body"] for row in self.call("messages", token=self.user2)[1]},
                         {"BEFORE_CLAIM", "AFTER_CLAIM"})
        with server.connect(self.path) as db:
            user2 = db.execute("SELECT id FROM users WHERE email='user2@example.com'").fetchone()[0]
            owners = {row[0] for row in db.execute("SELECT owner_id FROM messages WHERE device_id=?",
                                                   (device_id,))}
        self.assertEqual(owners, {user2})

    def test_imei_less_request_cannot_bypass_device_key(self):
        """ 设备 1 绑定 device_key 后，共享密钥不带 IMEI 也必须带对 key。"""
        key = "6" * 64
        with server.connect(self.path) as db:
            db.execute("UPDATE device SET device_key_hash=? WHERE id=1",
                       (hashlib.sha256(key.encode()).hexdigest(),))
            db.commit()
        self.assertEqual(self.call("device/poll", {"ready": True}, token=DEVICE_LEGACY)[0], 403)
        self.assertEqual(self.call("device/incoming", {"id": "p2:1", "number": "+15550001111",
                                                       "body": "x"}, token=DEVICE_LEGACY)[0], 403)
        self.assertEqual(self.call("device/poll", {"ready": True, "device_key": key},
                                   token=DEVICE_LEGACY)[0], 200)
        self.assertEqual(self.call("device/incoming", {"id": "p2:2", "number": "+15550001111",
                                                       "body": "x", "device_key": key},
                                   token=DEVICE_LEGACY)[0], 200)

    def test_device_key_binds_on_first_sight_and_legacy_unchanged(self):
        """【R1】老固件（从不带 device_key）行为完全不变；第一次带 key 的请求完成绑定。"""
        imei = "123456789012777"
        with server.connect(self.path) as db:
            db.execute("UPDATE device SET seen=? WHERE id=1", (time.time(),))
            db.commit()
        # 老固件登记 + 重复心跳：始终 200（未绑定的行不受保护，兼容老设备）
        self.assertEqual(self.call("device/poll", {"imei": imei, "ready": True}, token=DEVICE_LEGACY)[0], 200)
        self.assertEqual(self.call("device/poll", {"imei": imei, "ready": True}, token=DEVICE_LEGACY)[0], 200)
        # 格式非法的 device_key：不绑定也不报错
        self.assertEqual(self.call("device/poll", {"imei": imei, "ready": True, "device_key": "short"},
                                   token=DEVICE_LEGACY)[0], 200)
        # OTA 到新固件：第一次带合法 key → 绑定
        key = "ab" * 32
        self.assertEqual(self.call("device/poll", {"imei": imei, "ready": True, "device_key": key},
                                   token=DEVICE_LEGACY)[0], 200)
        # 绑定后：不带 key → 403；带对 → 200
        self.assertEqual(self.call("device/poll", {"imei": imei, "ready": True}, token=DEVICE_LEGACY)[0], 403)
        self.assertEqual(self.call("device/poll", {"imei": imei, "ready": True, "device_key": key},
                                   token=DEVICE_LEGACY)[0], 200)
        # 设备 1 的老路径（不带 IMEI）不受影响
        self.assertEqual(self.call("device/poll", {"ready": True}, token=DEVICE_LEGACY)[0], 200)

    def test_rebind_clears_device_key_binding(self):
        """【R1】机主可清除 device_key 绑定（设备重刷 SOC 后恢复）；别人的设备一律 404。"""
        with server.connect(self.path) as db:
            db.execute("UPDATE device SET device_key_hash=? WHERE id=?",
                       (hashlib.sha256(b"3" * 64).hexdigest(), self.device2_id))
            db.commit()
        # 普通账号动别人的设备 → 404；管理员可以（2026-12-01 起）；机主 → 200 且绑定被清
        self.assertEqual(self.call("devices/1/rebind", {}, token=self.user2)[0], 404)
        self.assertEqual(self.call("devices/%d/rebind" % self.device2_id, {}, token=self.user2)[0], 200)
        with server.connect(self.path) as db:
            self.assertIsNone(db.execute("SELECT device_key_hash FROM device WHERE id=?",
                                         (self.device2_id,)).fetchone()[0])

    def test_listing_filters_before_limit(self):
        """【F8】本账号的录音不能被别人的 200 条挤掉。"""
        old = voice_storage.start(self.root, "+15551234567", "inbound", "automatic", device_id=self.device2_id)
        self.write_wav(old); voice_storage.finish(self.root, old)
        with voice_storage.connection(self.root) as db:
            db.execute("UPDATE recordings SET created_at=? WHERE id=?", (time.time() - 400 * 86400, old))
        for _ in range(205):
            ident = voice_storage.start(self.root, "+15551234567", "inbound", "automatic", device_id=1)
            self.write_wav(ident); voice_storage.finish(self.root, ident)
        self.assertEqual(len(voice_storage.listing(self.root)), 200)
        rows = voice_storage.listing(self.root, [self.device2_id])
        self.assertEqual([row["id"] for row in rows], [old])

    def test_queue_skips_account_with_transcription_off(self):
        """【F7】关闭转写的账号不能堵住队首。"""
        first = voice_storage.start(self.root, "+15551234567", "inbound", "automatic", device_id=1)
        self.write_wav(first); voice_storage.finish(self.root, first)
        with voice_storage.connection(self.root) as db:
            db.execute("UPDATE recordings SET created_at=? WHERE id=?", (time.time() - 60, first))
        second = voice_storage.start(self.root, "+15551234567", "inbound", "automatic", device_id=self.device2_id)
        self.write_wav(second); voice_storage.finish(self.root, second)
        with server.connect(self.path) as db:
            owner2 = db.execute("SELECT owner_id FROM device WHERE id=?", (self.device2_id,)).fetchone()[0]
        (self.root / voice_storage.POLICY_NAME).write_text(json.dumps({
            "version": 1, "admin": 1,
            "accounts": {"1": {"transcribe": False}, str(owner2): {"transcribe": True}},
            "devices": {"1": 1, str(self.device2_id): owner2},
            "endpoints": {"1003": {"owner": 1}},
        }))
        jobs.enqueue(self.root)
        allowed = lambda device: bool(voice_storage.settings_for(self.root, device).get("transcribe"))
        self.assertEqual(jobs.claim(self.root, allowed), second)
        self.assertIsNone(jobs.claim(self.root, allowed))

    def test_telegram_notifications_route_by_device_owner(self):
        """ 转写按设备归属路由；普通账号没配自己的 bot 时不发（也不落到管理员 chat）。"""
        import tg_notify
        with server.connect(self.path) as db:
            owner2 = db.execute("SELECT owner_id FROM device WHERE id=?", (self.device2_id,)).fetchone()[0]
        (self.root / voice_storage.POLICY_NAME).write_text(json.dumps({
            "version": 1, "admin": 1,
            "accounts": {}, "devices": {"1": 1, str(self.device2_id): owner2},
            "endpoints": {"1003": {"owner": 1}},
        }))
        user2 = voice_storage.start(self.root, "+15551234567", "inbound", "automatic", device_id=self.device2_id)
        self.write_wav(user2); voice_storage.finish(self.root, user2)
        admin = voice_storage.start(self.root, "+15551234567", "inbound", "automatic", device_id=1)
        self.write_wav(admin); voice_storage.finish(self.root, admin)
        self.assertEqual(tg_notify.owner_of(self.root, user2), owner2)
        self.assertEqual(tg_notify.owner_of(self.root, admin), 1)
        # 普通账号没配置 → 没有发送目标（绝不借用管理员的全局 env）。
        self.assertFalse(tg_notify.has_target(self.root, owner2))
        with voice_storage.connection(self.root) as db:
            tg_notify.init(db)
            tg_notify.save_account(db, owner2, "1234567:" + "A" * 30, "-100", True)
        self.assertTrue(tg_notify.has_target(self.root, owner2))
        # 普通账号的写入没有影响管理员那一行。
        with voice_storage.connection(self.root) as db:
            self.assertIsNone(tg_notify.account(db, 1))

    def test_telegram_settings_are_per_account_and_token_masked(self):
        """ App 配自己的 bot/chat；普通读取只给掩码。"""
        code, state = self.call("telegram")
        self.assertEqual(code, 200)
        self.assertFalse(state["bot_token_set"])
        token = "123456789:" + "A" * 30
        code, saved = self.call("telegram", {"enabled": True, "chat_id": "-100123456", "bot_token": token},
                                token=self.user2)
        self.assertEqual(code, 200)
        self.assertTrue(saved["enabled"])
        self.assertTrue(saved["bot_token_set"])
        self.assertEqual(saved["source"], "account")
        self.assertNotIn(token, json.dumps(saved))
        code, again = self.call("telegram", token=self.user2)
        self.assertEqual(again["chat_id"], "-100123456")
        self.assertNotIn(token, json.dumps(again))
        # 管理员的记录没被普通账号覆盖
        code, admin = self.call("telegram")
        self.assertFalse(admin["bot_token_set"])
        # 只有主动点复制才返回完整 token，而且只能拿到自己的。
        code, copied = self.call("telegram/token", {}, token=self.user2)
        self.assertEqual((code, copied["bot_token"]), (200, token))
        self.assertEqual(self.call("telegram/token", {})[0], 404)
        # 关闭时不必重填 token（不传 = 保留原值）
        code, off = self.call("telegram", {"enabled": False, "chat_id": "-100123456"}, token=self.user2)
        self.assertEqual(code, 200)
        self.assertFalse(off["enabled"])
        self.assertTrue(off["bot_token_set"])

    def test_agi_is_fail_closed_without_policy(self):
        """ 策略文件缺失时一律拒绝（含管理员 1003）：
        缺策略 = 无法验证归属，放行 1003 等于管理员能拨任意客户设备。"""
        import voice_agi
        folder = tempfile.TemporaryDirectory()
        seen = {}
        original_root, original_command = voice_agi.ROOT, voice_agi.command
        voice_agi.ROOT = folder.name
        voice_agi.command = lambda value: (seen.__setitem__("last", value), "200 result=1")[1]
        try:
            voice_agi.authorize({"agi_channel": "PJSIP/1201-0001"}, 1)
            self.assertIn('"0"', seen["last"])
            voice_agi.authorize({"agi_channel": "PJSIP/1003-0001"}, 1)
            self.assertIn('"0"', seen["last"])
        finally:
            voice_agi.ROOT, voice_agi.command = original_root, original_command
            folder.cleanup()

    def test_agi_app_endpoint_fail_closed(self):
        """ 来电振铃端点：缺策略、或设备未认领（owner=None）→ 谁的 App 都不振铃
        （原来缺策略回退 1003/1002 = 客户来电振到管理员手机上）；管理员的已认领设备照常。"""
        import voice_agi
        folder = tempfile.TemporaryDirectory()
        seen = []
        original_root, original_command, original_policy = voice_agi.ROOT, voice_agi.command, voice_agi.policy
        voice_agi.ROOT = folder.name
        voice_agi.command = lambda value: (seen.append(value), "200 result=1")[1]
        try:
            # 缺策略（临时目录里没有 policy.json）
            voice_agi.app_endpoint({"agi_channel": "PJSIP/1101-0001"})
            self.assertIn('SET VARIABLE XD_APP_ENDPOINT ""', seen)
            self.assertIn('SET VARIABLE XD_APP_FALLBACK ""', seen)
            # 有策略但设备 2 未认领（owner=None）：不振铃任何人
            seen.clear()
            fake = {"admin": 1, "devices": {"1": 1, "2": None}, "endpoints": {"1003": {"owner": 1}}}
            voice_agi.policy = lambda: fake
            voice_agi.app_endpoint({"agi_channel": "PJSIP/1101-0001"})
            self.assertIn('SET VARIABLE XD_APP_ENDPOINT ""', seen)
            self.assertIn('SET VARIABLE XD_APP_FALLBACK ""', seen)
            # 管理员的设备 1：老行为不变
            seen.clear()
            voice_agi.app_endpoint({"agi_channel": "PJSIP/1001-0001"})
            self.assertIn('SET VARIABLE XD_APP_ENDPOINT "1003"', seen)
            self.assertIn('SET VARIABLE XD_APP_FALLBACK "1002"', seen)
        finally:
            voice_agi.ROOT, voice_agi.command, voice_agi.policy = original_root, original_command, original_policy
            folder.cleanup()

    def test_transcript_owner_fail_closed_without_policy(self):
        """ 策略缺失/归属缺失时录音转写不进 TG 队列（原来回退管理员 = 泄露）。"""
        import tg_notify, os
        ident1 = voice_storage.start(self.root, "+15550000000", "inbound", "inbound", 1)   # 管理员的设备
        # setUp 里创建设备时已写过 policy.json：管理员名下设备归属可验证。
        self.assertEqual(tg_notify.owner_of(self.root, ident1), 1)
        # 删掉策略文件 = 异常状态：归属无法验证，一律不发（宁可漏发不泄露）
        os.remove(os.path.join(self.root, "policy.json"))
        self.assertIsNone(tg_notify.owner_of(self.root, ident1))
        # 有策略但设备不在表里（归属未知）：不发
        with open(os.path.join(self.root, "policy.json"), "w") as handle:
            json.dump({"admin": 1, "devices": {"1": 1}}, handle)
        ident9 = voice_storage.start(self.root, "+15550000001", "inbound", "inbound", 9)
        self.assertIsNone(tg_notify.owner_of(self.root, ident9))


if __name__ == "__main__":
    unittest.main()
