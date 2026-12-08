""" 多设备数据面测试。

覆盖：设备注册表 / 每设备独立 token 鉴权 / 数据带 device_id / 命令队列按设备分区 /
设备清单接口 / 心跳上报 MNC 与本机号码 / 向后兼容（旧 env 单密钥 → 设备 1）。
"""
import io
import json
import hashlib
import sqlite3
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path

import server
import voice_storage


class DeviceTests(unittest.TestCase):
    def setUp(self):
        server._claim_failures.clear()  # 认领失败计数是进程级的，每个用例从零开始
        self.folder = tempfile.TemporaryDirectory()
        self.path = self.folder.name + "/test.sqlite3"
        server.init(self.path)
        self.app_token = "a" * 32
        self.legacy_token = "d" * 32
        # 模拟真实启动：把旧 env 单密钥登记成设备 1。
        server.register_legacy_device(self.path, self.legacy_token)
        self.api = server.handler(self.path, self.app_token, self.legacy_token)

    def tearDown(self):
        self.folder.cleanup()

    def test_voice_route_for_any_sim_with_voice(self):
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET sip_endpoint='1101' WHERE id=1")
        db.commit(); db.close()
        created = self.create_device()
        item = lambda device: next(x for x in self.call("devices")[1]["items"] if x["id"] == device)
        self.assertEqual((item(1)["route"], item(1)["routes"], item(1)["sip_host"]),
                         ("us1", ["us1", "us2"], "voip.example.test"))
        self.assertEqual(self.call("devices/1/route", {"route": "us2"})[0], 200)
        self.assertEqual((item(1)["route"], item(1)["sip_host"]), ("us2", "node2.example.test"))
        self.assertEqual(self.call("device/poll", {"ready": True}, token=self.legacy_token)[1]["sip_server"],
                         "node2.example.test")
        self.assertEqual(self.call("devices/1/route", {"route": "us1"})[0], 200)
        self.assertEqual(self.call("device/poll", {"ready": True}, token=self.legacy_token)[1]["sip_server"],
                         "voip.example.test")
        # 只收发短信、没有语音端点的卡不能选节点；未知线路也拒绝。
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET sip_endpoint=NULL WHERE id=?", (created["id"],))
        db.commit(); db.close()
        self.assertEqual(self.call(f"devices/{created['id']}/route", {"route": "us2"})[0], 400)
        self.assertEqual(self.call("devices/1/route", {"route": "jp"})[0], 400)
        self.assertEqual(self.call("devices/999/route", {"route": "us1"})[0], 404)

    def test_route_ready_follows_gateway_report(self):
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET sip_endpoint='1101' WHERE id=1")
        db.commit(); db.close()
        ready = lambda: next(x for x in self.call("devices")[1]["items"] if x["id"] == 1)["route_ready"]
        poll = lambda **state: self.call("device/poll", dict(ready=True, **state), token=self.legacy_token)
        poll()
        self.assertIsNone(ready())    # 旧脚本没上报：不显示状态
        poll(sip_up=True, sip_host="voip.example.test")
        self.assertTrue(ready())
        self.call("devices/1/route", {"route": "us2"})
        self.assertFalse(ready())     # 刚切换：网关还连着美国
        self.assertEqual(self.call("device/sip-state", {"sip_up": True, "sip_host": "node2.example.test"},
                                   token=self.legacy_token)[0], 200)
        self.assertTrue(ready())
        self.call("device/sip-state", {"sip_up": False, "sip_host": "node2.example.test"}, token=self.legacy_token)
        self.assertFalse(ready())     # 掉线
        self.call("device/sip-state", {"sip_up": True, "sip_host": "bad host!"}, token=self.legacy_token)
        self.assertFalse(ready())     # 非法内容不覆盖

    def test_old_route_names(self):
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET sip_endpoint='1101' WHERE id=1")
        db.commit(); db.close()
        self.assertEqual(self.call("devices/1/route", {"route": "us"})[0], 200)    # 旧 App
        self.assertEqual(self.call("devices/1/route", {"route": "hk"})[0], 400)    # 香港已废弃

    def test_third_voice_route(self):
        """站点配置里多一条线路（如香港 hk）：能选、能下发、注册上报能认出来，空停用名单启动不出错。"""
        from unittest import mock
        routes = dict(server.VOICE_ROUTES, hk="hk.example.test")
        with mock.patch.object(server, "VOICE_ROUTES", routes), \
                mock.patch.object(server, "RETIRED_VOICE_HOSTS", ()):
            server.init(self.path)
            db = sqlite3.connect(self.path)
            db.execute("UPDATE device SET sip_endpoint='1101' WHERE id=1")
            db.commit(); db.close()
            item = lambda: next(x for x in self.call("devices")[1]["items"] if x["id"] == 1)
            self.assertEqual(item()["routes"], ["us1", "us2", "hk"])
            self.assertEqual(self.call("devices/1/route", {"route": "hk"})[0], 200)
            self.assertEqual((item()["route"], item()["sip_host"]), ("hk", "hk.example.test"))
            self.assertEqual(self.call("device/poll", {"ready": True}, token=self.legacy_token)[1]["sip_server"],
                             "hk.example.test")
            self.call("device/sip-state", {"sip_up": True, "sip_host": "hk.example.test"}, token=self.legacy_token)
            self.assertTrue(item()["route_ready"])
            self.assertEqual(server.voice_route_of("hk.example.test"), "hk")
            self.assertEqual(server.voice_route_of("unknown.example.test"), "us1")

    def relay_map(self, ip, token=None, query=""):
        auth = f"Authorization: Bearer {token}\r\n" if token else ""
        raw = (f"GET /v1/relay/map{query} HTTP/1.0\r\nX-Real-IP: {ip}\r\n{auth}\r\n").encode()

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

    def owner_of(self, device):
        db = sqlite3.connect(self.path)
        owner = db.execute("SELECT owner_id FROM device WHERE id=?", (device,)).fetchone()[0]
        db.close()
        return owner

    def test_relay_switch(self):
        """经中转：中转程序用账号登录后登记成这个账号的中转机；设备选节点 + 勾中转；板子拿中转 IP，App 照旧连节点；
        中转机掉线自动改回直连，回来自动切回；中转程序退出登录后板子直连。"""
        from unittest import mock
        routes = dict(server.VOICE_ROUTES, hk="hk.example.test")
        relay_ip = "203.0.113.50"
        with mock.patch.object(server, "VOICE_ROUTES", routes), \
                mock.patch.object(server, "RETIRED_VOICE_HOSTS", ()):
            server.init(self.path)
            db = sqlite3.connect(self.path)
            db.execute("UPDATE device SET sip_endpoint='1101' WHERE id=1")
            db.commit(); db.close()
            owner = self.owner_of(1)
            item = lambda: next(x for x in self.call("devices")[1]["items"] if x["id"] == 1)
            poll = lambda: self.call("device/poll", {"ready": True}, token=self.legacy_token)[1]["sip_server"]
            policy = lambda: server._policy_data(self.db_row(), 1)["relay_endpoints"]
            self.assertNotIn("cn", item()["routes"])          # 节点列表不变，中转不是一条线路
            self.assertFalse(item()["relay_available"])        # 还没有中转机：不显示勾选框
            self.assertEqual(self.call("devices/1/route", {"route": "us1", "relay": True})[0], 400)
            self.assertEqual(self.relay_map(relay_ip)[0], 404)                       # 没登录、也没登记过
            self.assertEqual(self.relay_map(relay_ip, "bad-token-xxxxxxxxxxxxxxxx")[0], 401)
            # 局域网地址不能当中转地址；手动填公网 IP 可以
            self.assertEqual(self.relay_map("10.0.0.5", self.app_token)[0], 400)
            # 经 Cloudflare 橙云来的（来访 IP 是 Cloudflare 的）不登记，也不能手填成 Cloudflare 的地址
            status, body = self.relay_map("104.22.49.42", self.app_token)
            self.assertEqual(status, 400)
            self.assertIn("Cloudflare", body["error"])
            self.assertEqual(self.relay_map("10.0.0.5", self.app_token, "?ip=172.69.22.20")[0], 400)
            status, body = self.relay_map("10.0.0.5", self.app_token, "?ip=198.51.100.77&name=x")
            self.assertEqual((status, body["host"]), (200, "198.51.100.77"))
            status, body = self.relay_map(relay_ip, self.app_token, "?name=%E5%8C%97%E4%BA%AC&version=3.0.0")
            self.assertEqual((status, body["host"], body["name"], body["interval"]), (200, relay_ip, "北京", 20))
            self.assertEqual(server.relay_of(owner)["host"], relay_ip)
            self.assertTrue(item()["relay_available"])
            self.assertEqual(item()["relay_name"], "北京")
            self.assertEqual(self.relay_map("198.51.100.9")[0], 404)   # 不带登录只认登记过的中转机 IP
            self.assertEqual(self.relay_map(relay_ip)[0], 200)         # 老版本中转程序（不带登录）照常
            status, body = self.call("devices/1/route", {"route": "us2", "relay": True})
            self.assertEqual((status, body["sip_host"], body["relay"]), (200, "node2.example.test", True))
            self.assertEqual((item()["route"], item()["sip_host"], item()["relay"]), ("us2", "node2.example.test", True))
            self.assertEqual(poll(), relay_ip)                 # 板子连中转机
            self.assertEqual(policy(), {"1101": relay_ip})     # 节点把语音地址改成中转机
            status, body = self.relay_map(relay_ip, self.app_token)
            self.assertEqual(body["endpoints"]["1101"]["node"], "node2.example.test")
            self.assertEqual(body["master"], server.VOICE_ROUTES["us1"])
            self.assertNotIn("password", json.dumps(body))
            self.call("device/sip-state", {"sip_up": True, "sip_host": relay_ip}, token=self.legacy_token)
            self.assertTrue(item()["route_ready"])
            # 换节点但保持中转：板子地址不变，对照表跟着换
            self.call("devices/1/route", {"route": "hk"})
            self.assertEqual((item()["route"], item()["relay"], poll()), ("hk", True, relay_ip))
            self.assertEqual(self.relay_map(relay_ip, self.app_token)[1]["endpoints"]["1101"]["node"], "hk.example.test")
            # 中转机 3 分钟没来：自动改回直连所选节点
            server.relay_check_down()
            server.RELAYS[owner]["seen"] -= server.RELAY_DOWN_AFTER + 1
            self.assertTrue(server.relay_check_down())
            self.assertFalse(server.relay_check_down())        # 只报一次
            self.assertEqual(poll(), "hk.example.test")
            self.assertEqual(policy(), {})
            self.assertTrue(item()["relay_down"])
            self.call("device/sip-state", {"sip_up": True, "sip_host": "hk.example.test"}, token=self.legacy_token)
            self.assertTrue(item()["route_ready"])
            # 回来了：自动切回中转
            self.relay_map(relay_ip, self.app_token)
            self.assertEqual((poll(), policy()), (relay_ip, {"1101": relay_ip}))
            # 重启后从库里恢复中转机
            server.RELAYS.clear()
            server.init(self.path)
            self.assertEqual(poll(), relay_ip)
            # 取消勾选
            self.call("devices/1/route", {"route": "hk", "relay": False})
            self.assertEqual((poll(), policy(), item()["relay"]), ("hk.example.test", {}, False))
            self.assertEqual(self.call("devices/1/route", {"route": "hk", "relay": "yes"})[0], 400)
            # 再勾上，然后中转程序退出登录：板子直连，勾选框消失
            self.call("devices/1/route", {"route": "hk", "relay": True})
            self.assertEqual(poll(), relay_ip)
            self.assertEqual(self.call("auth/relay-logout", {})[0], 200)
            self.assertEqual((poll(), policy(), item()["relay_available"]), ("hk.example.test", {}, False))

    def test_relay_switch_failure_reverts(self):
        """勾了中转但 3 分钟没注册上：只撤回中转开关，节点不变，提示「中转」连不上。"""
        relay_ip = "203.0.113.50"
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET sip_endpoint='1101' WHERE id=1")
        db.commit(); db.close()
        self.assertEqual(self.relay_map(relay_ip, self.app_token)[0], 200)
        self.call("devices/1/route", {"route": "us2"})
        self.call("device/sip-state", {"sip_up": True, "sip_host": "node2.example.test"}, token=self.legacy_token)
        self.call("devices/1/route", {"route": "us2", "relay": True})
        db = sqlite3.connect(self.path); db.row_factory = sqlite3.Row
        db.execute("UPDATE device SET sip_up=0,sip_host=? WHERE id=1", (relay_ip,))
        self.assertIsNone(server.check_route_switch(db, 1, now=1000))
        self.assertEqual(server.check_route_switch(db, 1, now=1000 + server.ROUTE_SWITCH_TIMEOUT + 1), "中转")
        row = db.execute("SELECT sip_server,voice_relay FROM device WHERE id=1").fetchone()
        self.assertEqual((row["sip_server"], row["voice_relay"]), ("node2.example.test", 0))
        db.close()

    def test_relay_default_from_home_firmware(self):
        """家用烧录包心跳带 relay_default=1：没中转机时不动；有了就自动勾上（节点不变、当轮回复就给中转地址）；
        用户关掉后不再勾回；不带这个字段的板子不受影响。"""
        relay_ip = "203.0.113.50"
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET sip_endpoint='1101' WHERE id=1")
        db.commit(); db.close()
        relay = lambda: sqlite3.connect(self.path).execute("SELECT voice_relay FROM device WHERE id=1").fetchone()[0]
        poll = lambda extra: self.call("device/poll", dict({"ready": True}, **extra), token=self.legacy_token)[1]
        poll({"relay_default": 1})
        self.assertIsNone(relay())                         # 还没有中转机：不动，也不记成「关」
        self.assertEqual(self.relay_map(relay_ip, self.app_token)[0], 200)
        self.call("devices/1/route", {"route": "us2"})
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET voice_relay=NULL WHERE id=1")   # 只换过节点，没碰过中转开关
        db.commit(); db.close()
        poll({})
        self.assertIsNone(relay())                         # 普通板子不带字段：不动
        body = poll({"relay_default": 1})
        self.assertEqual((relay(), body["sip_server"]), (1, relay_ip))
        self.assertEqual(server._policy_data(self.db_row(), 1)["relay_endpoints"], {"1101": relay_ip})
        self.assertEqual(sqlite3.connect(self.path).execute("SELECT sip_server FROM device WHERE id=1").fetchone()[0],
                         "node2.example.test")             # 节点不变
        self.call("devices/1/route", {"route": "us2", "relay": False})
        poll({"relay_default": 1})
        self.assertEqual(relay(), 0)                       # 用户关掉的不再勾回

    def test_relay_fallback_when_direct_fails(self):
        """国内板子没勾中转、直连 3 分钟连不上：自动经中转连同一个节点（设置不变，App 照旧连节点）；
        经中转一小时后回头试直连，又不行再经中转；中转也不通就切回直连。"""
        relay_ip = "203.0.113.50"
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET sip_endpoint='1101',egress_cc='CN' WHERE id=1")
        db.commit(); db.close()
        self.assertEqual(self.relay_map(relay_ip, self.app_token)[0], 200)
        self.call("devices/1/route", {"route": "us2", "relay": False})
        db = sqlite3.connect(self.path); db.row_factory = sqlite3.Row
        db.execute("UPDATE device SET route_prev=NULL WHERE id=1")
        target = lambda: server.sip_target(db.execute("SELECT * FROM device WHERE id=1").fetchone())
        state = lambda up, host: db.execute("UPDATE device SET sip_up=?,sip_host=? WHERE id=1", (int(up), host))
        # 直连通：不动
        state(True, "node2.example.test")
        self.assertFalse(server.check_relay_fallback(db, 1, now=1000))
        # 直连不通：3 分钟内不动，满 3 分钟改经中转
        state(False, "node2.example.test")
        self.assertFalse(server.check_relay_fallback(db, 1, now=1000))
        self.assertFalse(server.check_relay_fallback(db, 1, now=1100))
        self.assertTrue(server.check_relay_fallback(db, 1, now=1181))
        self.assertEqual(target(), relay_ip)
        self.assertEqual(server.relay_endpoints(db), {"1101": relay_ip})
        self.assertEqual(server.relay_map(db, self.owner_of(1))["endpoints"]["1101"]["node"], "node2.example.test")
        row = db.execute("SELECT sip_server,voice_relay FROM device WHERE id=1").fetchone()
        self.assertEqual((row["sip_server"], row["voice_relay"]), ("node2.example.test", 0))   # 用户设置不变
        db.commit()
        item = next(x for x in self.call("devices")[1]["items"] if x["id"] == 1)
        self.assertEqual((item["relay"], item["relay_fallback"], item["route"]), (False, True, "us2"))
        # 板子还没换过去（还报直连地址）：不计时
        self.assertFalse(server.check_relay_fallback(db, 1, now=1500))
        # 经中转注册上了：一小时内保持，满一小时回头试直连
        state(True, relay_ip)
        self.assertFalse(server.check_relay_fallback(db, 1, now=2000))
        self.assertTrue(server.check_relay_fallback(db, 1, now=1181 + server.RELAY_FALLBACK_RETRY))
        self.assertEqual(target(), "node2.example.test")
        self.assertEqual(server.relay_endpoints(db), {})
        # 直连还是不通：再经中转
        state(False, "node2.example.test")
        self.assertFalse(server.check_relay_fallback(db, 1, now=5000))
        self.assertTrue(server.check_relay_fallback(db, 1, now=5181))
        self.assertEqual(target(), relay_ip)
        # 中转也不通：3 分钟后切回直连
        state(False, relay_ip)
        self.assertFalse(server.check_relay_fallback(db, 1, now=6000))
        self.assertTrue(server.check_relay_fallback(db, 1, now=6181))
        self.assertEqual(target(), "node2.example.test")
        # 用户手动切线路：兜底状态清掉
        state(False, "node2.example.test")
        server.check_relay_fallback(db, 1, now=7000)
        server.check_relay_fallback(db, 1, now=7181)
        self.assertEqual(target(), relay_ip)
        db.commit(); db.close()
        self.call("devices/1/route", {"route": "us1"})
        db = sqlite3.connect(self.path); db.row_factory = sqlite3.Row
        self.assertIsNone(db.execute("SELECT relay_fb_since FROM device WHERE id=1").fetchone()[0])
        db.close()

    def test_relay_fallback_only_for_cn_direct_with_live_relay(self):
        """不在国内、勾了中转、机主没有中转机（或中转机掉线）的板子都不兜底；中转机掉线时已在兜底的清掉。"""
        relay_ip = "203.0.113.50"
        db = sqlite3.connect(self.path); db.row_factory = sqlite3.Row
        db.execute("UPDATE device SET sip_endpoint='1101',egress_cc='CA',sip_up=0,sip_host=? WHERE id=1",
                   (server.VOICE_ROUTES["us1"],))
        db.commit()
        self.assertFalse(server.check_relay_fallback(db, 1, now=1000))
        self.assertFalse(server.check_relay_fallback(db, 1, now=2000))       # 加拿大：不兜底
        db.execute("UPDATE device SET egress_cc='CN' WHERE id=1")
        self.assertFalse(server.check_relay_fallback(db, 1, now=3000))
        self.assertFalse(server.check_relay_fallback(db, 1, now=4000))       # 没有中转机：不兜底
        db.commit(); db.close()
        self.assertEqual(self.relay_map(relay_ip, self.app_token)[0], 200)
        owner = self.owner_of(1)
        db = sqlite3.connect(self.path); db.row_factory = sqlite3.Row
        server.check_relay_fallback(db, 1, now=5000)
        self.assertTrue(server.check_relay_fallback(db, 1, now=5181))
        server.RELAYS[owner]["seen"] -= server.RELAY_DOWN_AFTER + 1          # 中转机掉线：清掉兜底
        self.assertTrue(server.check_relay_fallback(db, 1, now=5200))
        self.assertIsNone(db.execute("SELECT relay_fb_since FROM device WHERE id=1").fetchone()[0])
        db.close()

    def test_home_firmware_defaults_to_hk_direct(self):
        """有香港节点时，家用烧录包第一次上线默认选香港直连（不再默认勾中转）；用户设过的不改。"""
        from unittest import mock
        routes = dict(server.VOICE_ROUTES, hk="hk.example.test")
        with mock.patch.object(server, "VOICE_ROUTES", routes):
            db = sqlite3.connect(self.path)
            db.execute("UPDATE device SET sip_endpoint='1101' WHERE id=1")
            db.commit(); db.close()
            body = self.call("device/poll", {"ready": True, "relay_default": 1}, token=self.legacy_token)[1]
            self.assertEqual(body["sip_server"], "hk.example.test")
            row = sqlite3.connect(self.path).execute("SELECT sip_server,voice_relay FROM device WHERE id=1").fetchone()
            self.assertEqual(row, ("hk.example.test", 0))
            self.call("devices/1/route", {"route": "us2"})
            self.call("device/poll", {"ready": True, "relay_default": 1}, token=self.legacy_token)
            row = sqlite3.connect(self.path).execute("SELECT sip_server FROM device WHERE id=1").fetchone()
            self.assertEqual(row[0], "node2.example.test")

    def test_relay_default_failure_retries_later(self):
        """自动勾的中转 3 分钟没注册上：退回「没设置过」、不推提醒；一小时内不再自动勾，过了再试。"""
        relay_ip = "203.0.113.50"
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET sip_endpoint='1101' WHERE id=1")
        db.commit(); db.close()
        self.assertEqual(self.relay_map(relay_ip, self.app_token)[0], 200)
        db = sqlite3.connect(self.path); db.row_factory = sqlite3.Row
        self.assertTrue(server.apply_relay_default(db, 1, {"relay_default": 1}, now=1000))
        db.execute("UPDATE device SET sip_up=0,sip_host=? WHERE id=1", (relay_ip,))
        self.assertIsNone(server.check_route_switch(db, 1, now=1000))
        self.assertIsNone(server.check_route_switch(db, 1, now=1000 + server.ROUTE_SWITCH_TIMEOUT + 1))   # 不推提醒
        row = db.execute("SELECT voice_relay,route_failed,route_failed_at FROM device WHERE id=1").fetchone()
        self.assertEqual((row["voice_relay"], row["route_failed"]), (None, "中转"))
        failed_at = row["route_failed_at"]
        self.assertFalse(server.apply_relay_default(db, 1, {"relay_default": 1}, now=failed_at + 60))
        self.assertTrue(server.apply_relay_default(db, 1, {"relay_default": 1}, now=failed_at + server.RELAY_DEFAULT_RETRY + 1))
        self.assertEqual(db.execute("SELECT voice_relay FROM device WHERE id=1").fetchone()[0], 1)
        db.close()

    def test_first_version_cn_route_migrates(self):
        """老配置：site_config 写死的中转机迁成管理员的中转机；第一版的 cn 线路（sip_server=中转 IP）改成「香港 + 勾中转」。"""
        from unittest import mock
        routes = dict(server.VOICE_ROUTES, hk="hk.example.test")
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET sip_server='203.0.113.50' WHERE id=1")
        has_admin = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()
        if not has_admin:
            db.execute("INSERT INTO users(email,password_hash,role,created_at,disabled) VALUES('a@example.test','x','admin',0,0)")
        db.commit(); db.close()
        with mock.patch.object(server, "VOICE_ROUTES", routes), \
                mock.patch.dict(server.SITE, {"voice_relay": {"host": "203.0.113.50"}}):
            server.init(self.path)
        db = sqlite3.connect(self.path)
        self.assertEqual(db.execute("SELECT sip_server,voice_relay FROM device WHERE id=1").fetchone(),
                         ("hk.example.test", 1))
        self.assertEqual(db.execute("SELECT host FROM relay").fetchone(), ("203.0.113.50",))
        db.close()

    def db_row(self):
        db = sqlite3.connect(self.path); db.row_factory = sqlite3.Row
        return db

    def test_route_test_report(self):
        """板子上报线路测速：存下来，设备列表给出丢包、延迟和 0–100 分；坏数据拒收。"""
        item = lambda: next(x for x in self.call("devices")[1]["items"] if x["id"] == 1)
        self.assertIsNone(item()["route_test"])
        report = lambda body: self.call("device/route-test", body, token=self.legacy_token)[0]
        self.assertEqual(report({"sip_host": "node2.example.test", "net": "usb", "sent": 20, "received": 20,
                                 "avg": 60, "max": 90}), 200)
        test = item()["route_test"]
        self.assertEqual((test["route"], test["net"], test["loss"], test["avg"], test["score"]), ("us2", "usb", 0.0, 60, 100))
        self.assertEqual(report({"sip_host": "voip.example.test", "net": "cellular", "sent": 20, "received": 18,
                                 "avg": 240, "max": 900}), 200)
        test = item()["route_test"]
        self.assertEqual((test["route"], test["loss"], test["score"]), ("us1", 10.0, 20))
        self.assertEqual(report({"sip_host": "voip.example.test", "net": "cellular", "sent": 20, "received": 0}), 200)
        self.assertEqual(item()["route_test"]["score"], 0)
        for bad in ({"sip_host": "x", "net": "usb", "sent": 0, "received": 0},
                    {"sip_host": "x", "net": "usb", "sent": 5, "received": 6},
                    {"sip_host": "x", "net": "radio", "sent": 5, "received": 5},
                    {"sip_host": "x", "net": "usb", "sent": 5, "received": 5, "avg": "fast"},
                    {"sip_host": "x", "net": "usb", "sent": 5, "received": 5, "avg": True}):
            self.assertEqual(report(bad), 400, bad)

    def test_registration_seen_in_local_asterisk(self):
        """US1 本机 Asterisk 看到网关注册：不等网关 HTTPS 上报就标成已连上；只往连上改，迟到的旧上报不打架。"""
        astdb = self.folder.name + "/astdb.sqlite3"
        adb = sqlite3.connect(astdb)
        adb.execute("CREATE TABLE astdb (key VARCHAR(256), value VARCHAR(256), PRIMARY KEY(key))")
        adb.commit()
        def contact(endpoint, expires):
            adb.execute("INSERT OR REPLACE INTO astdb VALUES (?,?)",
                        ("/registrar/contact/%s;@abc" % endpoint,
                         json.dumps({"endpoint": endpoint, "expiration_time": str(expires)})))
            adb.commit()
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET sip_endpoint='1101',sip_server='node2.example.test',sip_up=1,"
                   "sip_host='node2.example.test',sip_state_at=100 WHERE id=1")
        db.commit(); db.close()
        # 用户切回 US1：等待判定开始。
        self.assertEqual(self.call("devices/1/route", {"route": "us1"})[0], 200)
        watch = server.RegistrationWatch()
        row = lambda: self.route_row()
        with server.connect(self.path) as db:
            self.assertEqual(watch.scan(db, server.local_registrations(astdb), now=1000), [])   # 第一轮只做基准
        contact("1101", 1180)
        with server.connect(self.path) as db:
            self.assertEqual(watch.scan(db, server.local_registrations(astdb), now=1001), [1])
        state = row()
        self.assertEqual((state["sip_up"], state["sip_host"], state["route_prev"]), (1, "voip.example.test", None))
        # 网关迟到的旧上报（还没注册上）比这次注册新：听网关的，不立刻改回。
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET sip_up=0,sip_state_at=1002 WHERE id=1"); db.commit(); db.close()
        with server.connect(self.path) as db:
            self.assertEqual(watch.scan(db, server.local_registrations(astdb), now=1003), [])
        # 续注册来了：再次标成已连上。
        contact("1101", 1270)
        with server.connect(self.path) as db:
            self.assertEqual(watch.scan(db, server.local_registrations(astdb), now=1090), [1])
        # 选的不是 US1 时，US1 上残留的注册不算数。
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET sip_server='node2.example.test',sip_up=0,sip_state_at=1100 WHERE id=1")
        db.commit(); db.close()
        contact("1101", 1300)
        with server.connect(self.path) as db:
            self.assertEqual(watch.scan(db, server.local_registrations(astdb), now=1120), [])
        adb.close()
        self.assertIsNone(server.local_registrations(self.folder.name + "/missing.sqlite3"))

    def test_manual_route_test_request(self):
        """App 点「测速」：记下请求时间，15 秒内重复点不重新计时；板子 poll 时带上一次就清掉。"""
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET sip_endpoint='1101' WHERE id=1"); db.commit(); db.close()
        code, first = self.call("devices/1/route-test", {})
        self.assertEqual((code, first["ok"]), (200, True))
        code, again = self.call("devices/1/route-test", {})
        self.assertEqual(again["requested_at"], first["requested_at"])
        self.assertTrue(self.call("device/poll", {"ready": True}, token=self.legacy_token)[1].get("route_test"))
        self.assertNotIn("route_test", self.call("device/poll", {"ready": True}, token=self.legacy_token)[1])
        # 过期请求不再下发。
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET route_test_requested_at=1 WHERE id=1"); db.commit(); db.close()
        self.assertNotIn("route_test", self.call("device/poll", {"ready": True}, token=self.legacy_token)[1])
        self.assertEqual(self.call("devices/999/route-test", {})[0], 404)
        created = self.create_device()["id"]
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET sip_endpoint=NULL WHERE id=?", (created,)); db.commit(); db.close()
        self.assertEqual(self.call("devices/%d/route-test" % created, {})[0], 400)

    def test_retired_hk_route_migrates_on_start(self):
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET sip_server='retired.example.test',route_prev='198.51.100.30',"
                   "route_wait_since=1 WHERE id=1")
        db.commit(); db.close()
        server.init(self.path)
        row = self.route_row()
        self.assertEqual((row["sip_server"], row["route_prev"], row["route_wait_since"]),
                         ("voip.example.test", None, None))

    def route_row(self):
        db = sqlite3.connect(self.path); db.row_factory = sqlite3.Row
        row = dict(db.execute("SELECT * FROM device WHERE id=1").fetchone()); db.close()
        return row

    def age_route_wait(self, seconds):
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET route_wait_since=route_wait_since-? WHERE id=1", (seconds,))
        db.commit(); db.close()

    def start_route_switch(self):
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET sip_endpoint='1101' WHERE id=1")
        db.commit(); db.close()
        self.state = lambda up, host: self.call("device/sip-state", {"sip_up": up, "sip_host": host},
                                                token=self.legacy_token)
        self.state(True, "voip.example.test")
        self.assertEqual(self.call("devices/1/route", {"route": "us2"})[0], 200)

    def test_route_falls_back_when_new_route_never_registers(self):
        self.start_route_switch()
        self.state(False, "voip.example.test")     # 还没换过去（比如正在通话）：不计时
        self.assertIsNone(self.route_row()["route_wait_since"])
        self.state(False, "node2.example.test")
        self.state(False, "node2.example.test")
        self.assertEqual(self.route_row()["sip_server"], "node2.example.test")    # 时间没到不切
        self.age_route_wait(179)
        self.state(False, "node2.example.test")
        self.assertEqual(self.route_row()["sip_server"], "node2.example.test")
        self.age_route_wait(2)
        self.state(False, "node2.example.test")
        self.assertEqual(self.route_row()["sip_server"], "voip.example.test")
        item = next(x for x in self.call("devices")[1]["items"] if x["id"] == 1)
        self.assertEqual((item["route"], item["route_failed"]), ("us1", "us2"))
        # 只切回一次：原线路也连不上时不再来回切。
        self.state(False, "voip.example.test")
        self.assertIsNone(self.route_row()["route_prev"])
        self.assertIsNone(self.route_row()["route_wait_since"])

    def test_route_keeps_new_route_after_it_registers(self):
        self.start_route_switch()
        self.state(False, "node2.example.test")
        self.state(True, "node2.example.test")
        self.assertIsNone(self.route_row()["route_prev"])
        self.state(False, "node2.example.test")    # 连上之后再掉线不算切换失败
        self.assertIsNone(self.route_row()["route_wait_since"])
        self.assertEqual(self.route_row()["sip_server"], "node2.example.test")

    def test_repeated_route_selection_does_not_extend_timeout(self):
        self.start_route_switch()
        self.state(False, "node2.example.test")
        self.age_route_wait(181)
        before = self.route_row()["route_wait_since"]
        self.call("devices/1/route", {"route": "us2"})
        self.assertEqual(self.route_row()["route_wait_since"], before)
        self.state(False, "node2.example.test")
        self.assertEqual(self.route_row()["sip_server"], "voip.example.test")

    def test_route_user_switch_cancels_pending_fallback_and_notice(self):
        self.start_route_switch()
        self.state(False, "node2.example.test")
        self.assertEqual(self.call("devices/1/route", {"route": "us1"})[0], 200)
        row = self.route_row()
        self.assertEqual((row["sip_server"], row["route_prev"], row["route_wait_since"]),
                         ("voip.example.test", None, None))
        self.call("devices/1/route", {"route": "us2"})
        self.state(False, "node2.example.test")
        self.age_route_wait(200)
        self.state(False, "node2.example.test")
        self.assertEqual(self.route_row()["route_failed"], "us2")
        self.call("devices/1/route", {"route": "us2"})    # 用户再试一次：提示清掉，重新判定
        row = self.route_row()
        self.assertEqual((row["route_failed"], row["route_prev"]), (None, "voip.example.test"))

    def test_long_poll_returns_at_once_when_route_changes(self):
        def change_route():
            time.sleep(0.3)
            db = sqlite3.connect(self.path, timeout=10)
            db.execute("UPDATE device SET sip_server='node2.example.test' WHERE id=1")
            db.commit(); db.close()
        worker = threading.Thread(target=change_route)
        started = time.time()
        worker.start()
        code, data = self.call("device/poll", {"ready": True, "wait": 20}, token=self.legacy_token)
        worker.join()
        self.assertEqual((code, data["sip_server"]), (200, "node2.example.test"))
        self.assertLess(time.time() - started, 5)

    def test_poll_returns_sip_server_for_that_device_only(self):
        # 默认不干预；设了地址后只有该设备的心跳带上它。
        self.assertIsNone(self.call("device/poll", {"ready": True}, token=self.legacy_token)[1]["sip_server"])
        created = self.create_device()
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET sip_server='198.51.100.30' WHERE id=1")
        db.commit(); db.close()
        self.assertEqual(self.call("device/poll", {"ready": True}, token=self.legacy_token)[1]["sip_server"],
                         "198.51.100.30")
        self.assertIsNone(self.call("device/poll", {"ready": True}, token=created["token"])[1]["sip_server"])

    def test_reboot_request_is_delivered_once_when_idle(self):
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET seen=?,version='1.3.26' WHERE id=1", (time.time(),))
        db.commit(); db.close()
        self.assertEqual(self.call("devices/1/reboot", {})[0], 200)
        item = lambda: self.call("devices")[1]["items"][0]
        self.assertTrue(item()["reboot_pending"])
        self.assertTrue(item()["reboot_supported"])
        self.assertTrue(self.call("device/poll", {"ready": True}, token=self.legacy_token)[1]["reboot"])
        self.assertIsNone(self.call("device/poll", {"ready": True}, token=self.legacy_token)[1].get("reboot"))
        self.assertFalse(item()["reboot_pending"])

    def test_reboot_rejects_offline_old_script_and_unknown_device(self):
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET seen=0,version='1.3.26' WHERE id=1")
        db.commit(); db.close()
        self.assertEqual(self.call("devices/1/reboot", {})[0], 409)
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET seen=?,version='1.3.25' WHERE id=1", (time.time(),))
        db.commit(); db.close()
        self.assertEqual(self.call("devices/1/reboot", {})[0], 409)
        self.assertFalse(self.call("devices")[1]["items"][0]["reboot_supported"])
        self.assertIsNone(self.route_row()["reboot_requested_at"])
        self.assertEqual(self.call("devices/999/reboot", {})[0], 404)

    def test_reboot_pending_dedup_and_expiry(self):
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET seen=?,version='1.3.26',reboot_requested_at=? WHERE id=1",
                   (time.time(), time.time()))
        db.commit(); db.close()
        self.assertEqual(self.call("devices/1/reboot", {})[0], 409)    # 已请求，不重复写
        self.assertTrue(self.call("device/poll", {"ready": True}, token=self.legacy_token)[1]["reboot"])
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET reboot_requested_at=? WHERE id=1", (time.time() - 601,))
        db.commit(); db.close()
        self.assertIsNone(self.call("device/poll", {"ready": True}, token=self.legacy_token)[1].get("reboot"))
        self.assertIsNone(self.route_row()["reboot_requested_at"])

    def test_reboot_waits_while_sms_command_is_claimed(self):
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET seen=?,version='1.3.26' WHERE id=1", (time.time(),))
        db.commit(); db.close()
        item = dict(id=str(uuid.uuid4()), number="+19295550105", body="hi")
        self.assertEqual(self.call("messages", item)[0], 201)
        self.assertEqual(self.call("devices/1/reboot", {})[0], 200)
        poll = self.call("device/poll", {"ready": True}, token=self.legacy_token)[1]
        self.assertEqual(poll["command"]["id"], item["id"])
        self.assertIsNone(poll.get("reboot"))
        self.assertIsNotNone(self.route_row()["reboot_requested_at"])    # 保留到下次空闲
        self.assertTrue(self.call("device/poll", {"ready": True}, token=self.legacy_token)[1]["reboot"])

    def test_poll_delivers_sip_credentials_after_claim(self):
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET claimed=0,sip_endpoint='1101',sip_password='test-password-123' WHERE id=1")
        db.commit(); db.close()
        # 未认领：不下发（防止陌生设备提前注册）
        self.assertNotIn("sip_auth", self.call("device/poll", {"ready": True, "sip_user": ""},
                                               token=self.legacy_token)[1])
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET claimed=1 WHERE id=1")
        db.commit(); db.close()
        # 认领后设备上报空用户名：下发专属凭据
        data = self.call("device/poll", {"ready": True, "sip_user": ""}, token=self.legacy_token)[1]
        self.assertEqual(data["sip_auth"], dict(username="1101", password="test-password-123"))
        # 设备应用后再 poll：凭据照样下发（板子按 fskv 值去重，不会重建 SIP），
        # 这样换主轮换密码后只靠用户名比对也不会漏发。
        self.assertEqual(self.call("device/poll", {"ready": True, "sip_user": "1101"},
                                   token=self.legacy_token)[1]["sip_auth"],
                         dict(username="1101", password="test-password-123"))
        # 老脚本不带 sip_user：保持旧行为，不下发
        self.assertNotIn("sip_auth", self.call("device/poll", {"ready": True}, token=self.legacy_token)[1])
        # 服务器换了端点：重新下发
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET sip_endpoint='1102' WHERE id=1")
        db.commit(); db.close()
        self.assertEqual(self.call("device/poll", {"ready": True, "sip_user": "1101"},
                                   token=self.legacy_token)[1]["sip_auth"]["username"], "1102")
        # 纯短信设备（没有端点/密码）：不下发
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET sip_endpoint=NULL,sip_password=NULL WHERE id=1")
        db.commit(); db.close()
        self.assertNotIn("sip_auth", self.call("device/poll", {"ready": True, "sip_user": ""},
                                               token=self.legacy_token)[1])

    def test_long_poll_returns_at_once_when_reboot_requested(self):
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET seen=?,version='1.3.26' WHERE id=1", (time.time(),))
        db.commit(); db.close()

        def request_reboot():
            time.sleep(0.3)
            db = sqlite3.connect(self.path, timeout=10)
            db.execute("UPDATE device SET reboot_requested_at=? WHERE id=1", (time.time(),))
            db.commit(); db.close()

        worker = threading.Thread(target=request_reboot)
        started = time.time()
        worker.start()
        code, data = self.call("device/poll", {"ready": True, "wait": 20}, token=self.legacy_token)
        worker.join()
        self.assertEqual(code, 200)
        self.assertTrue(data["reboot"])
        self.assertLess(time.time() - started, 5)

    def call(self, route, body=None, token=None):
        token = token or self.app_token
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

    def create_device(self, name="第二台网关", capabilities=None):
        body = {"name": name}
        if capabilities is not None:
            body["capabilities"] = capabilities
        code, data = self.call("devices", body)
        self.assertEqual(code, 201)
        return data

    # ---------------------------------------------------------------- 注册表
    def test_legacy_token_maps_to_device_one(self):
        # 旧 env 单密钥照样能鉴权，且就是设备 1（向后兼容的核心保证）。
        self.assertEqual(self.call("device/poll", {"ready": True}, token=self.legacy_token)[0], 200)
        self.assertEqual(self.call("device/poll", {"ready": True}, token=self.legacy_token)[1]["device_id"], 1)
        # 错误密钥 / App 密钥都不能冒充设备。
        self.assertEqual(self.call("device/poll", {"ready": True}, token="x" * 32)[0], 401)
        self.assertEqual(self.call("device/poll", {"ready": True}, token=self.app_token)[0], 401)

    def test_devices_listing_never_leaks_token(self):
        code, data = self.call("devices")
        self.assertEqual(code, 200)
        self.assertEqual([item["id"] for item in data["items"]], [1])
        first = data["items"][0]
        self.assertEqual(first["name"], "SIM1")
        self.assertTrue(first["is_default"])
        self.assertEqual(first["capabilities"], ["sms", "voice", "recording"])
        self.assertNotIn("token", first)             # 凭据绝不出现
        self.assertNotIn("token", json.dumps(data))  # 兜底：整个响应里都不该有 token 字样

    def test_status_keeps_legacy_fields_and_adds_devices(self):
        created = self.create_device(name="厨房")
        code, data = self.call("status")
        self.assertEqual(code, 200)
        # 旧字段一字不少（旧 App 兼容）
        for key in ("mode", "device_connected", "sms_enabled", "calls_enabled", "transcription_enabled", "sim_mcc"):
            self.assertIn(key, data)
        # 新字段只增不改
        self.assertEqual([item["id"] for item in data["devices"]], [1, created["id"]])

    def test_create_device_returns_working_token_once(self):
        created = self.create_device(name="客厅网关", capabilities=["sms", "voice"])
        self.assertEqual(created["capabilities"], ["sms", "voice"])
        self.assertGreaterEqual(len(created["token"]), 32)
        # 新设备用自己的 token 就能鉴权，且解析出的正是它自己。
        code, data = self.call("device/poll", {"ready": True}, token=created["token"])
        self.assertEqual(code, 200)
        self.assertEqual(data["device_id"], created["id"])
        # 再次列出设备时不再返回 token。
        self.assertNotIn("token", json.dumps(self.call("devices")[1]))

    def test_create_device_validation(self):
        self.assertEqual(self.call("devices", {"name": ""})[0], 400)
        self.assertEqual(self.call("devices", {"name": "x" * 41})[0], 400)
        self.assertEqual(self.call("devices", {"name": "ok", "capabilities": ["BAD!"]})[0], 400)
        self.assertEqual(self.call("devices", {"name": "ok", "capabilities": []})[0], 400)

    def test_rename_device(self):
        created = self.create_device(name="旧名")
        self.assertEqual(self.call(f"devices/{created['id']}", {"name": "新名"})[0], 200)
        names = {item["id"]: item["name"] for item in self.call("devices")[1]["items"]}
        self.assertEqual(names[created["id"]], "新名")
        self.assertEqual(self.call("devices/999999", {"name": "x"})[0], 404)

    def claim_code_for(self, device_id):
        """测试辅助：poll 一次后从库里读出这台设备的当前认领码。"""
        with server.connect(self.path) as db:
            row = db.execute("SELECT claim_code FROM device WHERE id=?", (device_id,)).fetchone()
        return row["claim_code"] if row else None

    def test_claim_binds_by_imei_and_number(self):
        # 未认领的设备（已上报 IMEI + 手机号）用「IMEI + 手机号」认领后才成为一张 SIM。
        # 未认领设备必须再提供 6 位一次性认领码（串口日志里看到的）。
        import time as _t
        imei = "860000000000050"
        with server.connect(self.path) as db:
            db.execute("INSERT INTO device(seen, imei, own, claimed, capabilities) VALUES(?,?,?,0,?)",
                       (_t.time(), imei, "+19055550102", "sms,voice"))
            db.commit()
        # 认领前不出现在 SIM 列表里
        self.assertNotIn(imei, [i["imei"] for i in self.call("devices")[1]["items"]])
        # 号码不匹配 → 拒绝
        self.assertEqual(self.call("devices/claim", {"imei": imei, "number": "+19055550103"})[0], 404)
        # IMEI 不存在 → 拒绝
        self.assertEqual(self.call("devices/claim", {"imei": "000000000000000", "number": "+19055550102"})[0], 404)
        # IMEI 格式非法 → 400
        self.assertEqual(self.call("devices/claim", {"imei": "123", "number": "+19055550102"})[0], 400)
        # 号码格式非法 → 400
        self.assertEqual(self.call("devices/claim", {"imei": imei, "number": "1905"})[0], 400)
        # 缺少认领码 → 400
        self.assertEqual(self.call("devices/claim", {"imei": imei, "number": "+19055550102"})[0], 400)
        # 心跳上报 claim_code_hash → 服务端发码（设备 2 是未认领设备）
        with server.connect(self.path) as db:
            db.execute("UPDATE device SET id=2 WHERE imei=?", (imei,))
            db.commit()
        self.call("device/poll", {"ready": True, "imei": imei,
                                  "claim_code_hash": hashlib.sha256(b"123456").hexdigest()},
                  token=self.legacy_token)
        code = self.claim_code_for(2)
        self.assertIsNotNone(code)
        # 错误认领码 → 404
        self.assertEqual(self.call("devices/claim", {"imei": imei, "number": "+19055550102", "code": "999999"})[0], 404)
        # 正确认领 → 200，并出现在 SIM 列表里，名字是 SIM{id}
        code, data = self.call("devices/claim", {"imei": imei, "number": "+19055550102", "code": code})
        self.assertEqual(code, 200)
        self.assertTrue(data["name"].startswith("SIM"))
        self.assertIn(imei, [i["imei"] for i in self.call("devices")[1]["items"]])
        # 认领后码被清空（防重放）
        self.assertIsNone(self.claim_code_for(2))

    def test_claim_with_imei_last4_and_optional_number(self):
        # 扫码添加：验证码 = IMEI 后 4 位；手机号选填（没插卡、读不出号码的板子也能加）。
        import time as _t
        imei, nocard = "860000000000061", "860000000000072"
        with server.connect(self.path) as db:
            db.execute("INSERT INTO device(seen, imei, own, claimed, capabilities) VALUES(?,?,?,0,?)",
                       (_t.time(), imei, "+19055550104", "sms,voice"))
            db.execute("INSERT INTO device(seen, imei, own, claimed, capabilities) VALUES(?,?,NULL,0,?)",
                       (_t.time(), nocard, "sms,voice"))
            db.commit()
        # 后 4 位不对 → 404；5 位 → 400；不给验证码 → 400
        self.assertEqual(self.call("devices/claim", {"imei": imei, "code": "0062"})[0], 404)
        self.assertEqual(self.call("devices/claim", {"imei": imei, "code": "00061"})[0], 400)
        self.assertEqual(self.call("devices/claim", {"imei": imei})[0], 400)
        # 填了手机号但不一致 → 仍然拒绝
        self.assertEqual(self.call("devices/claim", {"imei": imei, "number": "+19055550199", "code": "0061"})[0], 404)
        # 没上报号码的设备，填了号码 → 拒绝；不填 → 能加
        self.assertEqual(self.call("devices/claim", {"imei": nocard, "number": "+19055550104", "code": "0072"})[0], 404)
        code, data = self.call("devices/claim", {"imei": nocard, "number": "", "code": "0072"})
        self.assertEqual(code, 200)
        # 不填号码 + 正确后 4 位 → 能加
        self.assertEqual(self.call("devices/claim", {"imei": imei, "code": "0061"})[0], 200)
        imeis = [i["imei"] for i in self.call("devices")[1]["items"]]
        self.assertIn(imei, imeis)
        self.assertIn(nocard, imeis)

    def test_claim_last4_rejects_offline_or_owned_device(self):
        # 后 4 位谁都猜得到，所以「30 分钟内在线」和「无主」这两道仍然必须挡住。
        import time as _t
        offline, owned = "860000000000083", "860000000000094"
        with server.connect(self.path) as db:
            other = 999  # 别的账户
            db.execute("INSERT INTO device(seen, imei, claimed, capabilities) VALUES(?,?,0,?)",
                       (_t.time() - 3600, offline, "sms,voice"))
            db.execute("INSERT INTO device(seen, imei, claimed, owner_id, capabilities) VALUES(?,?,1,?,?)",
                       (_t.time(), owned, other, "sms,voice"))
            db.commit()
        self.assertEqual(self.call("devices/claim", {"imei": offline, "code": "0083"})[0], 404)
        self.assertEqual(self.call("devices/claim", {"imei": owned, "code": "0094"})[0], 404)

    def test_first_physical_device_takes_over_placeholder_sim1(self):
        # 全新库：设备 1 是「装完没人用过」的占位行。第一台真机按 IMEI
        # 上报 → **接管设备 1**：就是 SIM1、端点 1001（与 pjsip.conf / 安装器打印的凭据一致），装完即用。
        # 旧代码无条件 INSERT 新行 → 第一台真机被记成 SIM2，且没有能力、没有 SIP 端点。
        other = self.call("device/poll", {"ready": True, "imei": "860000000000001", "own": "+19055550100"},
                          token=self.legacy_token)[1]
        self.assertEqual(other["device_id"], 1)
        items = self.call("devices")[1]["items"]
        self.assertEqual([i["id"] for i in items], [1])
        self.assertEqual(items[0]["imei"], "860000000000001")
        self.assertEqual(items[0]["sip_endpoint"], "1001")
        self.assertEqual(items[0]["dial_prefix"], "")
        self.assertEqual(items[0]["capabilities"], ["sms", "voice", "recording"])

    def test_ota_state_reported_via_poll(self):
        # 设备心跳带 FOTA 状态：入库并随设备列表透出给 App/验收。
        code, _ = self.call("device/poll", {"ready": True, "ota_state": "checking"}, token=self.legacy_token)
        self.assertEqual(code, 200)
        items = self.call("devices")[1]["items"]
        self.assertEqual(items[0]["ota_state"], "checking")
        # 状态推进（下载完成等待安装）会被后续心跳覆盖；老设备从没上报过则为 None。
        self.call("device/poll", {"ready": True, "ota_state": "downloaded"}, token=self.legacy_token)
        self.assertEqual(self.call("devices")[1]["items"][0]["ota_state"], "downloaded")

    def test_ota_state_invalid_values_ignored(self):
        # 非法值直接忽略：不拒绝整条心跳，也不覆盖已有状态（遥测字段绝不搞坏数据面）。
        self.call("device/poll", {"ready": True, "ota_state": "up_to_date"}, token=self.legacy_token)
        for bad in ("DROP TABLE device", "Checking", "", "x" * 41, 123):
            code, _ = self.call("device/poll", {"ready": True, "ota_state": bad}, token=self.legacy_token)
            self.assertEqual(code, 200)
        self.assertEqual(self.call("devices")[1]["items"][0]["ota_state"], "up_to_date")

    def test_bind_token_from_app_wifi_setup_binds_on_poll(self):
        # 像萤石云那样配网：App 拿凭证 → 交给板子 → 板子心跳带上 → 自动绑到这个账户，同一轮就下发 SIP 凭据。
        self.call("device/poll", {"ready": True, "imei": "860000000000001"}, token=self.legacy_token)
        imei = "860000000000002"
        self.call("device/poll", {"ready": True, "imei": imei}, token=self.legacy_token)
        self.assertEqual(self.call("devices/bind_token", {"imei": "123"})[0], 400)
        code, issued = self.call("devices/bind_token", {"imei": imei})
        self.assertEqual(code, 200)
        token = issued["token"]
        # IMEI 对不上（别的板子拿到这张凭证）→ invalid，凭证作废，也不会绑
        wrong = self.call("device/poll", {"ready": True, "imei": "860000000000001", "bind_token": token},
                          token=self.legacy_token)[1]
        self.assertEqual(wrong["bind_result"], "invalid")
        again = self.call("device/poll", {"ready": True, "imei": imei, "bind_token": token, "sip_user": ""},
                          token=self.legacy_token)[1]
        self.assertEqual(again["bind_result"], "invalid")
        self.assertNotIn(imei, [i["imei"] for i in self.call("devices")[1]["items"]])
        # 新凭证 + 正确的板子 → ok，出现在列表里，同一轮带 SIP 凭据、不再发认领码
        token = self.call("devices/bind_token", {"imei": imei})[1]["token"]
        ok = self.call("device/poll", {"ready": True, "imei": imei, "bind_token": token, "sip_user": "",
                                       "claim_code_hash": hashlib.sha256(b"123456").hexdigest()},
                       token=self.legacy_token)[1]
        self.assertEqual(ok["bind_result"], "ok")
        self.assertIsNone(ok["claim_code"])
        self.assertEqual(ok["sip_auth"]["username"], "1101")
        self.assertIn(imei, [i["imei"] for i in self.call("devices")[1]["items"]])
        # 凭证只能用一次
        reused = self.call("device/poll", {"ready": True, "imei": imei, "bind_token": token},
                           token=self.legacy_token)[1]
        self.assertEqual(reused["bind_result"], "invalid")
        # 不带凭证的普通心跳 → bind_result 为空
        self.assertIsNone(self.call("device/poll", {"ready": True, "imei": imei}, token=self.legacy_token)[1]["bind_result"])

    def test_cleared_kv_board_rekeys_with_owner_bind_token(self):
        # 板子清除 KV 后换了新 key：心跳 403；机主重新配网拿的凭证随心跳带来 → 换成新 key、继续正常。
        old_key, new_key = "ab" * 32, "cd" * 32
        self.call("device/poll", {"ready": True, "imei": "860000000000001"}, token=self.legacy_token)
        imei = "860000000000002"
        self.call("device/poll", {"ready": True, "imei": imei, "device_key": old_key}, token=self.legacy_token)
        token = self.call("devices/bind_token", {"imei": imei})[1]["token"]
        self.assertEqual(self.call("device/poll", {"ready": True, "imei": imei, "device_key": old_key,
                                                   "bind_token": token}, token=self.legacy_token)[1]["bind_result"], "ok")
        # 清除 KV：新 key → 403
        self.assertEqual(self.call("device/poll", {"ready": True, "imei": imei, "device_key": new_key},
                                   token=self.legacy_token)[0], 403)
        # 别人的凭证换不了
        with server.connect(self.path) as db:
            db.execute("INSERT INTO bind_token(token_hash, owner_id, imei, created_at) VALUES(?,?,?,?)",
                       (hashlib.sha256(b"x" * 20).hexdigest(), 999, imei, __import__("time").time()))
            db.commit()
        self.assertEqual(self.call("device/poll", {"ready": True, "imei": imei, "device_key": new_key,
                                                   "bind_token": "x" * 20}, token=self.legacy_token)[0], 403)
        # 停用账户的凭证换不了
        token = self.call("devices/bind_token", {"imei": imei})[1]["token"]
        with server.connect(self.path) as db:
            db.execute("UPDATE users SET disabled=1")
            db.commit()
        self.assertEqual(self.call("device/poll", {"ready": True, "imei": imei, "device_key": new_key,
                                                   "bind_token": token}, token=self.legacy_token)[0], 403)
        with server.connect(self.path) as db:
            db.execute("UPDATE users SET disabled=0")
            db.commit()
        # 机主重新配网拿的凭证 → 换 key 成功
        token = self.call("devices/bind_token", {"imei": imei})[1]["token"]
        got = self.call("device/poll", {"ready": True, "imei": imei, "device_key": new_key, "bind_token": token},
                        token=self.legacy_token)
        self.assertEqual(got[0], 200)
        self.assertEqual(got[1]["bind_result"], "ok")
        self.assertEqual(self.call("device/poll", {"ready": True, "imei": imei, "device_key": new_key},
                                   token=self.legacy_token)[0], 200)

    def test_owner_reclaim_clears_device_key(self):
        # 4G 板 / 浏览器配网的板子清除 KV 后：机主在 App 里再次添加（验证码）→ 清掉旧 key，下次心跳绑新的。
        old_key, new_key = "ab" * 32, "cd" * 32
        self.call("device/poll", {"ready": True, "imei": "860000000000001"}, token=self.legacy_token)
        imei = "860000000000002"
        self.call("device/poll", {"ready": True, "imei": imei, "device_key": old_key}, token=self.legacy_token)
        self.assertEqual(self.call("devices/claim", {"imei": imei, "code": "0002"})[0], 200)
        self.assertEqual(self.call("device/poll", {"ready": True, "imei": imei, "device_key": new_key},
                                   token=self.legacy_token)[0], 403)
        # 设备离线很久也能做（403 的心跳不会刷新在线时间）
        with server.connect(self.path) as db:
            db.execute("UPDATE device SET seen=0 WHERE imei=?", (imei,))
            db.commit()
        self.assertEqual(self.call("devices/claim", {"imei": imei, "code": "0002"})[0], 200)
        self.assertEqual(self.call("device/poll", {"ready": True, "imei": imei, "device_key": new_key},
                                   token=self.legacy_token)[0], 200)

    def test_claim_failures_are_rate_limited(self):
        import time as _t
        imei = "860000000000061"
        with server.connect(self.path) as db:
            db.execute("INSERT INTO device(seen, imei, claimed, capabilities) VALUES(?,?,0,?)", (_t.time(), imei, "sms,voice"))
            db.commit()
        server._claim_failures.clear()
        for _ in range(server.CLAIM_FAIL_LIMIT):
            self.assertEqual(self.call("devices/claim", {"imei": imei, "code": "9999"})[0], 404)
        self.assertEqual(self.call("devices/claim", {"imei": imei, "code": "0061"})[0], 429)
        server._claim_failures.clear()
        for _ in range(server.CLAIM_FAIL_LIMIT - 1):
            self.call("devices/claim", {"imei": imei, "code": "9999"})
        # 成功一次就清零：之后再错一次不会被锁
        self.assertEqual(self.call("devices/claim", {"imei": imei, "code": "0061"})[0], 200)
        imei2 = "860000000000072"
        with server.connect(self.path) as db:
            db.execute("INSERT INTO device(seen, imei, claimed, capabilities) VALUES(?,?,0,?)", (_t.time(), imei2, "sms,voice"))
            db.commit()
        self.assertEqual(self.call("devices/claim", {"imei": imei2, "code": "9999"})[0], 404)
        self.assertEqual(self.call("devices/claim", {"imei": imei2, "code": "0072"})[0], 200)

    def test_bind_token_never_takes_someone_elses_device(self):
        self.call("device/poll", {"ready": True, "imei": "860000000000001"}, token=self.legacy_token)
        imei = "860000000000002"
        self.call("device/poll", {"ready": True, "imei": imei}, token=self.legacy_token)
        with server.connect(self.path) as db:
            db.execute("UPDATE device SET owner_id=999, claimed=1 WHERE imei=?", (imei,))
            db.commit()
        token = self.call("devices/bind_token", {"imei": imei})[1]["token"]
        got = self.call("device/poll", {"ready": True, "imei": imei, "bind_token": token}, token=self.legacy_token)[1]
        self.assertEqual(got["bind_result"], "invalid")
        with server.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT owner_id FROM device WHERE imei=?", (imei,)).fetchone()[0], 999)

    def test_bind_token_expires(self):
        self.call("device/poll", {"ready": True, "imei": "860000000000001"}, token=self.legacy_token)
        imei = "860000000000002"
        self.call("device/poll", {"ready": True, "imei": imei}, token=self.legacy_token)
        token = self.call("devices/bind_token", {"imei": imei})[1]["token"]
        with server.connect(self.path) as db:
            db.execute("UPDATE bind_token SET created_at=created_at-?", (server.BIND_TOKEN_TTL + 1,))
            db.commit()
        got = self.call("device/poll", {"ready": True, "imei": imei, "bind_token": token}, token=self.legacy_token)[1]
        self.assertEqual(got["bind_result"], "invalid")
        self.assertNotIn(imei, [i["imei"] for i in self.call("devices")[1]["items"]])

    def test_second_physical_device_gets_route_then_claims(self):
        # 设备 1 已被第一台真机占用 → 第二台新 IMEI 另建一行：认领前不出现在 SIM 列表里，
        # 但能力与语音路由在**发现时**就按规则补齐，认领后不用手工改库。
        self.call("device/poll", {"ready": True, "imei": "860000000000001"}, token=self.legacy_token)
        other = self.call("device/poll", {"ready": True, "imei": "860000000000002", "own": "+19055550101"},
                          token=self.legacy_token)[1]
        self.assertEqual(other["device_id"], 2)
        with server.connect(self.path) as db:
            row = db.execute("SELECT claimed,capabilities,sip_endpoint,dial_prefix FROM device WHERE id=2").fetchone()
        self.assertEqual(row["claimed"], 0)
        self.assertEqual(row["capabilities"], "sms,voice,recording")
        self.assertEqual((row["sip_endpoint"], row["dial_prefix"]), ("1101", "2"))
        self.assertNotIn("860000000000002", [i["imei"] for i in self.call("devices")[1]["items"]])
        # 认领（IMEI + 手机号 + 认领码）→ 成为 SIM2；能力与路由照样在（旧代码认领返回 capabilities=[]、无端点）。
        # 未认领设备必须先心跳上报 claim_code_hash 拿到码。
        self.call("device/poll", {"ready": True, "imei": "860000000000002",
                                  "claim_code_hash": hashlib.sha256(b"123456").hexdigest()},
                  token=self.legacy_token)
        code2 = self.claim_code_for(2)
        self.assertIsNotNone(code2)
        code, data = self.call("devices/claim", {"imei": "860000000000002", "number": "+19055550101", "code": code2})
        self.assertEqual(code, 200)
        self.assertEqual(data["name"], "SIM2")
        self.assertEqual(data["capabilities"], ["sms", "voice", "recording"])
        self.assertEqual((data["sip_endpoint"], data["dial_prefix"]), ("1101", "2"))
        self.assertIn("860000000000002", [i["imei"] for i in self.call("devices")[1]["items"]])

    def test_device_identity_from_discovery_to_receipt(self):
        """ 跨步骤集成：同一台真机（共享密钥）从「发现 → 认领 →
        领命令 → 提交回执 → 上报短信/来电」必须**全程算同一台设备**，队列能继续；伪造别人身份仍 403。

        原来「按 IMEI 认设备」只在 poll 里生效：poll 认出设备 2，result/incoming 却按共享密钥算成
        设备 1 —— 设备发现、回执归属两个单测各自通过，组合起来在真机上仍然失败。这个用例专门堵它。
        """
        # 第一台真机先占用设备 1（否则新 IMEI 会接管占位行 1，见上一个用例）。
        self.call("device/poll", {"ready": True, "imei": "860000000000001"}, token=self.legacy_token)
        device2 = "860000000000002"
        poll = self.call("device/poll", {"ready": True, "imei": device2, "own": "+19055550101"},
                         token=self.legacy_token)[1]
        self.assertEqual(poll["device_id"], 2)
        # 未认领设备必须先心跳上报 claim_code_hash 拿到码。
        self.call("device/poll", {"ready": True, "imei": device2,
                                  "claim_code_hash": hashlib.sha256(b"123456").hexdigest()},
                  token=self.legacy_token)
        code2 = self.claim_code_for(2)
        self.assertIsNotNone(code2)
        self.assertEqual(self.call("devices/claim", {"imei": device2, "number": "+19055550101", "code": code2})[0], 200)
        # ① App 指定用 SIM2 发短信 → 只有这台设备领得到。
        item = dict(id=str(uuid.uuid4()), number="+19295550105", body="hi", device_id=2)
        self.assertEqual(self.call("messages", item)[0], 201)
        claimed = self.call("device/poll", {"ready": True, "imei": device2}, token=self.legacy_token)[1]["command"]
        self.assertEqual((claimed["id"], claimed["device_id"]), (item["id"], 2))
        # ② 同一台设备提交自己的回执 → 200（旧代码 403「这条命令不属于这台设备」→ Lua 保留 pending
        #    一直重试，下发队列卡死）。
        self.assertEqual(self.call("device/result", {"id": item["id"], "status": "submitted", "imei": device2},
                                   token=self.legacy_token)[0], 200)
        # ③ 伪造：设备 2 拿**自己的 IMEI** 去回设备 1 的命令 → 仍 403，且原状态不变。
        stolen = dict(id=str(uuid.uuid4()), number="+19295550105", body="hi", device_id=1)
        self.assertEqual(self.call("messages", stolen)[0], 201)
        self.assertEqual(self.call("device/poll", {"ready": True}, token=self.legacy_token)[1]["command"]["id"],
                         stolen["id"])   # 设备 1（不带 IMEI 的老路径）领走了它
        self.assertEqual(self.call("device/result", {"id": stolen["id"], "status": "submitted", "imei": device2},
                                   token=self.legacy_token)[0], 403)
        # ④ 收短信、来电事件都记到设备 2（旧代码一律记到设备 1）。
        sms = dict(id="sms:1", number="+14165550001", body="你好", source_time="2026-10-19 10:00", imei=device2)
        self.assertEqual(self.call("device/incoming", sms, token=self.legacy_token)[0], 200)
        call = dict(id="call:1", number="+14165550002", state="missed",
                    source_time="2026-10-19 10:01", imei=device2)
        self.assertEqual(self.call("device/call", call, token=self.legacy_token)[0], 200)
        with server.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT status FROM messages WHERE id=?", (item["id"],)).fetchone()["status"],
                             "submitted")
            self.assertEqual(db.execute("SELECT status FROM messages WHERE id=?", (stolen["id"],)).fetchone()["status"],
                             "dispatching")   # 伪造的那次没得逞，还停在设备 1 的发送队列里
            self.assertEqual(db.execute("SELECT device_id FROM messages WHERE id=?", ("device:2:sms:1",)).fetchone()["device_id"], 2)
            self.assertEqual(db.execute("SELECT device_id FROM calls WHERE id=?", ("device:2:call:1",)).fetchone()["device_id"], 2)
        # ⑤ 队列继续：设备 2 的名下已经空队列（没有被别人的命令堵住），设备 1 的仍在等设备 1 回执。
        self.assertIsNone(self.call("device/poll", {"ready": True, "imei": device2}, token=self.legacy_token)[1]["command"])
        self.assertIsNone(self.call("device/poll", {"ready": True}, token=self.legacy_token)[1]["command"])

    def test_device_imei_of_other_device_is_rejected(self):
        # 【伪造身份】API/手工建的专属 token 设备不是实体板，不能登记 IMEI。
        first = self.create_device("A")
        second = self.create_device("B")
        self.assertEqual(self.call("device/poll", {"ready": True, "imei": "860000000000001"},
                                   token=first["token"])[0], 200)
        self.assertEqual(self.call("device/poll", {"ready": True, "imei": "860000000000001"},
                                   token=second["token"])[0], 200)
        with server.connect(self.path) as db:
            self.assertIsNone(db.execute("SELECT imei FROM device WHERE id=?", (first["id"],)).fetchone()["imei"])
            self.assertIsNone(db.execute("SELECT imei FROM device WHERE id=?", (second["id"],)).fetchone()["imei"])
        # 实体板走共享密钥：未认领行可以首次补登记 IMEI。
        self.assertEqual(self.call("device/poll", {"ready": True, "imei": "860000000000002"},
                                   token=self.legacy_token)[0], 200)
        with server.connect(self.path) as db:
            owner = db.execute("SELECT id FROM device WHERE imei=?", ("860000000000002",)).fetchone()
        self.assertIsNotNone(owner)
        # 别的专属 token 设备再报同一个 IMEI → 403（不能借 IMEI 冒名顶替）。
        self.assertEqual(self.call("device/poll", {"ready": True, "imei": "860000000000002"},
                                   token=second["token"])[0], 403)
        # 手工建行时带 IMEI → 400（IMEI 只能由设备上报）。
        self.assertEqual(self.call("devices", {"name": "C", "imei": "860000000000003"})[0], 400)

    def test_release_clears_runtime_and_keeps_sip_for_reclaim(self):
        with server.connect(self.path) as db:
            before = db.execute("SELECT sip_endpoint,sip_password FROM device WHERE id=1").fetchone()
            old = before["sip_password"]
            self.assertTrue(before["sip_endpoint"])
            db.execute("UPDATE device SET quiet_state='{}', quiet_fly=1, ota_state='installing', "
                       "update_requested_at=1, reboot_requested_at=1, net_cmd='{}', "
                       "device_key_hash='old', voice_relay=1 WHERE id=1")
            db.commit()
        self.assertEqual(self.call("devices/1/remove", {"mode": "unbind"})[0], 200)
        with server.connect(self.path) as db:
            row = db.execute("SELECT claimed,owner_id,sip_password,quiet_state,quiet_fly,ota_state,"
                             "update_requested_at,reboot_requested_at,net_cmd,device_key_hash,voice_relay "
                             "FROM device WHERE id=1").fetchone()
        self.assertEqual(row["claimed"], 0)
        self.assertIsNone(row["owner_id"])
        # 重烧清过 KV 的板子换了新 key：移除后必须能重新绑上，否则永远 403、加不回来。
        self.assertIsNone(row["device_key_hash"])
        # 中转开关回到「没设置过」，新机主认领时按固件的 relay_default 重新决定。
        self.assertIsNone(row["voice_relay"])
        # 移除时不轮换（否则板子拿旧密码注册会被 fail2ban 封）；等下一次认领时再轮换。
        self.assertEqual(row["sip_password"], old)
        self.assertIsNone(row["quiet_state"])
        self.assertEqual(row["quiet_fly"], 0)
        self.assertIsNone(row["ota_state"])
        self.assertIsNone(row["update_requested_at"])
        self.assertIsNone(row["reboot_requested_at"])
        self.assertIsNone(row["net_cmd"])

    def test_receipt_is_bound_to_owning_device(self):
        # 设备 2 不能提交设备 1 的短信回执（越权 + 改别人的发送状态）。
        device2 = self.create_device("第二台网关")
        with server.connect(self.path) as db:
            db.execute("INSERT INTO messages(id,direction,number,body,status,created_at,device_id) VALUES(?,?,?,?,?,?,1)",
                       ("cmd-001", "out", "+19055550102", "hi", "dispatching", "2026-10-19T00:00:00+00:00"))
            db.execute("INSERT INTO delivery(id,claimed) VALUES(?,?)", ("cmd-001", time.time()))
            db.commit()
        # 归属方（设备 1）可以回执
        self.assertEqual(self.call("device/result", {"id": "cmd-001", "status": "submitted"},
                                   token=self.legacy_token)[0], 200)
        # 另一台设备改另一条命令（同设备 1）→ 403
        with server.connect(self.path) as db:
            db.execute("INSERT INTO messages(id,direction,number,body,status,created_at,device_id) VALUES(?,?,?,?,?,?,1)",
                       ("cmd-002", "out", "+19055550102", "hi", "dispatching", "2026-10-19T00:00:01+00:00"))
            db.execute("INSERT INTO delivery(id,claimed) VALUES(?,?)", ("cmd-002", time.time()))
            db.commit()
        self.assertEqual(self.call("device/result", {"id": "cmd-002", "status": "submitted"},
                                   token=device2["token"])[0], 403)
        with server.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT status FROM messages WHERE id=?", ("cmd-002",)).fetchone()["status"],
                             "dispatching")

    def test_delivery_report_marks_message(self):
        # 板子 2.4.24：结果带每段编号，运营商回执上来后短信变 delivered；板子重报 submitted 不能改回去。
        with server.connect(self.path) as db:
            db.execute("INSERT INTO messages(id,direction,number,body,status,created_at,device_id) VALUES(?,?,?,?,?,?,1)",
                       ("cmd-dr", "outbound", "95533", "88#88", "dispatching", "2026-12-08T00:00:00+00:00"))
            db.execute("INSERT INTO delivery(id,claimed) VALUES(?,?)", ("cmd-dr", time.time()))
            db.commit()
        self.assertEqual(self.call("device/result", {"id": "cmd-dr", "status": "submitted", "refs": [12]},
                                   token=self.legacy_token)[0], 200)
        self.assertEqual(self.call("device/report", {"ref": 12, "st": 0, "st_str": "SUCCESS", "phone": "95533"},
                                   token=self.legacy_token)[0], 200)
        self.assertEqual(self.call("device/report", {"ref": "x", "st": 0}, token=self.legacy_token)[0], 400)
        self.assertEqual(self.call("device/result", {"id": "cmd-dr", "status": "submitted", "refs": [12]},
                                   token=self.legacy_token)[0], 200)
        with server.connect(self.path) as db:
            row = db.execute("SELECT status, delivered_at FROM messages WHERE id=?", ("cmd-dr",)).fetchone()
        self.assertEqual(row["status"], "delivered")
        self.assertIsNotNone(row["delivered_at"])

    # ------------------------------------------------------------ 每设备凭据
    def test_device_token_isolation(self):
        first = self.create_device(name="A")
        second = self.create_device(name="B")
        # 用 A 的 token 永远只解析出 A；B 的 token 只解析出 B。
        self.assertEqual(self.call("device/poll", {"ready": True}, token=first["token"])[1]["device_id"], first["id"])
        self.assertEqual(self.call("device/poll", {"ready": True}, token=second["token"])[1]["device_id"], second["id"])

    # -------------------------------------------------------- 数据面按设备
    def test_incoming_sms_tagged_with_device(self):
        second = self.create_device(name="B")
        body = dict(id="sms:1", number="+14165550001", body="你好", source_time="2026-10-17 10:00")
        self.assertEqual(self.call("device/incoming", body, token=second["token"])[0], 200)
        items = self.call("sync?after=0")[1]["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["device_id"], second["id"])
        # 事件 id 带设备号，避免与设备 1 的同名事件撞车；设备 1 仍用旧前缀（见 test_gateway）。
        self.assertEqual(items[0]["id"], "device:%d:sms:1" % second["id"])
        # 同一设备重复上报（幂等）不会变成两条。
        self.assertEqual(self.call("device/incoming", body, token=second["token"])[0], 200)
        self.assertEqual(len(self.call("sync?after=0")[1]["items"]), 1)

    def test_call_event_tagged_with_device(self):
        second = self.create_device(name="B")
        body = dict(id="call:1", number="9295550105", region="NANP", state="missed", source_time="2026-10-17 10:00")
        self.assertEqual(self.call("device/call", body, token=second["token"])[0], 200)
        item = self.call("calls?after=0")[1]["items"][0]
        self.assertEqual(item["device_id"], second["id"])
        self.assertEqual(item["number"], "+19295550105")

    def test_outbound_queue_partitioned_per_device(self):
        second = self.create_device(name="B")
        # App 指定用设备 2 发 → 只有设备 2 的 poll 能领到。
        item = dict(id=str(uuid.uuid4()), number="+19295550105", body="hi", device_id=second["id"])
        self.assertEqual(self.call("messages", item)[0], 201)
        self.assertIsNone(self.call("device/poll", {"ready": True}, token=self.legacy_token)[1]["command"])
        claimed = self.call("device/poll", {"ready": True}, token=second["token"])[1]["command"]
        self.assertEqual(claimed["id"], item["id"])
        self.assertEqual(claimed["device_id"], second["id"])
        # 不指定设备默认设备 1（旧 App 行为不变）。
        plain = dict(id=str(uuid.uuid4()), number="+19295550105", body="hi")
        self.assertEqual(self.call("messages", plain)[0], 201)
        self.assertEqual(self.call("device/poll", {"ready": True}, token=self.legacy_token)[1]["command"]["id"], plain["id"])
        # 指定不存在的设备 → 400。
        self.assertEqual(self.call("messages", {**plain, "id": str(uuid.uuid4()), "device_id": 999})[0], 400)

    def test_poll_stores_mnc_and_own(self):
        self.call("device/poll", {"ready": True, "mcc": "460", "mnc": "01", "own": "+8613800138000"}, token=self.legacy_token)
        first = self.call("devices")[1]["items"][0]
        self.assertEqual(first["mcc"], "460")
        self.assertEqual(first["mnc"], "01")
        self.assertEqual(first["own"], "+8613800138000")
        self.assertTrue(first["online"])   # 刚心跳过
        # 非法值一律忽略，不写坏数据。
        self.call("device/poll", {"ready": True, "mcc": "46", "mnc": "abc", "own": "12345"}, token=self.legacy_token)
        first = self.call("devices")[1]["items"][0]
        self.assertEqual(first["mcc"], "460")
        self.assertEqual(first["mnc"], "01")
        self.assertEqual(first["own"], "+8613800138000")

    def test_long_poll_waits_then_returns_empty(self):
        old_step = server.POLL_WAIT_STEP
        server.POLL_WAIT_STEP = 0.05
        try:
            started = time.time()
            code, data = self.call("device/poll", {"ready": True, "wait": 1}, token=self.legacy_token)
            self.assertEqual(code, 200)
            self.assertIsNone(data["command"])
            self.assertGreaterEqual(time.time() - started, 0.9)   # 没有任务时确实挂住了
        finally:
            server.POLL_WAIT_STEP = old_step

    def test_long_poll_returns_queued_command_immediately(self):
        item = dict(id=str(uuid.uuid4()), number="+19295550105", body="hi", device_id=1)
        self.assertEqual(self.call("messages", item)[0], 201)
        started = time.time()
        command = self.call("device/poll", {"ready": True, "wait": 25}, token=self.legacy_token)[1]["command"]
        self.assertEqual(command["id"], item["id"])
        self.assertLess(time.time() - started, 2)                 # 有任务不等

    def test_long_poll_ignores_bad_wait(self):
        started = time.time()
        for wait in (True, "25", -3, 0):
            self.assertIsNone(self.call("device/poll", {"ready": True, "wait": wait}, token=self.legacy_token)[1]["command"])
        self.assertLess(time.time() - started, 2)

    # ------------------------------------------------------ 语音端点（Asterisk 多设备 SIP）
    def test_sip_endpoint_assignment(self):
        # 设备 1 沿用原来的端点 1001，且**不带**拨号前缀（老 App 的拨法不变）。
        first = self.call("devices")[1]["items"][0]
        self.assertEqual(first["sip_endpoint"], "1001")
        self.assertEqual(first["dial_prefix"], "")
        # 带语音能力的新网关按槽位分配端点 + 前缀（与服务端常量、Asterisk 配置三者一致）。
        voice2 = self.create_device(name="语音2", capabilities=["sms", "voice"])
        self.assertEqual((voice2["sip_endpoint"], voice2["dial_prefix"]), ("1101", "2"))
        voice3 = self.create_device(name="语音3", capabilities=["voice"])
        self.assertEqual((voice3["sip_endpoint"], voice3["dial_prefix"]), ("1102", "3"))
        # 纯短信网关不分配端点（不必注册 SIP）。
        sms = self.create_device(name="短信网关", capabilities=["sms"])
        self.assertIsNone(sms["sip_endpoint"])
        self.assertEqual(sms["dial_prefix"], "")
        # 槽位按 1101~1107 顺序分配（最多 8 台蜂窝网关：1001 + 1101~1107）。
        # 老前缀 2~8 在拨号计划里固定表示设备 2~8：设备号对不上（中间插了一台纯短信网关）就用「9<设备号>」。
        voice4 = self.create_device(name="语音4", capabilities=["voice"])
        self.assertEqual((voice4["sip_endpoint"], voice4["dial_prefix"]), ("1103", "9%d" % voice4["id"]))
        for n, ep in enumerate(("1104", "1105", "1106", "1107"), start=5):
            dev = self.create_device(name="语音%d" % n, capabilities=["voice"])
            self.assertEqual((dev["sip_endpoint"], dev["dial_prefix"]), (ep, "9%d" % dev["id"]))
        # 【R3 扩容】1101~1107 用完后继续从 1108 分配（池到 1199 + 1300~1999），
        # 前缀改用「9<设备号>」——端点全局分配后与设备号已无公式关系，拨号时由 AGI 反查端点。
        voice9 = self.create_device(name="语音9", capabilities=["voice"])
        self.assertEqual((voice9["sip_endpoint"], voice9["dial_prefix"]), ("1108", "9%d" % voice9["id"]))
        # 新端点的 SIP 凭据只在创建时回一次（填进设备 config.lua），之后任何列表都不再出现。
        self.assertEqual(voice9["sip_username"], "1108")
        self.assertTrue(voice9["sip_password"])
        # 列表里能看到 dial_prefix（App 靠它拨号），且**没有** SIP 密码这类字段。
        items = {d["id"]: d for d in self.call("devices")[1]["items"]}
        self.assertEqual(items[voice2["id"]]["dial_prefix"], "2")
        self.assertNotIn("password", json.dumps(items))
        self.assertNotIn("secret", json.dumps(items))


    def test_tg_card_names_gateway_only_when_multiple(self):
        # 单设备：卡片里**不能**出现「网关：」这一行（与用户习惯的那版一字不差）。
        with server.connect(self.path) as db:
            self.assertEqual(server.relay_gateway(db, 1), "")
            single = server.sms_telegram_text("+1", "hi", "t", "+2", server.device_info_line({}), server.relay_gateway(db, 1))
        self.assertNotIn("SIM：", single)
        self.assertEqual(single.split("\n")[3], "发送号码：+1")
        # 两台网关：卡片多一行「网关：名字」，且「新短信」与「发送号码」之间仍恰好一行。
        created = self.create_device(name="第二台")
        with server.connect(self.path) as db:
            # 【安全 2026-11-02】多设备时 SIM 行带稳定设备 id（同名 SIM 的 TG 回复才能精确路由）。
            self.assertEqual(server.relay_gateway(db, 1), "SIM1（#1）")
            self.assertEqual(server.relay_gateway(db, created["id"]), "第二台（#%d）" % created["id"])
            multi = server.sms_telegram_text("+1", "hi", "t", "+2", server.device_info_line({}),
                                             server.relay_gateway(db, created["id"]))
        lines = multi.split("\n")
        self.assertEqual(lines[1], "SIM：第二台（#%d）" % created["id"])
        self.assertEqual(lines[3], "")
        self.assertEqual(lines[4], "发送号码：+1")
        self.assertEqual(server.call_telegram_text("+1", "missed", "t", "+2", "", "第二台").split("\n")[1], "SIM：第二台")
        self.assertEqual(server.keepalive_telegram_text("#ALIVE", {"own": "+1"}, "第二台"),
                         "🔔 设备在线（按键确认）\nSIM：第二台\n本机号码: +1")


class DeviceSettingsTests(unittest.TestCase):
    """ /v1/devices/{id}/settings 与「按网关覆盖设置」。"""

    def setUp(self):
        server._claim_failures.clear()  # 认领失败计数是进程级的，每个用例从零开始
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name) / "voice"
        self.root.mkdir()
        self.path = self.folder.name + "/test.sqlite3"
        server.init(self.path)
        server.register_legacy_device(self.path, "d" * 32)
        voice_storage.init(str(self.root), server.DEFAULTS)
        self.api = server.handler(self.path, "a" * 32, "d" * 32, None, str(self.root))

    def tearDown(self):
        self.folder.cleanup()

    def call(self, route, body=None, token="a" * 32):
        payload = json.dumps(body).encode() if body is not None else b""
        raw = (f"{'POST' if body is not None else 'GET'} /v1/{route} HTTP/1.0\r\n"
               f"Authorization: Bearer {token}\r\nContent-Length: {len(payload)}\r\n\r\n").encode() + payload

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

    def test_override_round_trip(self):
        # 默认没有覆盖 → 有效设置 == 全局设置（单设备老行为）。
        code, data = self.call("devices/1/settings")
        self.assertEqual(code, 200)
        self.assertEqual(data["overrides"], {})
        self.assertEqual(data["effective"], server.DEFAULTS)
        # 给设备 1 单独覆盖识别语言：只影响设备 1 的有效设置，全局不动。
        code, data = self.call("devices/1/settings", {"transcribe_language": "zh", "transcribe_language_used": "zh"})
        self.assertEqual(code, 200)
        self.assertEqual(data["overrides"]["transcribe_language"], "zh")
        self.assertEqual(voice_storage.settings(str(self.root))["transcribe_language"], "auto")   # 全局没被改
        self.assertEqual(voice_storage.settings_for(str(self.root), 1)["transcribe_language"], "zh")
        self.assertEqual(voice_storage.settings_for(str(self.root), 2)["transcribe_language"], "auto")
        # 未知键被丢掉而不是整条拒绝；非法取值仍然 400。
        self.assertEqual(self.call("devices/1/settings", {"nonsense": 1, "answer_delay": 10})[0], 200)
        self.assertEqual(self.call("devices/1/settings", {"answer_delay": 3})[0], 400)
        self.assertEqual(self.call("devices/1/settings", {"answer_mode": "sometimes"})[0], 400)
        # 空对象 = 清除覆盖，回到全局。
        self.assertEqual(self.call("devices/1/settings", {})[0], 200)
        self.assertEqual(voice_storage.settings_for(str(self.root), 1)["transcribe_language"], "auto")
        # 不存在的设备 / 不认识的子路径。
        self.assertEqual(self.call("devices/999/settings")[0], 404)
        self.assertEqual(self.call("devices/1/whatever")[0], 404)

    def test_device_answering_never_follows_global(self):
        """ 自动接听只按这台 SIM：全局改了也不能影响没有覆盖的设备。"""
        voice_storage.save_settings(str(self.root),
                                    {**server.DEFAULTS, "answer_mode": "immediate",
                                     "answer_delay": 10, "recording": "all"})
        for device in (1, 2):
            effective = voice_storage.settings_for(str(self.root), device)
            self.assertEqual(effective["answer_mode"], "off")
            self.assertEqual(effective["answer_delay"], 20)
            self.assertEqual(effective["recording"], "off")
        # 只改设备 2 的接听方式，设备 1 仍然是关。
        voice_storage.save_device_settings(str(self.root), 2, {"answer_mode": "after_delay", "answer_delay": 15})
        self.assertEqual(voice_storage.settings_for(str(self.root), 2)["answer_mode"], "after_delay")
        self.assertEqual(voice_storage.settings_for(str(self.root), 1)["answer_mode"], "off")

    def test_recording_carries_device_and_worker_follows_it(self):
        import transcribe_worker
        ident2 = voice_storage.start(str(self.root), "+1", "inbound", "manual", 2)
        ident1 = voice_storage.start(str(self.root), "+1", "inbound", "manual")
        self.assertEqual(voice_storage.recording_device(str(self.root), ident2), 2)
        self.assertEqual(voice_storage.recording_device(str(self.root), ident1), 1)
        self.assertEqual(voice_storage.recording_device(str(self.root), "0" * 32), 1)   # 查不到 → 设备 1
        # 转写 worker 按「这段录音所属网关」取设置；设备 1 没覆盖时与全局完全一致（老行为不变）。
        voice_storage.save_device_settings(str(self.root), 2, {"transcribe_language_used": "zh"})
        self.assertEqual(transcribe_worker.call_settings(str(self.root), ident2)["transcribe_language_used"], "zh")
        self.assertEqual(transcribe_worker.call_settings(str(self.root), ident1),
                         voice_storage.settings(str(self.root)))


if __name__ == "__main__":
    unittest.main()
