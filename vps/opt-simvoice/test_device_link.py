"""设备长连接（门铃）测试：票据、心跳、敲门、掉线清理，以及和 poll 接口的衔接。"""
import io
import json
import socket
import tempfile
import time
import unittest
import uuid

import device_link
import server


def open_link(hub, ticket):
    conn = socket.create_connection((hub.host, hub.port), timeout=3)
    conn.sendall(("GET /v1/device/link HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer %s\r\n"
                  "Connection: Upgrade\r\nUpgrade: simvoice-link\r\n\r\n" % ticket).encode())
    head = b""
    while b"\r\n\r\n" not in head:
        chunk = conn.recv(256)
        if not chunk:
            break
        head += chunk
    return conn, head


def wait_until(check, seconds=2.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if check():
            return True
        time.sleep(0.01)
    return False


class LinkHubTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = self.folder.name + "/test.sqlite3"
        server.init(self.path)
        server.register_legacy_device(self.path, "d" * 32)
        self.hub = device_link.LinkHub(self.path, port=0).start()

    def tearDown(self):
        self.hub.stop()
        # 连接线程收尾时可能还在写库（记 seen），临时目录删不干净就稍等再删。
        for _ in range(40):
            try:
                self.folder.cleanup()
                break
            except OSError:
                time.sleep(0.05)

    def db(self):
        db = server.sqlite3.connect(self.path)
        db.row_factory = server.sqlite3.Row
        return db

    def test_policy_by_network(self):
        self.assertEqual(device_link.policy_for("cellular")["hb"], 120)
        self.assertEqual(device_link.policy_for("wifi")["hb"], 25)
        # 新板子只要报 wifi 就走快档；没报或乱报一律按省流量处理。
        self.assertEqual(device_link.policy_for(None), device_link.LINK_POLICY["cellular"])
        self.assertEqual(device_link.policy_for("nonsense"), device_link.LINK_POLICY["cellular"])

    def test_bad_ticket_rejected(self):
        conn, head = open_link(self.hub, "not-a-ticket")
        self.assertIn(b"403", head)
        conn.close()

    def test_ticket_is_single_use_and_expires(self):
        ticket = self.hub.issue(1, "cellular", None)
        first, head = open_link(self.hub, ticket)
        self.assertIn(b"101", head)
        second, head = open_link(self.hub, ticket)
        self.assertIn(b"403", head)
        first.close(); second.close()
        expired = self.hub.issue(1, "cellular", None)
        self.hub.tickets[expired]["expires"] = time.time() - 1
        conn, head = open_link(self.hub, expired)
        self.assertIn(b"403", head)
        conn.close()

    def test_heartbeat_and_ring(self):
        conn, _ = open_link(self.hub, self.hub.issue(1, "wifi", None))
        conn.sendall(b"p")
        self.assertEqual(conn.recv(1), b"o")
        self.assertTrue(self.hub.ring(1))
        self.assertEqual(conn.recv(1), b"r")
        conn.close()

    def test_ring_without_link(self):
        self.assertFalse(self.hub.ring(99))

    def test_disconnect_is_cleaned_up(self):
        conn, _ = open_link(self.hub, self.hub.issue(1, "wifi", None))
        self.assertTrue(wait_until(lambda: self.hub.connected(1)))
        conn.close()
        self.assertTrue(wait_until(lambda: not self.hub.connected(1)))

    def test_new_link_replaces_old(self):
        old, _ = open_link(self.hub, self.hub.issue(1, "wifi", None))
        self.assertTrue(wait_until(lambda: self.hub.connected(1)))
        new, _ = open_link(self.hub, self.hub.issue(1, "wifi", None))
        old.settimeout(2)
        self.assertEqual(old.recv(1), b"")   # 旧连接被断开
        self.assertTrue(self.hub.ring(1))
        self.assertEqual(new.recv(1), b"r")
        old.close(); new.close()

    def test_silent_device_dropped(self):
        ticket = self.hub.issue(1, "wifi", None)
        self.hub.tickets[ticket]["hb"] = 0.05
        conn, _ = open_link(self.hub, ticket)
        self.assertTrue(wait_until(lambda: self.hub.connected(1)))
        self.assertTrue(wait_until(lambda: not self.hub.connected(1)))
        conn.close()

    def test_connecting_marks_device_seen(self):
        db = self.db()
        db.execute("UPDATE device SET seen=1 WHERE id=1"); db.commit(); db.close()
        conn, _ = open_link(self.hub, self.hub.issue(1, "cellular", None))
        def seen():
            db = self.db()
            try:
                return db.execute("SELECT seen FROM device WHERE id=1").fetchone()[0] > 1000
            finally:
                db.close()
        self.assertTrue(wait_until(seen))
        conn.close()

    def insert_message(self, status="queued"):
        db = self.db()
        columns = [row[1] for row in db.execute("PRAGMA table_info(messages)")]
        row = {c: None for c in columns}
        row.update(id=str(uuid.uuid4()), status=status, device_id=1, number="+15551234567", body="x",
                   direction="outbound", created_at=time.time())
        row = {k: v for k, v in row.items() if k in columns}
        for column, notnull, default in [(r[1], r[3], r[4]) for r in db.execute("PRAGMA table_info(messages)")]:
            if notnull and row.get(column) is None and default is None:
                row[column] = 0
        db.execute("INSERT INTO messages (%s) VALUES (%s)" % (",".join(row), ",".join("?" * len(row))),
                   tuple(row.values()))
        db.commit(); db.close()

    def test_sweep_rings_for_queued_message(self):
        conn, _ = open_link(self.hub, self.hub.issue(1, "cellular", None))
        self.assertTrue(wait_until(lambda: self.hub.connected(1)))
        self.insert_message()
        self.hub.sweep()
        conn.settimeout(2)
        self.assertEqual(conn.recv(1), b"r")
        # 已经敲过：任务还在也先不重复敲，避免白白多建 HTTPS。
        self.hub.sweep()
        conn.settimeout(0.2)
        with self.assertRaises(socket.timeout):
            conn.recv(1)
        conn.close()

    def test_sweep_skips_when_dispatching(self):
        conn, _ = open_link(self.hub, self.hub.issue(1, "cellular", None))
        self.assertTrue(wait_until(lambda: self.hub.connected(1)))
        self.insert_message("dispatching")
        self.insert_message("queued")
        self.hub.sweep()
        conn.settimeout(0.2)
        with self.assertRaises(socket.timeout):   # 这时 poll 也领不到，不敲门
            conn.recv(1)
        conn.close()

    def test_sweep_rings_on_update_request(self):
        conn, _ = open_link(self.hub, self.hub.issue(1, "cellular", None))
        self.assertTrue(wait_until(lambda: self.hub.connected(1)))
        db = self.db()
        db.execute("UPDATE device SET update_requested_at=? WHERE id=1", (time.time(),)); db.commit(); db.close()
        self.hub.sweep()
        conn.settimeout(2)
        self.assertEqual(conn.recv(1), b"r")
        conn.close()

    def test_sweep_rings_on_route_change(self):
        conn, _ = open_link(self.hub, self.hub.issue(1, "cellular", "old.example.com"))
        self.assertTrue(wait_until(lambda: self.hub.connected(1)))
        db = self.db()
        db.execute("UPDATE device SET sip_server='new.example.com' WHERE id=1"); db.commit(); db.close()
        self.hub.sweep()
        conn.settimeout(2)
        self.assertEqual(conn.recv(1), b"r")
        conn.close()

    def read_line(self, conn, already=b""):
        """读到第一个换行为止（open_link 读头时可能顺带读进了一部分）。"""
        data = already
        conn.settimeout(2)
        while b"\n" not in data:
            chunk = conn.recv(64)
            if not chunk:
                break
            data += chunk
        return data

    def test_push_device_gets_route_on_connect_and_on_change(self):
        conn, head = open_link(self.hub, self.hub.issue(1, "usb", "old.example.com", push=True))
        self.assertEqual(self.read_line(conn, head.split(b"\r\n\r\n", 1)[1]), b"sold.example.com\n")
        db = self.db()
        db.execute("UPDATE device SET sip_server='new.example.com' WHERE id=1"); db.commit(); db.close()
        self.hub.sweep()
        self.assertEqual(self.read_line(conn), b"snew.example.com\n")
        # 推送不算敲门：有短信任务时照常马上敲。
        self.insert_message()
        self.hub.sweep()
        self.assertEqual(conn.recv(1), b"r")
        conn.close()

    def test_push_follows_relay_target(self):
        # 勾了阿里云中转：推送的是 server 算出的目标（中转机 IP），不是库里的节点域名。
        self.hub.target = lambda row: "203.0.113.50" if row["voice_relay"] else row["sip_server"]
        db = self.db()
        db.execute("UPDATE device SET sip_server='hk.example.com', voice_relay=0 WHERE id=1"); db.commit(); db.close()
        conn, head = open_link(self.hub, self.hub.issue(1, "usb", "hk.example.com", push=True))
        self.assertEqual(self.read_line(conn, head.split(b"\r\n\r\n", 1)[1]), b"shk.example.com\n")
        db = self.db()
        db.execute("UPDATE device SET voice_relay=1 WHERE id=1"); db.commit(); db.close()
        self.hub.sweep()
        self.assertEqual(self.read_line(conn), b"s203.0.113.50\n")
        self.hub.sweep()   # 没变化不再推
        conn.settimeout(0.3)
        with self.assertRaises(OSError):
            conn.recv(1)
        conn.close()

    def test_push_skips_bad_address_and_falls_back_to_ring(self):
        conn, head = open_link(self.hub, self.hub.issue(1, "usb", None, push=True))
        self.assertEqual(head.split(b"\r\n\r\n", 1)[1], b"")
        self.assertTrue(wait_until(lambda: self.hub.connected(1)))
        self.assertTrue(self.hub.push_route(1, "bad host\nr"))
        conn.settimeout(2)
        self.assertEqual(conn.recv(1), b"r")
        conn.close()
        self.assertIsNone(device_link.route_message("x" * 65))
        self.assertEqual(device_link.route_message("hk.example.com"), b"shk.example.com\n")

    def test_manual_route_test_pushed_once(self):
        conn, head = open_link(self.hub, self.hub.issue(1, "usb", None, push=True))
        self.assertTrue(wait_until(lambda: self.hub.connected(1)))
        db = self.db()
        db.execute("UPDATE device SET route_test_requested_at=? WHERE id=1", (time.time(),)); db.commit(); db.close()
        self.hub.sweep()
        conn.settimeout(2)
        self.assertEqual(conn.recv(1), b"t")
        db = self.db()
        self.assertIsNone(db.execute("SELECT route_test_requested_at FROM device WHERE id=1").fetchone()[0])
        db.close()
        self.hub.sweep()               # 已送到，不再发
        conn.settimeout(0.3)
        with self.assertRaises(socket.timeout):
            conn.recv(1)
        conn.close()

    def test_manual_route_test_old_device_rings_and_expires(self):
        conn, _ = open_link(self.hub, self.hub.issue(1, "usb", None))
        self.assertTrue(wait_until(lambda: self.hub.connected(1)))
        db = self.db()
        db.execute("UPDATE device SET route_test_requested_at=? WHERE id=1", (time.time() - 120,)); db.commit()
        self.hub.sweep()               # 过期的请求不通知
        conn.settimeout(0.3)
        with self.assertRaises(socket.timeout):
            conn.recv(1)
        db.execute("UPDATE device SET route_test_requested_at=? WHERE id=1", (time.time(),)); db.commit(); db.close()
        self.hub.sweep()
        conn.settimeout(2)
        self.assertEqual(conn.recv(1), b"r")   # 老设备：敲门，让它 poll 取
        conn.close()


class PollIntegrationTests(unittest.TestCase):
    """poll 接口：报了 link=1 才发票据，并按网络类型回策略。老设备完全不受影响。"""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = self.folder.name + "/test.sqlite3"
        server.init(self.path)
        self.token = "d" * 32
        server.register_legacy_device(self.path, self.token)
        self.api = server.handler(self.path, "a" * 32, self.token)
        self.hub = device_link.LinkHub(self.path, port=0).start()
        server.LINK_HUB = self.hub

    def tearDown(self):
        server.LINK_HUB = None
        self.hub.stop()
        self.folder.cleanup()

    def poll(self, body):
        raw = json.dumps(body).encode()
        request = object.__new__(self.api)
        request.path = "/v1/device/poll"
        request.headers = {"Authorization": "Bearer " + self.token, "Content-Length": str(len(raw))}
        request.rfile = io.BytesIO(raw)
        request.wfile = io.BytesIO()
        request.client_address = ("127.0.0.1", 1)
        request.request_version = "HTTP/1.1"
        request.requestline = "POST /v1/device/poll HTTP/1.1"
        request.command = "POST"
        request.do_POST()
        head, payload = request.wfile.getvalue().split(b"\r\n\r\n", 1)
        return int(head.split()[1]), json.loads(payload)

    def claim(self):
        db = server.sqlite3.connect(self.path)
        db.execute("UPDATE device SET claimed=1 WHERE id=1"); db.commit(); db.close()

    def test_update_request_delivered_once(self):
        self.claim()
        db = server.sqlite3.connect(self.path)
        db.execute("UPDATE device SET update_requested_at=? WHERE id=1", (time.time(),)); db.commit(); db.close()
        _, data = self.poll({"ready": True})
        self.assertTrue(data.get("fota_check"))
        db = server.sqlite3.connect(self.path)
        allowed = db.execute("SELECT update_allowed_until FROM device WHERE id=1").fetchone()[0]
        db.close()
        self.assertGreater(allowed, time.time())   # 收到指令后才开放下载
        _, data = self.poll({"ready": True})
        self.assertNotIn("fota_check", data)

    def test_expired_update_request_dropped(self):
        self.claim()
        db = server.sqlite3.connect(self.path)
        db.execute("UPDATE device SET update_requested_at=1 WHERE id=1"); db.commit(); db.close()
        _, data = self.poll({"ready": True})
        self.assertNotIn("fota_check", data)

    def test_model_display_and_update_info(self):
        self.assertEqual(server.model_display("Air780EHV"), "合宙 Air780EHV")
        self.assertEqual(server.model_display("air780"), "合宙 Air780")
        self.assertEqual(server.model_display("OtherBrand-X1"), "OtherBrand-X1")
        self.assertIsNone(server.model_display(None))
        info = server.device_update_info(dict(version="1.3.18", model="Air780EHV", imei=""))
        self.assertFalse(info["update_supported"])     # 1.3.18 还不认识更新指令
        info = server.device_update_info(dict(version="1.3.19", model="Air780EHV", imei=""))
        self.assertTrue(info["update_supported"])

    def test_hardware_report_and_wifi_delivery(self):
        self.claim()
        _, data = self.poll({"ready": True, "net": "usb", "bridge_os": "synology", "sim_type": "esim",
                             "net_caps": ["cellular", "wifi", "usb"]})
        self.assertNotIn("wifi", data)
        db = server.sqlite3.connect(self.path)
        db.row_factory = server.sqlite3.Row
        row = db.execute("SELECT sim_type,net_caps,bridge_os FROM device WHERE id=1").fetchone()
        self.assertEqual(tuple(row), ("esim", "cellular,wifi,usb", "synology"))
        db.execute("UPDATE device SET wifi_ssid='Home',wifi_password='secret123',wifi_rev=3 WHERE id=1")
        db.commit(); db.close()
        _, data = self.poll({"ready": True, "net": "wifi"})
        self.assertEqual(data["wifi"], {"ssid": "Home", "password": "secret123", "rev": 3})
        # 设备回报已应用后不再下发；换回 WiFi 后桥接系统也清掉。
        _, data = self.poll({"ready": True, "net": "wifi", "wifi_rev": 3})
        self.assertNotIn("wifi", data)
        db = server.sqlite3.connect(self.path)
        self.assertIsNone(db.execute("SELECT bridge_os FROM device WHERE id=1").fetchone()[0])
        db.close()

    def test_wifi_not_sent_to_device_without_wifi(self):
        self.claim()
        db = server.sqlite3.connect(self.path)
        db.execute("UPDATE device SET net_caps='cellular',wifi_ssid='Home',wifi_rev=1 WHERE id=1")
        db.commit(); db.close()
        _, data = self.poll({"ready": True})
        self.assertNotIn("wifi", data)

    def test_bad_hardware_values_ignored(self):
        self.claim()
        code, _ = self.poll({"ready": True, "net": "usb", "bridge_os": "dos", "sim_type": "x", "net_caps": ["bad"]})
        self.assertEqual(code, 200)
        db = server.sqlite3.connect(self.path)
        self.assertEqual(db.execute("SELECT sim_type,net_caps,bridge_os FROM device WHERE id=1").fetchone(),
                         (None, None, None))
        db.close()

    def test_wifi_config_validation(self):
        self.assertEqual(server.parse_wifi_config({"ssid": "Home", "password": "12345678"}), ("Home", "12345678"))
        self.assertEqual(server.parse_wifi_config({"ssid": "Home"}), ("Home", None))   # 不改密码
        self.assertEqual(server.parse_wifi_config({"ssid": "", "password": "x"}), ("", ""))  # 清除
        self.assertEqual(server.parse_wifi_config({"ssid": "Open", "password": ""}), ("Open", ""))
        for bad in ({"ssid": "x" * 33}, {"ssid": "Home", "password": "short"}, {"ssid": "Home", "password": "y" * 64}, {}):
            with self.assertRaises(ValueError):
                server.parse_wifi_config(bad)

    def test_list_devices_never_returns_wifi_password(self):
        self.claim()
        db = server.sqlite3.connect(self.path)
        db.row_factory = server.sqlite3.Row
        db.execute("UPDATE device SET wifi_ssid='Home',wifi_password='secret123',wifi_rev=1 WHERE id=1")
        item = server.list_devices(db)[0]
        db.close()
        self.assertTrue(item["wifi_secured"])
        self.assertTrue(item["wifi_pending"])
        self.assertNotIn("secret123", json.dumps(item))

    def test_old_sip_state_without_net_keeps_bridge_info(self):
        db = server.sqlite3.connect(self.path)
        server.store_device_hardware(db, 1, {"net": "usb", "bridge_os": "macos"})
        server.store_device_hardware(db, 1, {"sip_up": True})
        self.assertEqual(db.execute("SELECT bridge_os FROM device WHERE id=1").fetchone()[0], "macos")
        server.store_device_hardware(db, 1, {"net": "cellular"})
        self.assertIsNone(db.execute("SELECT bridge_os FROM device WHERE id=1").fetchone()[0])
        db.close()

    def test_old_device_gets_no_link_fields(self):
        self.claim()
        code, data = self.poll({"ready": True})
        self.assertEqual(code, 200)
        self.assertNotIn("link", data)

    def test_ticket_and_policy_by_network(self):
        self.claim()
        code, data = self.poll({"ready": True, "link": 1, "net": "cellular", "model": "air780"})
        self.assertEqual(code, 200)
        self.assertEqual((data["link"]["hb"], data["link"]["poll"]), (120, 1800))
        conn, head = open_link(self.hub, data["link"]["ticket"])
        self.assertIn(b"101", head)
        conn.close()
        _, data = self.poll({"ready": True, "link": 1, "net": "wifi", "model": "other-vendor"})
        self.assertEqual((data["link"]["hb"], data["link"]["poll"]), (25, 300))
        db = server.sqlite3.connect(self.path)
        row = db.execute("SELECT net, model FROM device WHERE id=1").fetchone()
        db.close()
        self.assertEqual(row, ("wifi", "other-vendor"))

    def test_link_2_ticket_pushes_route(self):
        self.claim()
        db = server.sqlite3.connect(self.path)
        db.execute("UPDATE device SET sip_server='hk.example.com' WHERE id=1"); db.commit(); db.close()
        _, data = self.poll({"ready": True, "link": 2, "net": "usb"})
        conn, head = open_link(self.hub, data["link"]["ticket"])
        rest = head.split(b"\r\n\r\n", 1)[1]
        conn.settimeout(2)
        while b"\n" not in rest:
            rest += conn.recv(64)
        self.assertEqual(rest, b"shk.example.com\n")
        conn.close()
        # link=1 的老设备不推，连上后什么都不发。
        _, data = self.poll({"ready": True, "link": 1, "net": "usb"})
        conn, head = open_link(self.hub, data["link"]["ticket"])
        self.assertEqual(head.split(b"\r\n\r\n", 1)[1], b"")
        conn.close()
        _, data = self.poll({"ready": True, "link": True, "net": "usb"})
        self.assertNotIn("ticket", data["link"])

    def test_policy_refreshed_without_new_ticket(self):
        # 已连上的设备不要票据，但下一轮 poll 仍能拿到最新的节奏（改服务器即可调整）。
        self.claim()
        _, data = self.poll({"ready": True, "net": "cellular"})
        self.assertEqual(data["link"], {"hb": 120, "poll": 1800})

    def test_unclaimed_device_gets_no_ticket(self):
        db = server.sqlite3.connect(self.path)
        db.execute("UPDATE device SET claimed=0 WHERE id=1"); db.commit(); db.close()
        _, data = self.poll({"ready": True, "link": 1, "net": "cellular"})
        self.assertNotIn("ticket", data.get("link") or {})

    def test_bad_net_and_model_ignored(self):
        self.claim()
        code, data = self.poll({"ready": True, "link": 1, "net": "x" * 200, "model": "bad model!"})
        self.assertEqual(code, 200)
        self.assertEqual(data["link"]["hb"], 120)
        db = server.sqlite3.connect(self.path)
        row = db.execute("SELECT net, model FROM device WHERE id=1").fetchone()
        db.close()
        self.assertEqual(row, (None, None))


if __name__ == "__main__":
    unittest.main()
