""" Air8000W（只走 Wi‑Fi）板子在主控上的配套：

- 升级检查按平台区分：新板（platform=air8000）只拿标了同平台的包，旧板拿不到新板的包，反之亦然；
- 设备报告的本次开机 4G 用量按开机标识分段，换开机标识时旧读数并入合计、不算进本次；
- Wi‑Fi 信号和 4G 用量出现在设备清单里；坏值忽略。
"""
import hashlib
import io
import json
import tempfile
import unittest

import server
import test_fota


KEY = "ab" * 32


class PlatformFotaTests(unittest.TestCase):
    tearDown = test_fota.FotaTests.tearDown

    def setUp(self):
        test_fota.FotaTests.setUp(self)
        # 新板开机第一次心跳就绑上 device_key；升级请求要带同一个（X-Device-Key）。
        with server.connect(self.path) as db:
            db.execute("UPDATE device SET device_key_hash=? WHERE id=1", (hashlib.sha256(KEY.encode()).hexdigest(),))
            db.commit()

    def publish(self, version, platform=None, firmware_name=""):
        package = b"FAKE-" + (platform or "air780").encode() + b"-" + version.encode()
        with open(self.firmware.name + "/update.bin", "wb") as f:
            f.write(package)
        manifest = dict(version=version, file="update.bin", firmware_name=firmware_name,
                        sha256=hashlib.sha256(package).hexdigest())
        if platform is not None:
            manifest["platform"] = platform
        with open(self.firmware.name + "/manifest.json", "w", encoding="utf-8") as f:
            json.dump(manifest, f)
        return package

    def call(self, platform=None, dtmf=False, version="1.0.0", probe=False, device_key=KEY):
        query = "imei=860000000000001&version=%s&firmware_name=x&project_key=simvoice" % version
        if probe:
            query = "probe=1&" + query
        if platform:
            query = "platform=%s&" % platform + query
        if dtmf:
            query = "dtmf=1&" + query
        extra = "X-Device-Key: %s\r\n" % device_key if device_key else ""
        raw = ("GET /v1/fota/check?%s HTTP/1.0\r\nAuthorization: Bearer %s\r\n%s\r\n"
               % (query, self.device_token, extra)).encode()

        class Connection:
            output = bytearray()

            def makefile(self, *_):
                return io.BytesIO(raw)

            def sendall(self, data):
                self.output.extend(data)

        connection = Connection()
        self.api(connection, ("127.0.0.1", 1), None)
        head, body = bytes(connection.output).split(b"\r\n\r\n", 1)
        return int(head.split()[1]), body

    def test_new_board_package_needs_its_own_device_key(self):
        # 共享密钥 + 知道 IMEI 不够：新板的升级包还要这台设备自己的 device_key。
        key = KEY
        package = self.publish("2.0.1", platform="air8000")
        self.assertEqual(self.call(platform="air8000", version="2.0.0", device_key=None)[0], 403)
        self.assertEqual(self.call(platform="air8000", version="2.0.0", device_key="cd" * 32)[0], 403)
        self.assertEqual(self.call(platform="air8000", version="2.0.0", device_key=key), (200, package))

    def test_new_board_package_refused_before_device_key_bound(self):
        # 设备还没绑定 device_key（或机主刚清掉）时，空头 / 任意头都不能拿新板的包。
        with server.connect(self.path) as db:
            db.execute("UPDATE device SET device_key_hash=NULL WHERE id=1")
            db.commit()
        package = self.publish("2.0.1", platform="air8000")
        self.assertEqual(self.call(platform="air8000", version="2.0.0", device_key=None)[0], 403)
        self.assertEqual(self.call(platform="air8000", version="2.0.0", device_key="ab" * 32)[0], 403)
        with server.connect(self.path) as db:
            self.assertIsNone(db.execute("SELECT device_key_hash FROM device WHERE id=1").fetchone()[0])

    def test_old_board_fota_unchanged_without_device_key(self):
        # 老板的升级请求从不带 device_key：即使库里绑了 key 也照旧能拿到（不动线上老板）。
        package = self.publish("1.3.99")
        self.assertEqual(self.call(version="1.3.50", device_key=None), (200, package))

    def test_new_board_gets_its_own_package(self):
        package = self.publish("1.1.0", platform="air8000")
        self.assertEqual(self.call(platform="air8000"), (200, package))

    def test_new_board_rejects_old_board_package(self):
        self.publish("1.1.0")
        self.assertEqual(self.call(platform="air8000")[0], server.FOTA_NO_UPGRADE)

    def test_old_board_rejects_new_board_package(self):
        self.publish("1.1.0", platform="air8000")
        self.assertEqual(self.call()[0], server.FOTA_NO_UPGRADE)
        self.assertEqual(self.call(dtmf=True)[0], server.FOTA_NO_UPGRADE)

    def test_old_boards_still_update(self):
        package = self.publish("1.1.0")
        self.assertEqual(self.call(), (200, package))

    def test_unknown_platform_treated_as_old_board(self):
        self.publish("1.1.0", platform="air8000")
        self.assertEqual(self.call(platform="esp32")[0], server.FOTA_NO_UPGRADE)

    def test_new_board_dtmf_flag_is_not_old_patch(self):
        # 新板不再带 dtmf=1；就算带了，也只按平台匹配，旧板的 dtmf_core 规则不影响它拿到正确包。
        package = self.publish("1.1.0", platform="air8000")
        self.assertEqual(self.call(platform="air8000"), (200, package))
        self.assertEqual(self.call(platform="air8000", dtmf=True), (200, package))

    def test_old_board_dtmf_rule_unchanged(self):
        self.publish("1.1.0")
        self.assertEqual(self.call(dtmf=True)[0], server.FOTA_NO_UPGRADE)

    def test_probe_never_sends_package(self):
        package = self.publish("1.1.0", platform="air8000")
        code, body = self.call(platform="air8000", probe=True)
        self.assertEqual(code, server.FOTA_NO_UPGRADE)
        self.assertNotIn(package, body)
        self.assertTrue(json.loads(body)["available"])


class CellUsageTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = self.folder.name + "/test.sqlite3"
        server.init(self.path)
        server.register_legacy_device(self.path, "d" * 32)
        with server.connect(self.path) as db:
            db.execute("UPDATE device SET claimed=1,owner_id=1 WHERE id=1")
            db.commit()

    def tearDown(self):
        self.folder.cleanup()

    def report(self, boot, up_b=0, down_b=0, up_gb=0, down_gb=0, **extra):
        data = dict(boot_id=boot, cell_up_gb=up_gb, cell_up_b=up_b, cell_down_gb=down_gb, cell_down_b=down_b,
                    cell_uptime=600, cell_blocked=0, cell_data="off", **extra)
        with server.connect(self.path) as db:
            server.store_device_hardware(db, 1, data)
            db.commit()

    def device(self):
        with server.connect(self.path) as db:
            return server.list_devices(db)[0]

    def test_zero_usage_listed(self):
        self.report("a1b2c3d4", wifi_rssi=-55)
        item = self.device()
        self.assertEqual(item["wifi_rssi"], -55)
        usage = item["cell_usage"]
        self.assertEqual((usage["up"], usage["down"], usage["total_up"], usage["total_down"]), (0, 0, 0, 0))
        self.assertTrue(usage["data_off"])

    def test_same_boot_replaces_reading(self):
        self.report("a1", up_b=100)
        self.report("a1", up_b=300)
        usage = self.device()["cell_usage"]
        self.assertEqual((usage["up"], usage["total_up"]), (300, 300))

    def test_new_boot_starts_fresh_and_keeps_total(self):
        self.report("a1", up_b=300, down_b=50)
        self.report("b2", up_b=10)
        usage = self.device()["cell_usage"]
        self.assertEqual((usage["up"], usage["down"]), (10, 0))
        self.assertEqual((usage["total_up"], usage["total_down"]), (310, 50))

    def test_gigabytes_combined(self):
        self.report("a1", up_gb=2, up_b=5)
        self.assertEqual(self.device()["cell_usage"]["up"], 2 * 2 ** 30 + 5)

    def test_bad_values_ignored(self):
        self.report("not-hex!", up_b=5)
        self.report("a1", up_b=-1)
        with server.connect(self.path) as db:
            server.store_device_hardware(db, 1, dict(boot_id="a1", cell_up_gb=0, cell_up_b=True,
                                                     cell_down_gb=0, cell_down_b=0, wifi_rssi=20))
            db.commit()
        item = self.device()
        self.assertIsNone(item["cell_usage"])
        self.assertIsNone(item["wifi_rssi"])

    def test_old_boards_have_no_usage(self):
        with server.connect(self.path) as db:
            server.store_device_hardware(db, 1, dict(net="usb", net_caps=["cellular", "usb"]))
            db.commit()
        self.assertIsNone(self.device()["cell_usage"])


if __name__ == "__main__":
    unittest.main()
