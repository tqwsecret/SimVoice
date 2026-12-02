"""诊断日志（2.3.0 起）：App 开关、板子上传、App 查看、保留上限。"""
import io
import json
import sqlite3
import tempfile
import unittest

import device_log
import server


class DeviceLogTests(unittest.TestCase):
    def setUp(self):
        server._claim_failures.clear()
        self.folder = tempfile.TemporaryDirectory()
        self.path = self.folder.name + "/test.sqlite3"
        server.init(self.path)
        self.app_token = "a" * 32
        self.legacy_token = "d" * 32
        server.register_legacy_device(self.path, self.legacy_token)
        self.api = server.handler(self.path, self.app_token, self.legacy_token)
        self.set_version("2.3.0")

    def tearDown(self):
        self.folder.cleanup()

    def set_version(self, version):
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET version=? WHERE id=1", (version,))
        db.commit(); db.close()

    def call(self, route, body=None, token=None):
        token = token or self.app_token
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

    def poll(self):
        return self.call("device/poll", {"ready": True}, token=self.legacy_token)[1]

    def upload(self, *lines):
        return self.call("device/log", {"lines": [{"t": "11-29 02:00:00", "l": lv, "m": m} for lv, m in lines]},
                         token=self.legacy_token)

    def device(self):
        return next(x for x in self.call("devices")[1]["items"] if x["id"] == 1)

    def test_off_by_default_and_upload_dropped(self):
        self.assertTrue(self.device()["log_supported"])
        self.assertIsNone(self.device()["log_until"])
        self.assertNotIn("log", self.poll())
        code, reply = self.upload(("I", "hello"))
        self.assertEqual((code, reply["stored"], reply["keep"]), (200, 0, False))
        self.assertEqual(self.call("devices/1/logs")[1]["items"], [])

    def test_switch_on_upload_view_switch_off(self):
        code, reply = self.call("devices/1/logs", {"minutes": 30})
        self.assertEqual(code, 200)
        self.assertIsNotNone(self.device()["log_until"])
        first = self.poll()["log"]
        self.assertTrue(1790 <= first["secs"] <= 1800)
        self.assertFalse(first["now"])
        # 开着时每次 poll 都带剩余秒数（板子重启后能接着传）。
        self.assertIn("log", self.poll())
        self.assertEqual(self.upload(("I", "sip register ok"), ("W", "wifi RETRY"))[1]["stored"], 2)
        items = self.call("devices/1/logs")[1]["items"]
        self.assertEqual([x["line"] for x in items], ["wifi RETRY", "sip register ok"])
        self.assertEqual([x["line"] for x in self.call("devices/1/logs?level=W")[1]["items"]], ["wifi RETRY"])
        older = self.call("devices/1/logs?before=%d" % items[0]["id"])[1]["items"]
        self.assertEqual([x["line"] for x in older], ["sip register ok"])
        # 关：告诉板子一次 secs=0，之后不再带；上传不再收。
        self.call("devices/1/logs", {"minutes": 0})
        self.assertEqual(self.poll()["log"], {"secs": 0, "now": False})
        self.assertNotIn("log", self.poll())
        self.assertEqual(self.upload(("I", "late"))[1], {"ok": True, "stored": 0, "keep": False})

    def test_upload_now_without_switch(self):
        self.assertEqual(self.call("devices/1/logs/now", {})[0], 200)
        self.assertIsNone(self.device()["log_until"])
        self.assertEqual(self.poll()["log"], {"secs": 0, "now": True})
        self.assertNotIn("log", self.poll())     # 只送一次
        self.assertEqual(self.upload(("E", "boom"))[1]["stored"], 1)

    def test_bad_requests(self):
        self.assertEqual(self.call("devices/1/logs", {"minutes": 7})[0], 400)
        self.assertEqual(self.call("devices/1/logs", {"minutes": "30"})[0], 400)
        self.assertEqual(self.call("devices/999/logs", {"minutes": 30})[0], 404)
        self.assertEqual(self.call("devices/999/logs")[0], 404)
        self.call("devices/1/logs", {"minutes": 30})
        self.assertEqual(self.upload(("X", "bad level"))[0], 400)
        too_many = {"lines": [{"l": "I", "m": "x"}] * 61}
        self.assertEqual(self.call("device/log", too_many, token=self.legacy_token)[0], 400)

    def test_old_script_refused(self):
        self.set_version("2.2.0")
        self.assertFalse(self.device()["log_supported"])
        self.assertEqual(self.call("devices/1/logs", {"minutes": 30})[0], 409)
        self.assertEqual(self.call("devices/1/logs/now", {})[0], 409)

    def test_clear(self):
        self.call("devices/1/logs", {"minutes": 30})
        self.upload(("I", "a"))
        self.assertEqual(self.call("devices/1/logs/clear", {})[0], 200)
        self.assertEqual(self.call("devices/1/logs")[1]["items"], [])

    def test_owner_change_drops_old_logs_and_stops_upload(self):
        self.call("devices/1/logs", {"minutes": 30})
        self.upload(("I", "a"))
        db = sqlite3.connect(self.path)
        device_log.reset_owner(db, 1)
        db.commit()
        self.assertEqual(db.execute("SELECT COUNT(*) FROM device_log").fetchone()[0], 0)
        self.assertIsNone(db.execute("SELECT log_until FROM device WHERE id=1").fetchone()[0])
        db.close()
        self.upload(("I", "b"))       # 开关已关：板子缓存里的旧日志不入库
        self.assertEqual(self.call("devices/1/logs")[1]["items"], [])
        # 换过机主后老脚本（2.3.0）不认代次：不让打开（关开关仍可以）
        self.assertEqual(self.call("devices/1/logs", {"minutes": 30})[0], 409)
        self.assertEqual(self.call("devices/1/logs", {"minutes": 0})[0], 200)
        # 升级到 2.4.1 后新机主重新打开：poll 带新代次；不带代次（旧缓存 / 老脚本）的上传不存，带对代次才存
        self.set_version("2.4.1")
        self.assertEqual(self.call("devices/1/logs", {"minutes": 30})[0], 200)
        self.assertEqual(self.poll()["log"]["gen"], 1)
        self.upload(("I", "old-owner-cache"))
        self.assertEqual(self.call("devices/1/logs")[1]["items"], [])
        code, reply = self.call("device/log", {"lines": [{"l": "I", "m": "new"}], "gen": 1}, token=self.legacy_token)
        self.assertEqual(reply["stored"], 1)

    def test_retention_limits(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        device_log.set_upload(db, 1, 1440, now=1000)
        # 7 天前的删掉。
        device_log.store(db, 1, {"lines": [{"l": "I", "m": "old"}]}, now=1000)
        device_log.store(db, 1, {"lines": [{"l": "I", "m": "new"}]}, now=1000 + 3600)
        device_log.prune(db, 1, now=1000 + device_log.KEEP_SECONDS + 10)
        self.assertEqual([r[0] for r in db.execute("SELECT line FROM device_log")], ["new"])
        # 超过大小上限删最旧的。
        old_limit = device_log.KEEP_BYTES
        try:
            device_log.KEEP_BYTES = 2000
            for i in range(20):
                device_log.store(db, 1, {"lines": [{"l": "I", "m": "%02d" % i + "x" * 200}]}, now=2000)
            lines = [r[0][:2] for r in db.execute("SELECT line FROM device_log ORDER BY id")]
            self.assertLess(len(lines), 10)
            self.assertEqual(lines[-1], "19")
        finally:
            device_log.KEEP_BYTES = old_limit
        db.close()

    def test_other_owner_cannot_see(self):
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET owner_id=owner_id+100 WHERE id=1")
        db.commit(); db.close()
        # 管理员（self.call 默认是管理员）可以查看、操作别人设备的日志（2026-12-01 起管理员除代发短信外全放开）。
        self.assertEqual(self.call("devices/1/logs")[0], 200)
        self.assertEqual(self.call("devices/1/logs", {"minutes": 30})[0], 200)


if __name__ == "__main__":
    unittest.main()
