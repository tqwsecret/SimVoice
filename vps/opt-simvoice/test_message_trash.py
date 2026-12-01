"""短信回收站：多选删除、会话删除、同步、恢复、彻底删除、30 天自动清理。"""
import io
import json
import sqlite3
import tempfile
import time
import unittest
import uuid

import message_trash
import server


class MessageTrashTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = self.folder.name + "/test.sqlite3"
        self.owner = server.init(self.path)
        self.api = server.handler(self.path, "a" * 32)
        self.ids = {}
        for number, body, status in (("+19295550111", "a1", "received"), ("+19295550111", "a2", "submitted"),
                                     ("+19295550122", "b1", "received"), ("+19295550122", "b2", "queued"),
                                     ("+19295550133", "c1", "received")):
            ident = str(uuid.uuid4())
            self.assertEqual(self.call("messages", dict(id=ident, number=number, body=body))[0], 201)
            with sqlite3.connect(self.path) as db:
                db.execute("UPDATE messages SET status=? WHERE id=?", (status, ident))
            self.ids[body] = ident

    def tearDown(self):
        self.folder.cleanup()

    def call(self, route, body=None, token="a" * 32):
        payload = json.dumps(body).encode() if body is not None else b""
        raw = (f"{'POST' if body is not None else 'GET'} /v1/{route} HTTP/1.0\r\n"
               f"Authorization: Bearer {token}\r\nContent-Length: {len(payload)}\r\n\r\n").encode() + payload

        class Connection:
            output = bytearray()
            def makefile(self, *_): return io.BytesIO(raw)
            def sendall(self, data): self.output.extend(data)
        connection = Connection()
        self.api(connection, ("127.0.0.1", 1), None)
        headers, response = bytes(connection.output).split(b"\r\n\r\n", 1)
        return int(headers.split()[1]), json.loads(response)

    def bodies(self):
        return sorted(m["body"] for m in self.call("messages")[1])

    def trash(self):
        return sorted(m["body"] for m in self.call("messages/trash")[1]["items"])

    def test_multi_select_messages(self):
        code, reply = self.call("messages/delete", {"ids": [self.ids["a1"], self.ids["c1"], self.ids["b2"]]})
        self.assertEqual((code, reply["deleted"], reply["skipped"]), (200, 2, 1))   # 正在排队的不删
        self.assertEqual(self.bodies(), ["a2", "b1", "b2"])
        self.assertEqual(self.trash(), ["a1", "c1"])
        self.assertEqual(self.call("messages/trash")[1]["keep_days"], 30)

    def test_multi_select_conversations(self):
        reply = self.call("messages/delete", {"conversations": [{"number": "+19295550111"}, {"number": "+19295550122"}]})[1]
        self.assertEqual((reply["deleted"], reply["skipped"]), (3, 1))
        self.assertEqual(self.bodies(), ["b2", "c1"])

    def test_legacy_thread_delete_still_409_when_sending(self):
        self.assertEqual(self.call("messages/delete", {"number": "+19295550122"})[0], 409)
        self.assertEqual(self.call("messages/delete", {"number": "+19295550111"})[1]["deleted"], 2)
        self.assertEqual(self.trash(), ["a1", "a2"])

    def test_sync_carries_deletes_only_for_new_app(self):
        cursor = self.call("sync?after=0")[1]["cursor"]
        self.call("messages/delete", {"ids": [self.ids["a1"]]})
        old = self.call("sync?after=%d" % cursor)[1]
        self.assertEqual(old["items"], [])                         # 老版 App 不知道删除
        new = self.call("sync?after=%d&deleted=1" % cursor)[1]
        self.assertEqual([(i["body"], bool(i["deleted_at"])) for i in new["items"]], [("a1", True)])
        self.call("messages/restore", {"ids": [self.ids["a1"]]})
        again = self.call("sync?after=%d&deleted=1" % new["cursor"])[1]["items"]
        self.assertEqual([(i["body"], "deleted_at" in i) for i in again], [("a1", False)])
        self.assertEqual(self.trash(), [])
        self.assertIn("a1", self.bodies())

    def test_purge_and_empty(self):
        self.call("messages/delete", {"ids": [self.ids["a1"], self.ids["a2"], self.ids["c1"]]})
        # 不在回收站的不会被彻底删除
        self.assertEqual(self.call("messages/purge", {"ids": [self.ids["a1"], self.ids["b1"]]})[1]["count"], 1)
        self.assertEqual(self.trash(), ["a2", "c1"])
        self.assertIn("b1", self.bodies())
        self.assertEqual(self.call("messages/purge", {"all": True})[1]["count"], 2)
        self.assertEqual(self.trash(), [])
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 2)
            # 离线手机靠删除记录拿掉本机缓存
            refs = {r[0] for r in db.execute("SELECT ref FROM deletions WHERE kind='message' AND owner_id=?",
                                             (self.owner,))}
        self.assertEqual(refs, {self.ids["a1"], self.ids["a2"], self.ids["c1"]})

    def test_expired_purged(self):
        self.call("messages/delete", {"ids": [self.ids["a1"]]})
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            self.assertEqual(message_trash.purge_expired(db, now=time.time() + 29 * 86400), 0)
            self.assertEqual(message_trash.purge_expired(db, now=time.time() + 31 * 86400), 1)
            self.assertEqual(db.execute("SELECT ref FROM deletions WHERE kind='message'").fetchall()[0][0],
                             self.ids["a1"])

    def test_bad_input(self):
        self.assertEqual(self.call("messages/delete", {"ids": []})[0], 400)
        self.assertEqual(self.call("messages/delete", {"ids": [1]})[0], 400)
        self.assertEqual(self.call("messages/delete", {"conversations": [{"number": ""}]})[0], 400)
        self.assertEqual(self.call("messages/delete", {"conversations": [{"number": "+19295550144", "device_id": 999}]})[0], 404)
        self.assertEqual(self.call("messages/restore", {"ids": "x"})[0], 400)


if __name__ == "__main__":
    unittest.main()
