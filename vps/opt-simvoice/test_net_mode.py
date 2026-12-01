"""上网方式协议 v1（README.md 5.4）的主控侧：

- 只有上报 network_api=1 的设备才有新字段；老设备的 poll / wifi 流程完全不变；
- App 发命令 → poll 带下去，保留到设备报终态；终态后 Wi‑Fi 密码从命令里抹掉；
- 降 4G（allow→off/forbid）必须有 5 分钟内验证过的 Wi‑Fi 或桥接，或这次命令带 Wi‑Fi；
- forbid 的卡在普通设置里不能放开；卡策略按账户 + ICCID 指纹记，板子存储清空后能找回；
- 连着 Wi‑Fi 时不能远程扫描；同一时间只允许一个命令；过期命令自动结束；
- net-probe 无副作用（不更新在线时间）。
"""
import io
import json
import sqlite3
import tempfile
import time
import unittest

import net_mode
import server

REF = "0123456789abcdef0123456789abcdef"


def state(active="cellular", cell="allow", mode="auto", source="local", wifi="idle", wifi_at=None, usb="absent"):
    wifi_link = {"state": wifi}
    if wifi_at:
        wifi_link["at"] = wifi_at
    return {"active": active, "mode": mode, "cell": cell, "cell_source": source, "rev": 3,
            "links": {"wifi": wifi_link, "usb": {"state": usb}, "cellular": {"state": "up"}}}


class NetModeTests(unittest.TestCase):
    def setUp(self):
        server._claim_failures.clear()
        self.folder = tempfile.TemporaryDirectory()
        self.path = self.folder.name + "/test.sqlite3"
        server.init(self.path)
        self.app_token = "a" * 32
        self.legacy_token = "d" * 32
        server.register_legacy_device(self.path, self.legacy_token)
        self.api = server.handler(self.path, self.app_token, self.legacy_token)
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET claimed=1, seen=? WHERE id=1", (time.time(),))
        db.commit(); db.close()

    def tearDown(self):
        self.folder.cleanup()

    def call(self, route, body=None, token=None):
        token = token or self.app_token
        payload = json.dumps(body).encode() if body is not None else b""
        method = "POST" if body is not None else "GET"
        raw = (f"{method} /v1/{route} HTTP/1.0\r\nAuthorization: Bearer {token}\r\n"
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

    def poll(self, net_state=None, **extra):
        body = {"ready": True, "network_api": 1, "iccid_ref": REF, "iccid_tail": "1622",
                "net_state": net_state or state()}
        body.update(extra)
        return self.call("device/poll", body, token=self.legacy_token)

    def report(self, cmd_id, phase, **extra):
        body = {"cmd_id": cmd_id, "phase": phase}
        body.update(extra)
        return self.call("device/net-report", body, token=self.legacy_token)

    def row(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        found = db.execute("SELECT * FROM device WHERE id=1").fetchone()
        db.close()
        return found

    def test_old_device_unchanged(self):
        # 不报 network_api：没有新字段，老 wifi 下发照旧，App 看到 supported=False。
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET net_caps='wifi', wifi_ssid='A', wifi_password='12345678', wifi_rev=1 WHERE id=1")
        db.commit(); db.close()
        code, data = self.call("device/poll", {"ready": True}, token=self.legacy_token)
        self.assertEqual(code, 200)
        self.assertEqual(data["wifi"]["ssid"], "A")
        self.assertNotIn("net_cmd", data)
        self.assertEqual(self.call("devices/1/network")[1], {"supported": False})
        self.assertEqual(self.call("devices/1/network", {"mode": "wifi"})[0], 409)
        self.assertFalse(self.call("devices")[1]["items"][0]["network_api"])

    def test_state_stored_and_sanitized(self):
        bad = state()
        bad["active"] = "evil"
        bad["links"]["wifi"] = {"state": "verified", "ssid": "x" * 40, "rssi": 5, "reason": "drop table"}
        self.assertEqual(self.poll(bad)[0], 200)
        info = self.call("devices/1/network")[1]
        self.assertTrue(info["supported"])
        self.assertEqual(info["state"]["active"], "none")
        self.assertEqual(info["state"]["links"]["wifi"], {"state": "verified"})
        self.assertEqual(info["sim"], {"tail": "1622", "cell": "allow"})
        self.assertTrue(self.call("devices")[1]["items"][0]["network_api"])

    def test_apply_with_wifi_full_cycle(self):
        self.poll()
        code, data = self.call("devices/1/network", {"mode": "wifi", "cell": "off",
                                                    "wifi": {"ssid": "HJH", "password": "secret123"}})
        self.assertEqual(code, 200)
        cmd = self.poll()[1]["net_cmd"]
        self.assertEqual((cmd["kind"], cmd["mode"], cmd["cell"], cmd["rev"]), ("apply", "wifi", "off", 4))
        self.assertEqual(cmd["wifi"], {"ssid": "HJH", "password": "secret123"})
        # 进度可见；同时只能有一个命令
        self.report(cmd["id"], "checking")
        self.assertEqual(self.call("devices/1/network")[1]["command"]["phase"], "checking")
        self.assertEqual(self.call("devices/1/network/precheck", {"target": "usb"})[1]["code"], "busy")
        # 已开始的命令不能被替换
        self.assertEqual(self.call("devices/1/network/precheck", {"target": "usb", "replace": True})[0], 409)
        # 终态：命令和密码都清掉，结果可见
        self.report(cmd["id"], "done", result={"active": "wifi", "rtt_ms": 230})
        self.assertIsNone(self.row()["net_cmd"])
        self.assertNotIn("net_cmd", self.poll(state(active="wifi", cell="off", mode="wifi"))[1])
        info = self.call("devices/1/network")[1]
        self.assertEqual(info["last_result"]["phase"], "done")
        self.assertEqual(info["last_result"]["result"], {"active": "wifi", "rtt_ms": 230})
        self.assertEqual(info["sim"]["cell"], "off")

    def test_lowering_cell_needs_other_link(self):
        self.poll()
        code, data = self.call("devices/1/network", {"cell": "off"})
        self.assertEqual((code, data["code"]), (409, "need_other_link"))
        # Wi‑Fi 验证过但太旧也不行
        self.poll(state(wifi="verified", wifi_at=time.time() - 600))
        self.assertEqual(self.call("devices/1/network", {"cell": "off"})[1]["code"], "need_other_link")
        # 5 分钟内验证过的桥接可以
        self.poll(state(usb="verified"))
        db = sqlite3.connect(self.path)
        raw = json.loads(db.execute("SELECT net_state FROM device WHERE id=1").fetchone()[0])
        raw["links"]["usb"]["at"] = time.time() - 10
        db.execute("UPDATE device SET net_state=? WHERE id=1", (json.dumps(raw),))
        db.commit(); db.close()
        self.assertEqual(self.call("devices/1/network", {"cell": "off"})[0], 200)

    def test_forbid_card_rules(self):
        self.poll(state(cell="forbid", active="wifi", wifi="verified", wifi_at=time.time()))
        self.assertEqual(self.call("devices/1/network", {"cell": "allow"})[1]["code"], "card_forbid")
        self.assertEqual(self.call("devices/1/network", {"mode": "cellular"})[1]["code"], "card_off")
        # 卡设置里可以单独解除
        self.assertEqual(self.call("devices/1/network/sim", {"cell": "allow"})[0], 200)

    def test_scan_rules_and_result(self):
        self.poll(state(active="wifi", wifi="verified", wifi_at=time.time()))
        self.assertEqual(self.call("devices/1/network/scan", {})[1]["code"], "scan_while_wifi")
        self.poll()
        self.assertEqual(self.call("devices/1/network/scan", {})[0], 200)
        cmd = self.poll()[1]["net_cmd"]
        self.report(cmd["id"], "done", scan=[{"ssid": "HJH", "rssi": -38, "ch": 1}, {"ssid": ""}, "junk"])
        self.assertEqual(self.call("devices/1/network")[1]["scan"], [{"ssid": "HJH", "rssi": -38, "ch": 1}])

    def test_board_without_wifi(self):
        # 780：Wi‑Fi 报 unsupported → 不能扫描、不能连 Wi‑Fi、不能选 Wi‑Fi 优先；桥接 / 4G 照常。
        raw = state(usb="verified")
        raw["links"]["wifi"] = {"state": "unsupported", "reason": "no_wifi"}
        raw["links"]["usb"]["at"] = time.time() - 5
        self.poll(raw)
        info = self.call("devices/1/network")[1]
        self.assertFalse(info["has_wifi"])
        self.assertEqual(info["state"]["links"]["wifi"], {"state": "unsupported", "reason": "no_wifi"})
        self.assertEqual(self.call("devices/1/network/scan", {})[1]["code"], "no_wifi")
        self.assertEqual(self.call("devices/1/network/precheck", {"target": "wifi"})[1]["code"], "no_wifi")
        self.assertEqual(self.call("devices/1/network", {"mode": "wifi"})[1]["code"], "no_wifi")
        self.assertEqual(self.call("devices/1/network", {"wifi": {"ssid": "A", "password": "12345678"}})[1]["code"], "no_wifi")
        self.assertEqual(self.call("devices/1/network", {"mode": "usb", "cell": "off"})[0], 200)

    def test_unstarted_command_can_be_replaced_and_expires(self):
        self.poll()
        first = self.call("devices/1/network/precheck", {"target": "usb"})[1]["command_id"]
        second = self.call("devices/1/network/precheck", {"target": "wifi", "replace": True})[1]["command_id"]
        self.assertNotEqual(first, second)
        self.assertEqual(self.call("devices/1/network")[1]["last_result"]["reason"], "superseded")
        # 旧命令的进度被忽略
        with server.connect(self.path) as db:
            self.assertFalse(net_mode.handle_report(db, 1, {"cmd_id": first, "phase": "done"}))
        # 过期
        db = sqlite3.connect(self.path)
        raw = json.loads(db.execute("SELECT net_cmd FROM device WHERE id=1").fetchone()[0])
        raw["expires_at"] = time.time() - 1
        db.execute("UPDATE device SET net_cmd=? WHERE id=1", (json.dumps(raw),))
        db.commit(); db.close()
        self.assertNotIn("net_cmd", self.poll()[1])
        self.assertEqual(self.call("devices/1/network")[1]["last_result"]["reason"], "expired")

    def test_offline_device_refused(self):
        self.poll()
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET seen=? WHERE id=1", (time.time() - 300,))
        db.commit(); db.close()
        self.assertEqual(self.call("devices/1/network/precheck", {"target": "usb"})[1]["code"], "offline")

    def test_sim_policy_restored_to_wiped_board(self):
        self.poll(state(cell="forbid", active="wifi"))
        # 板子存储被清：按默认 allow 上报，主控把 forbid 还回去
        data = self.poll(state(cell="allow", source="default", active="wifi"))[1]
        self.assertEqual(data["sim_policy"], {"iccid_ref": REF, "cell": "forbid"})

    def test_old_wifi_endpoint_converted_for_new_board(self):
        self.poll()
        self.assertEqual(self.call("devices/1/wifi", {"ssid": "HJH", "password": "secret123"})[0], 200)
        data = self.poll()[1]
        self.assertNotIn("wifi", data)                   # 不再走老流程
        self.assertEqual(data["net_cmd"]["wifi"]["ssid"], "HJH")
        self.assertEqual(data["net_cmd"]["mode"], "auto")  # 主用线路、卡的 4G 不变
        self.assertEqual(data["net_cmd"]["cell"], "allow")

    def test_wifi_password_keep_rules(self):
        self.poll()
        self.call("devices/1/network", {"wifi": {"ssid": "HJH", "password": "secret123"}})
        self.report(self.poll()[1]["net_cmd"]["id"], "failed", reason="wifi_auth_failed")
        # 同名不填密码：沿用；换名不填：拒绝
        self.assertEqual(self.call("devices/1/network", {"wifi": {"ssid": "HJH"}})[0], 200)
        self.assertEqual(self.poll()[1]["net_cmd"]["wifi"]["password"], "secret123")
        self.assertEqual(self.call("devices/1/network", {"wifi": {"ssid": "Other"}, "replace": True})[1]["code"], "invalid")

    def test_probe_has_no_side_effects(self):
        db = sqlite3.connect(self.path)
        db.execute("UPDATE device SET seen=123 WHERE id=1")
        db.commit(); db.close()
        code, data = self.call("device/net-probe", {"nonce": "abc"}, token=self.legacy_token)
        self.assertEqual((code, data), (200, {"ok": True, "nonce": "abc"}))
        self.assertEqual(self.row()["seen"], 123)

    def test_long_poll_returns_when_command_arrives(self):
        import threading
        self.poll()

        def send():
            time.sleep(0.3)
            db = sqlite3.connect(self.path, timeout=10)
            db.row_factory = sqlite3.Row
            net_mode.api_precheck(db, 1, {"target": "usb"})
            db.commit(); db.close()

        worker = threading.Thread(target=send)
        started = time.time()
        worker.start()
        data = self.poll(wait=20)[1]
        worker.join()
        self.assertIn("net_cmd", data)
        self.assertLess(time.time() - started, 5)


if __name__ == "__main__":
    unittest.main()
