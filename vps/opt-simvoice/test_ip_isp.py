"""出口网络：ip2asn 离线库、运营商名、心跳记录出口 IP。"""
import gzip
import io
import json
import sqlite3
import tempfile
import unittest

import ip_isp
import server

ROWS = [
    ("1.0.0.0", "1.0.0.255", "13335", "US", "CLOUDFLARENET"),
    ("120.228.0.0", "120.228.255.255", "56047", "CN", "CMNET-HUNAN-AP China Mobile communications corporation"),
    ("123.112.0.0", "123.127.255.255", "4808", "CN", "CHINA169-BJ China Unicom Beijing Province Network"),
    ("59.32.0.0", "59.63.255.255", "4134", "CN", "CHINANET-BACKBONE No.31,Jin-rong Street"),
    ("99.224.0.0", "99.255.255.255", "812", "CA", "ROGERS-COMMUNICATIONS"),
    ("100.0.0.0", "100.0.0.255", "0", "None", "Not routed"),
]


class IpIspTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.db = self.folder.name + "/ip2asn.sqlite3"
        source = self.folder.name + "/x.tsv.gz"
        with gzip.open(source, "wt") as out:
            for row in ROWS:
                out.write("\t".join(row) + "\n")
            out.write("garbage line\n")
        self.assertEqual(ip_isp.build(source, self.db, min_rows=1), 5)

    def tearDown(self):
        self.folder.cleanup()

    def test_lookup(self):
        hunan = ip_isp.lookup("120.228.96.4", self.db)
        self.assertEqual((hunan["asn"], hunan["cc"], hunan["isp_zh"], hunan["isp_en"]),
                         (56047, "CN", "中国移动", "China Mobile"))
        self.assertEqual(ip_isp.lookup("123.120.1.1", self.db)["isp_zh"], "中国联通")
        self.assertEqual(ip_isp.lookup("59.40.0.1", self.db)["isp_zh"], "中国电信")
        self.assertEqual(ip_isp.lookup("99.230.1.1", self.db)["isp_en"], "Rogers")
        self.assertEqual(ip_isp.lookup("1.0.0.1", self.db)["isp_zh"], "CLOUDFLARENET")
        for ip in ("100.0.0.1", "8.8.8.8", "10.1.2.3", "::1", "bad", "", None):
            self.assertIsNone(ip_isp.lookup(ip, self.db), ip)
        self.assertIsNone(ip_isp.lookup("120.228.96.4", self.folder.name + "/missing.sqlite3"))

    def test_too_small_source_keeps_old_db(self):
        source = self.folder.name + "/small.tsv.gz"
        with gzip.open(source, "wt") as out:
            out.write("\t".join(ROWS[0]) + "\n")
        with self.assertRaises(RuntimeError):
            ip_isp.build(source, self.db, min_rows=10)
        self.assertIsNotNone(ip_isp.lookup("120.228.96.4", self.db))

    def test_poll_records_egress(self):
        path = self.folder.name + "/api.sqlite3"
        server.init(path)
        server.register_legacy_device(path, "d" * 32)
        api = server.handler(path, "a" * 32, "d" * 32)
        old = ip_isp.DB_PATH
        ip_isp.DB_PATH = self.db
        try:
            def call(route, body=None, token="a" * 32, ip=None):
                payload = json.dumps(body).encode() if body is not None else b""
                extra = "X-Real-IP: %s\r\n" % ip if ip else ""
                raw = (f"{'POST' if body is not None else 'GET'} /v1/{route} HTTP/1.0\r\n"
                       f"Authorization: Bearer {token}\r\n{extra}Content-Length: {len(payload)}\r\n\r\n").encode() + payload

                class Connection:
                    output = bytearray()
                    def makefile(self, *_): return io.BytesIO(raw)
                    def sendall(self, data): self.output.extend(data)
                connection = Connection()
                api(connection, ("127.0.0.1", 1), None)
                headers, response = bytes(connection.output).split(b"\r\n\r\n", 1)
                return int(headers.split()[1]), json.loads(response)
            device = lambda: next(x for x in call("devices")[1]["items"] if x["id"] == 1)
            call("device/poll", {"ready": True}, token="d" * 32)
            self.assertIsNone(device()["egress"])        # 没有 X-Real-IP：不记
            call("device/poll", {"ready": True}, token="d" * 32, ip="120.228.96.4")
            self.assertEqual(device()["egress"], dict(ip="120.228.96.4", asn=56047, cc="CN",
                                                      isp_zh="中国移动", isp_en="China Mobile"))
            call("device/sip-state", {"sip_up": True}, token="d" * 32, ip="99.230.1.1")
            self.assertEqual(device()["egress"]["isp_en"], "Rogers")
            call("device/poll", {"ready": True}, token="d" * 32, ip="2001:db8::1")
            self.assertEqual(device()["egress"]["ip"], "99.230.1.1")   # IPv6 不覆盖
        finally:
            ip_isp.DB_PATH = old


if __name__ == "__main__":
    unittest.main()
