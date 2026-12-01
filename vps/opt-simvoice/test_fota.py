""" FOTA 远程升级检查接口测试。

覆盖：未登记 IMEI 不下发 / 无升级包不下发 / 版本已最新不下发 /
型号不匹配不下发 / sha256 不符不下发 / 需要升级时 200 返回升级包原始字节。
"""
import hashlib
import io
import json
import time
import tempfile
import unittest
from unittest import mock

import server


class FotaTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = self.folder.name + "/test.sqlite3"
        server.init(self.path)
        self.app_token = "a" * 32
        self.device_token = "d" * 32
        server.register_legacy_device(self.path, self.device_token)
        # 设备 1 登记 IMEI（真实部署里由心跳上报，这里直接写库）。
        with server.connect(self.path) as db:
            db.execute("UPDATE device SET imei=? WHERE id=1", ("860000000000001",))
            db.commit()
        self.firmware = tempfile.TemporaryDirectory()
        self.api = server.handler(self.path, self.app_token, self.device_token,
                                  firmware_dir=self.firmware.name)

    def tearDown(self):
        self.firmware.cleanup()
        self.folder.cleanup()

    def publish(self, version, firmware_name="", digest=None, dtmf_core=None):
        package = b"FAKE-FIRMWARE-" + version.encode()
        name = "update.bin"
        with open(self.firmware.name + "/" + name, "wb") as f:
            f.write(package)
        manifest = dict(version=version, file=name, firmware_name=firmware_name,
                        sha256=digest if digest is not None else hashlib.sha256(package).hexdigest())
        if dtmf_core is not None:
            manifest["dtmf_core"] = dtmf_core
        with open(self.firmware.name + "/manifest.json", "w", encoding="utf-8") as f:
            json.dump(manifest, f)
        return package

    def publish_models(self, packages, default_model=None):
        """【分型号 OTA】每个型号一份包；default_model 只给「老固件没报型号」兜底。"""
        manifest = dict(packages={})
        built = {}
        for model, version in packages.items():
            package = b"FAKE-" + model.encode() + b"-" + version.encode()
            name = "fw_%s.sota" % model
            with open(self.firmware.name + "/" + name, "wb") as f:
                f.write(package)
            manifest["packages"][model] = dict(version=version, file=name,
                                               firmware_name="air780e_forwarder_LuatOS-SoC_EC618",
                                               sha256=hashlib.sha256(package).hexdigest())
            built[model] = package
        if default_model:
            manifest["default_model"] = default_model
        with open(self.firmware.name + "/manifest.json", "w", encoding="utf-8") as f:
            json.dump(manifest, f)
        return built

    def call(self, imei="860000000000001", version="1.1.0",
             firmware_name="air780e_forwarder_LuatOS-SoC_EC618", token=None, model=None, dtmf=False):
        token = token or self.device_token
        query = f"imei={imei}&version={version}&firmware_name={firmware_name}&project_key=simvoice"
        if model is not None:
            query = f"model={model}&" + query
        if dtmf:
            query = "dtmf=1&" + query
        raw = (f"GET /v1/fota/check?{query} HTTP/1.0\r\n"
               f"Authorization: Bearer {token}\r\n\r\n").encode()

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

    def test_no_package_returns_300(self):
        code, _ = self.call()
        self.assertEqual(code, server.FOTA_NO_UPGRADE)

    def test_unknown_imei_returns_300(self):
        self.publish("1.2.0")
        code, _ = self.call(imei="869999999999999")
        self.assertEqual(code, server.FOTA_NO_UPGRADE)

    def test_upgrade_returns_package_bytes(self):
        package = self.publish("1.2.0")
        code, body = self.call()
        self.assertEqual(code, 200)
        self.assertEqual(body, package)

    def test_dtmf_device_refuses_package_without_dtmf_core(self):
        self.publish("1.2.0")
        self.assertEqual(self.call(dtmf=True)[0], server.FOTA_NO_UPGRADE)
        package = self.publish("1.2.0", dtmf_core=True)
        code, body = self.call(dtmf=True)
        self.assertEqual((code, body), (200, package))
        self.assertEqual(self.call()[0], 200)   # 普通设备不受影响

    def test_same_version_returns_300(self):
        self.publish("1.1.0")
        code, _ = self.call()
        self.assertEqual(code, server.FOTA_NO_UPGRADE)

    def test_older_package_returns_300(self):
        self.publish("1.0.9")
        code, _ = self.call()
        self.assertEqual(code, server.FOTA_NO_UPGRADE)

    def test_firmware_name_mismatch_returns_300(self):
        self.publish("1.2.0", firmware_name="other_LuatOS-SoC_EC618")
        code, _ = self.call()
        self.assertEqual(code, server.FOTA_NO_UPGRADE)

    def test_sha256_mismatch_returns_300(self):
        self.publish("1.2.0", digest="0" * 64)
        code, _ = self.call()
        self.assertEqual(code, server.FOTA_NO_UPGRADE)

    def test_wrong_token_returns_401(self):
        self.publish("1.2.0")
        code, _ = self.call(token="x" * 32)
        self.assertEqual(code, 401)

    # ---------------- 分型号 OTA（EHN / EHV 各自只拿自己的包） ----------------
    def test_model_picks_its_own_package(self):
        built = self.publish_models({"Air780EHN": "1.2.0", "Air780EHV": "1.2.0"})
        code, body = self.call(model="Air780EHN")
        self.assertEqual((code, body), (200, built["Air780EHN"]))
        code, body = self.call(model="Air780EHV")
        self.assertEqual((code, body), (200, built["Air780EHV"]))

    def test_unknown_model_returns_300(self):
        self.publish_models({"Air780EHN": "1.2.0", "Air780EHV": "1.2.0"})
        code, _ = self.call(model="Air780EHM")
        self.assertEqual(code, server.FOTA_NO_UPGRADE)

    def test_unknown_model_is_rejected_even_with_default(self):
        # 型号键没登记就拒绝，绝不回退 default_model（防 EHN 包错发给 EHV）。
        self.publish_models({"Air780EHN": "1.2.0", "Air780EHV": "1.2.0"},
                            default_model="Air780EHN")
        code, _ = self.call(model="Air780EHN_V2", version="1.1.0")
        self.assertEqual(code, server.FOTA_NO_UPGRADE)
        # firmware_name 对得上也没用：型号不认识就是不给包。
        code, _ = self.call(model="Air780EHN_V2", version="1.1.0",
                            firmware_name="air780e_forwarder_LuatOS-SoC_Air780EHN")
        self.assertEqual(code, server.FOTA_NO_UPGRADE)

    def test_legacy_request_without_model_uses_default_model(self):
        built = self.publish_models({"Air780EHN": "1.2.0", "Air780EHV": "1.2.0"},
                                    default_model="Air780EHN")
        code, body = self.call()
        self.assertEqual((code, body), (200, built["Air780EHN"]))

    def test_multi_package_without_default_refuses_legacy_request(self):
        # 没报型号又没配 default_model：宁可不下发，也不按顺序乱挑一个型号
        self.publish_models({"Air780EHN": "1.2.0", "Air780EHV": "1.2.0"})
        code, _ = self.call()
        self.assertEqual(code, server.FOTA_NO_UPGRADE)

    def test_model_package_still_checks_firmware_name(self):
        built = self.publish_models({"Air780EHN": "1.2.0"})
        code, _ = self.call(model="Air780EHN", firmware_name="other_LuatOS-SoC_EC618")
        self.assertEqual(code, server.FOTA_NO_UPGRADE)
        self.assertTrue(built["Air780EHN"])

    def test_model_package_still_checks_version(self):
        self.publish_models({"Air780EHN": "1.1.0"})
        code, _ = self.call(model="Air780EHN")
        self.assertEqual(code, server.FOTA_NO_UPGRADE)

    # ---------------- R4：非法型号拒绝 + 生产严格模式 ----------------
    def test_illegal_model_chars_rejected_not_defaulted(self):
        # 【R4】报了型号但含非法字符：必须拒绝，而不是当没报走 default_model（会把 EHN 包发错模组）。
        built = self.publish_models({"Air780EHN": "1.2.0"}, default_model="Air780EHN")
        code, body = self.call(model="EHN;DROP")
        self.assertEqual(code, server.FOTA_NO_UPGRADE)
        self.assertNotEqual(body, built["Air780EHN"])
        code, _ = self.call(model="../EHN")
        self.assertEqual(code, server.FOTA_NO_UPGRADE)

    def test_strict_rejects_legacy_single_package(self):
        # 【R4】生产严格模式：旧单包格式（顶层直接 version/file）一律不接受。
        self.publish("1.2.0", firmware_name="air780e_forwarder_LuatOS-SoC_EC618")
        with mock.patch("server.FOTA_STRICT", True):
            code, _ = self.call()
        self.assertEqual(code, server.FOTA_NO_UPGRADE)
        # 非严格（开发入口）不受影响
        code, _ = self.call()
        self.assertEqual(code, 200)

    def test_strict_requires_complete_fields(self):
        # 【R4】严格模式下型号、版本、文件、sha256、firmware_name 缺一即整份作废。
        for drop in ("sha256", "firmware_name"):
            built = self.publish_models({"Air780EHN": "1.2.0"})
            manifest_path = self.firmware.name + "/manifest.json"
            with open(manifest_path, encoding="utf-8") as f:
                manifest = json.load(f)
            del manifest["packages"]["Air780EHN"][drop]
            with open(manifest_path, "w", encoding="utf-8") as f:
                json.dump(manifest, f)
            with mock.patch("server.FOTA_STRICT", True):
                code, body = self.call(model="Air780EHN")
            self.assertEqual(code, server.FOTA_NO_UPGRADE)
            self.assertNotEqual(body, built["Air780EHN"])

    def test_strict_serves_complete_manifest(self):
        # 字段齐全的分型号清单在严格模式下正常下发（线上当前清单就是这种）。
        built = self.publish_models({"Air780EHN": "1.2.0", "Air780EHV": "1.2.0"},
                                    default_model="Air780EHN")
        with mock.patch("server.FOTA_STRICT", True):
            self.assertEqual(self.call(model="Air780EHV"), (200, built["Air780EHV"]))
            # 老固件没报型号：default_model 兜底仍可用（IMEI 已登记）
            self.assertEqual(self.call(), (200, built["Air780EHN"]))

    def test_device_package_only_for_that_imei(self):
        # 按设备发包：登记了 IMEI 的设备只拿自己的，别的设备拿不到（包里有 config.lua）。
        built = self.publish_models({"Air780EHN": "1.2.0"})
        manifest_path = self.firmware.name + "/manifest.json"
        with open(manifest_path, encoding="utf-8") as f:
            manifest = json.load(f)
        own = dict(manifest["packages"]["Air780EHN"])
        with open(self.firmware.name + "/" + own["file"], "rb") as f:
            payload = f.read()
        manifest["devices"] = {"111111111111111": own}
        manifest["packages"] = {"Air780EHN": dict(own, version="0.0.1")}
        with open(manifest_path, "w", encoding="utf-8") as f:
            json.dump(manifest, f)
        self.assertEqual(server.fota_manifest(self.firmware.name, "Air780EHN", imei="111111111111111")["version"],
                         own["version"])
        self.assertEqual(server.fota_manifest(self.firmware.name, "Air780EHN", imei="222222222222222")["version"],
                         "0.0.1")
        self.assertTrue(payload)
        self.assertTrue(server.fota_manifest(self.firmware.name, "Air780EHN", imei="111111111111111")["per_device"])
        self.assertFalse(server.fota_manifest(self.firmware.name, "Air780EHN", imei="222222222222222")["per_device"])

    def test_device_package_needs_user_confirmation(self):
        # 每天的自动检查拿不到按设备发布的包；用户在 App 确认后才能下载，过期后又拿不到。
        self.publish_models({"Air780EHN": "1.2.0"})
        manifest_path = self.firmware.name + "/manifest.json"
        with open(manifest_path, encoding="utf-8") as f:
            manifest = json.load(f)
        entry = manifest["packages"]["Air780EHN"]
        manifest["devices"] = {"860000000000001": entry}
        with open(manifest_path, "w", encoding="utf-8") as f:
            json.dump(manifest, f)
        with open(self.firmware.name + "/" + entry["file"], "rb") as f:
            payload = f.read()
        name = entry["firmware_name"]
        code, _ = self.call(model="Air780EHN", firmware_name=name)
        self.assertEqual(code, server.FOTA_NO_UPGRADE)
        def allow(until):
            with server.connect(self.path) as db:
                db.execute("UPDATE device SET update_allowed_until=? WHERE id=1", (until,))
                db.commit()
        allow(time.time() + 60)
        self.assertEqual(self.call(model="Air780EHN", firmware_name=name), (200, payload))
        allow(time.time() - 1)
        code, _ = self.call(model="Air780EHN", firmware_name=name)
        self.assertEqual(code, server.FOTA_NO_UPGRADE)

    def test_corrupted_package_rejected(self):
        # 损坏包（sha256 对不上）绝不下发——分型号清单同样校验。
        self.publish_models({"Air780EHN": "1.2.0"})
        with open(self.firmware.name + "/fw_Air780EHN.sota", "ab") as f:
            f.write(b"corrupt")
        code, _ = self.call(model="Air780EHN")
        self.assertEqual(code, server.FOTA_NO_UPGRADE)


if __name__ == "__main__":
    unittest.main()
