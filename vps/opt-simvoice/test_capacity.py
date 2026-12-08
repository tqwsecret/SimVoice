""" 每账户 100 台可路由通话能力的容量与路由测试。

覆盖：100 台绑定/第 101 台拒绝（新建与并发）、端点池越过 8 台老上限、
AGI 授权给出 XD_TARGET_ENDPOINT、write_asterisk 渲染与幂等、App 分机池越过 1220。
"""
import io
import json
import os
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import server
import voice_storage

VOICE = dict(host="voip.example.test", port=5080, username="1003", password="s" * 48)


class CapacityTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = self.folder.name + "/test.sqlite3"
        self.root = Path(self.folder.name) / "voice"
        server.init(self.path)
        server.register_legacy_device(self.path, "d" * 32)
        voice_storage.init(str(self.root), server.DEFAULTS)
        self.api = server.handler(self.path, "a" * 32, "d" * 32, VOICE, str(self.root))
        code, body = self.call("auth/register", {"email": "cap@example.com", "password": "password123"}, token="")
        self.assertEqual(code, 201)
        self.user = body["token"]

    def tearDown(self):
        self.folder.cleanup()

    def call(self, route, body=None, token="a" * 32):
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

    def test_rotated_shared_device_key_accepts_previous_only_while_configured(self):
        # 换共享设备密钥：过渡期新旧都认；把 SIMVOICE_DEVICE_TOKEN_PREV 删掉后旧密钥 401。
        with server.connect(self.path) as db:
            db.execute("UPDATE device SET token=NULL")
            db.commit()
        old, new = "d" * 32, "n" * 32
        os.environ["SIMVOICE_DEVICE_TOKEN_PREV"] = old
        try:
            self.api = server.handler(self.path, "a" * 32, new, VOICE, str(self.root))
            self.assertNotEqual(self.call("device/poll", {}, token=old)[0], 401)
            self.assertNotEqual(self.call("device/poll", {}, token=new)[0], 401)
        finally:
            del os.environ["SIMVOICE_DEVICE_TOKEN_PREV"]
        self.api = server.handler(self.path, "a" * 32, new, VOICE, str(self.root))
        self.assertEqual(self.call("device/poll", {}, token=old)[0], 401)
        self.assertNotEqual(self.call("device/poll", {}, token=new)[0], 401)

    def make_devices(self, token, count, start=0):
        ids = []
        for n in range(count):
            code, body = self.call("devices", {"name": "SIM%d" % (start + n), "capabilities": ["sms", "voice"]},
                                   token=token)
            self.assertEqual(code, 201)
            ids.append(body["id"])
        return ids

    def test_hundred_devices_bind_and_101st_rejected(self):
        self.make_devices(self.user, 100)
        code, body = self.call("devices", {"name": "第101台"}, token=self.user)
        self.assertEqual(code, 409)
        self.assertIn("100", body["error"])
        # 另一个账号不受这个账号的配额影响
        code, other = self.call("auth/register", {"email": "other@example.com", "password": "password123"}, token="")
        self.assertEqual(code, 201)
        code, _ = self.call("devices", {"name": "别人的"}, token=other["token"])
        self.assertEqual(code, 201)

    def test_concurrent_create_never_exceeds_quota(self):
        self.make_devices(self.user, 99)

        def create(_):
            return self.call("devices", {"name": "并发"}, token=self.user)[0]

        with ThreadPoolExecutor(max_workers=6) as pool:
            codes = list(pool.map(create, range(6)))
        self.assertEqual(codes.count(201), 1)
        self.assertEqual(codes.count(409), 5)

    def test_gateway_endpoint_pool_extends_past_eight(self):
        # 老上限 8 台（1001+1101~1107）；第 9 台起从 1108 继续分，前缀改用「9<设备号>」。
        ids = self.make_devices(self.user, 9)
        items = {d["id"]: d for d in self.call("devices", token=self.user)[1]["items"]}
        endpoints = [items[i]["sip_endpoint"] for i in ids]
        self.assertEqual(endpoints[:7], ["1101", "1102", "1103", "1104", "1105", "1106", "1107"])
        self.assertEqual(endpoints[7], "1108")
        self.assertEqual(items[ids[7]]["dial_prefix"], "9%d" % ids[7])
        self.assertEqual(items[ids[8]]["sip_endpoint"], "1109")
        # 端点全局唯一：第二个账号的语音设备接着往后分，不复用别人的端点
        code, other = self.call("auth/register", {"email": "pool@example.com", "password": "password123"}, token="")
        self.assertEqual(code, 201)
        code, dev = self.call("devices", {"name": "B1", "capabilities": ["voice"]}, token=other["token"])
        self.assertEqual(code, 201)
        self.assertEqual(dev["sip_endpoint"], "1110")

    def test_app_endpoint_pool_extends_past_1220(self):
        # 没配 1201~1220 的安装 secrets 时静态段跳过（密码对不上宁缺毋滥），新段 1221 起现场生成。
        self.make_devices(self.user, 1)
        for key in list(os.environ):
            if key.startswith("SIMVOICE_SIP_"):
                os.environ.pop(key)
        code, body = self.call("voice/account", token=self.user)
        self.assertEqual(code, 200)
        self.assertEqual(body["username"], "1221")
        self.assertEqual(len(body["password"]), 32)   # uuid4().hex，现场生成并落库
        # 第二个账号拿 1222，互不相同
        code, other = self.call("auth/register", {"email": "sip2@example.com", "password": "password123"}, token="")
        self.assertEqual(code, 201)
        self.call("devices", {"name": "B", "capabilities": ["voice"]}, token=other["token"])
        code, body2 = self.call("voice/account", token=other["token"])
        self.assertEqual(body2["username"], "1222")
        self.assertNotEqual(body["password"], body2["password"])
        # 重复获取幂等：同一账号永远同一个端点
        self.assertEqual(self.call("voice/account", token=self.user)[1]["username"], "1221")


class AsteriskRenderTest(unittest.TestCase):
    """write_asterisk：把 1108+ 网关与 1221+ App 端点渲染成 Asterisk 配置，内容不变不重载。"""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = self.folder.name + "/test.sqlite3"
        self.out = Path(self.folder.name) / "asterisk"
        self.out.mkdir()
        os.environ["SIMVOICE_ASTERISK_DIR"] = str(self.out)
        server.init(self.path)

    def tearDown(self):
        os.environ.pop("SIMVOICE_ASTERISK_DIR", None)
        self.folder.cleanup()

    def test_render_and_idempotent(self):
        with server.connect(self.path) as db:
            db.execute("INSERT INTO device(id,name,capabilities,created_at,seen,claimed,owner_id,"
                       "sip_endpoint,dial_prefix,sip_password) "
                       "VALUES(2,'B','sms,voice','2026-11-01T00:00:00+00:00',1,1,2,'1108','92','gw-secret')")
            db.execute("INSERT INTO user_sip(owner_id,endpoint,password,created_at) VALUES(2,'1221','app-secret','now')")
        with mock.patch("server.subprocess.run") as reload:
            reload.return_value = mock.Mock(returncode=0)
            server.write_asterisk(self.path)
            self.assertEqual(reload.call_count, 1)   # 首次写盘 → 重载一次
        gateways = (self.out / "simvoice-gateways.conf").read_text()
        apps = (self.out / "simvoice-apps.conf").read_text()
        self.assertIn("[1108]", gateways)
        self.assertIn("password=gw-secret", gateways)
        self.assertIn("context=from-device", gateways)
        self.assertIn("[1221]", apps)
        self.assertIn("password=app-secret", apps)
        self.assertIn("context=from-simvoice-voice", apps)
        with mock.patch("server.subprocess.run") as reload:
            reload.return_value = mock.Mock(returncode=0)
            server.write_asterisk(self.path)
            self.assertEqual(reload.call_count, 0)   # 内容没变且已应用 → 不写盘不重载

    def test_failed_reload_retried_until_applied(self):
        # 【可靠 2026-11-02 RCV2】reload 非零返回：配置已写盘但未生效，留下待应用标记；
        # 下一轮即使文件内容一个字没变也必须重试，成功后幂等不再重复 reload。
        with mock.patch("server.subprocess.run") as reload:
            reload.return_value = mock.Mock(returncode=1)
            server.write_asterisk(self.path)
            self.assertEqual(reload.call_count, 1)
            server.write_asterisk(self.path)   # 同内容：旧实现 changed=False 不再重试
            self.assertEqual(reload.call_count, 2)   # 现在：期望≠已应用 → 必须重试
            reload.return_value = mock.Mock(returncode=0)
            server.write_asterisk(self.path)
            self.assertEqual(reload.call_count, 3)   # 这次应用成功
            server.write_asterisk(self.path)
            self.assertEqual(reload.call_count, 3)   # 已应用 → 幂等，不再重复

    def test_timeout_and_crash_after_write_retried(self):
        # 超时与「写完文件后进程崩溃/重启恢复」同一路径：applied 未记，下轮必重试。
        # （应用状态只存在数据库里，服务重启后自然延续 —— 这里多次调用即覆盖重启场景。）
        with mock.patch("server.subprocess.run") as reload:
            reload.side_effect = subprocess.TimeoutExpired(cmd="asterisk", timeout=30)
            server.write_asterisk(self.path)
            self.assertEqual(reload.call_count, 1)
            reload.side_effect = OSError("asterisk: command not found")
            server.write_asterisk(self.path)
            self.assertEqual(reload.call_count, 2)   # 文件没变也重试
            reload.side_effect = None
            reload.return_value = mock.Mock(returncode=0)
            server.write_asterisk(self.path)
            self.assertEqual(reload.call_count, 3)
            server.write_asterisk(self.path)
            self.assertEqual(reload.call_count, 3)

    def test_static_endpoints_never_rendered(self):
        # 静态段（1001/1002/1101~1107、1003/1201~1220）在静态配置里，动态文件绝不重复渲染。
        with server.connect(self.path) as db:
            db.execute("UPDATE device SET sip_endpoint='1001', sip_password='x' WHERE id=1")
            db.execute("INSERT INTO user_sip(owner_id,endpoint,password,created_at) VALUES(1,'1201','s','now')")
        server.write_asterisk(self.path)
        gateways = (self.out / "simvoice-gateways.conf").read_text()
        apps = (self.out / "simvoice-apps.conf").read_text()
        self.assertNotIn("[1001]", gateways)
        self.assertNotIn("[1201]", apps)


class AgiTargetEndpointTest(unittest.TestCase):
    """AGI authorize：批准后必须给出 XD_TARGET_ENDPOINT；跨账号/未登记一律拒绝。"""

    POLICY = {"admin": 1,
              "devices": {"1": 1, "23": 2, "24": 3},
              "endpoints": {"1003": {"owner": 1}, "1221": {"owner": 2}},
              "device_endpoints": {"1": "1001", "23": "1108", "24": "1109"}}

    def run_agi(self, channel, target):
        import voice_agi
        seen = []
        original_policy, original_command = voice_agi.policy, voice_agi.command
        voice_agi.policy = lambda: self.POLICY
        voice_agi.command = lambda value: (seen.append(value), "200 result=1")[1]
        try:
            voice_agi.authorize({"agi_channel": channel}, target)
        finally:
            voice_agi.policy, voice_agi.command = original_policy, original_command
        return seen

    def test_approved_sets_target_endpoint(self):
        seen = self.run_agi("PJSIP/1221-0001", 23)
        self.assertIn('SET VARIABLE XD_APPROVED "1"', seen)
        self.assertIn('SET VARIABLE XD_TARGET_ENDPOINT "1108"', seen)

    def test_cross_account_denied_without_endpoint(self):
        seen = self.run_agi("PJSIP/1221-0001", 24)
        self.assertIn('SET VARIABLE XD_APPROVED "0"', seen)
        self.assertNotIn("XD_TARGET_ENDPOINT", json.dumps(seen))

    def test_device_from_channel_reverse_lookup(self):
        import voice_agi
        # 1108+ 与设备号无公式关系：按 policy 反查；老端点仍按旧规则；认不出→设备 1（老行为）。
        self.assertEqual(voice_agi.device_from_channel("PJSIP/1108-0001", self.POLICY), 23)
        self.assertEqual(voice_agi.device_from_channel("PJSIP/1101-0001", self.POLICY), 2)
        self.assertEqual(voice_agi.device_from_channel("PJSIP/1001-0001", self.POLICY), 1)
        self.assertEqual(voice_agi.device_from_channel("PJSIP/1999-0001", self.POLICY), 1)

    def test_policy_mapping_beats_legacy_formula_and_conflict_is_refused(self):
        import voice_agi
        # 线上实例：设备 9002 用 1102（老公式会认成设备 3）
        data = {"device_endpoints": {"1": "1001", "2": "1101", "9002": "1102"}}
        self.assertEqual(voice_agi.device_from_channel("PJSIP/1102-0001", data), 9002)
        # 两台设备共用 1101：不猜
        data = {"device_endpoints": {"2": "1101", "9001": "1101"}}
        self.assertIsNone(voice_agi.device_from_channel("PJSIP/1101-0001", data))


if __name__ == "__main__":
    unittest.main()
