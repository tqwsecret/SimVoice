""" 辅助工具下载：账号清单、断点续传、越权保护。"""
import hashlib
import io
import json
import os
import tempfile
import unittest

import auth
import server

LEGACY = "a" * 32


class DownloadTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = self.folder.name + "/test.sqlite3"
        server.init(self.path)
        self.api = server.handler(self.path, LEGACY)
        auth.LOGIN_THROTTLE._state.clear()
        auth.REGISTER_THROTTLE._state.clear()
        self.root = self.folder.name + "/dl"
        self.old = server.DOWNLOADS
        server.DOWNLOADS = self.root
        os.makedirs(self.root + "/all/A8000W")
        with open(self.root + "/all/A8000W/main.lua", "wb") as f:
            f.write(b"print('all')")
        with open(self.root + "/all/fw.soc", "wb") as f:
            f.write(bytes(range(256)) * 40)
        with open(self.root + "/secret.txt", "wb") as f:
            f.write(b"nope")

    def tearDown(self):
        server.DOWNLOADS = self.old
        self.folder.cleanup()

    def raw(self, route, token, method="GET", body=None, headers=""):
        payload = json.dumps(body).encode() if body is not None else b""
        auth_line = ("Authorization: Bearer " + token + "\r\n") if token else ""
        request = (f"{method} /v1/{route} HTTP/1.0\r\n{auth_line}{headers}"
                   f"Content-Length: {len(payload)}\r\n\r\n").encode() + payload

        class Connection:
            output = bytearray()
            def makefile(self, *_):
                return io.BytesIO(request)
            def sendall(self, data):
                self.output.extend(data)

        connection = Connection()
        self.api(connection, ("127.0.0.1", 1), None)
        head, data = bytes(connection.output).split(b"\r\n\r\n", 1)
        lines = head.decode("latin-1").split("\r\n")
        found = {k.lower(): v.strip() for k, v in (l.split(":", 1) for l in lines[1:] if ":" in l)}
        return int(lines[0].split()[1]), found, data

    def session(self, email):
        code, _, data = self.raw("auth/register", "", "POST", {"email": email, "password": "password123"})
        self.assertEqual(code, 201)
        return json.loads(data)["token"]

    def test_manifest_scopes_and_override(self):
        token = self.session("u@example.com")
        with server.connect(self.path) as db:
            uid = int(server.auth.resolve_session(db, token)["id"])
        os.makedirs(self.root + "/user-%d" % uid)
        with open(self.root + "/user-%d/fw.soc" % uid, "wb") as f:
            f.write(b"mine")
        code, _, data = self.raw("downloads/manifest", token)
        self.assertEqual(code, 200)
        text = data.decode()
        self.assertIn("  A8000W/main.lua", text)
        self.assertIn(hashlib.sha256(b"mine").hexdigest() + "  fw.soc", text)
        self.assertNotIn("secret", text)
        # 别的账号看不到私有包，拿到的是公共的
        other = self.session("o@example.com")
        text = self.raw("downloads/manifest", other)[2].decode()
        self.assertIn(hashlib.sha256(bytes(range(256)) * 40).hexdigest() + "  fw.soc", text)

    def test_range_and_traversal(self):
        token = self.session("u@example.com")
        full = bytes(range(256)) * 40
        code, headers, data = self.raw("downloads/files/fw.soc", token)
        self.assertEqual((code, data), (200, full))
        code, headers, data = self.raw("downloads/files/fw.soc", token, headers="Range: bytes=1000-\r\n")
        self.assertEqual(code, 206)
        self.assertEqual(data, full[1000:])
        self.assertEqual(headers["content-range"], "bytes 1000-%d/%d" % (len(full) - 1, len(full)))
        self.assertEqual(self.raw("downloads/files/fw.soc", token, headers="Range: bytes=99999-\r\n")[0], 416)
        self.assertEqual(self.raw("downloads/files/../secret.txt", token)[0], 404)
        self.assertEqual(self.raw("downloads/files/%2e%2e/secret.txt", token)[0], 404)
        self.assertEqual(self.raw("downloads/files/fw.soc", "")[0], 401)

    def test_mirror_only_when_configured(self):
        token = self.session("u@example.com")
        self.assertNotIn("# mirror", self.raw("downloads/manifest", token)[2].decode())


if __name__ == "__main__":
    unittest.main()
