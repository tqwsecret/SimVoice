import json
import tempfile
import io
import unittest
import uuid
import server


class APITest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = self.folder.name + "/test.sqlite3"
        self.owner_id = server.init(self.path)
        self.api = server.handler(self.path, "a" * 32)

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

    def test_authorization(self):
        for route in ("messages", "settings", "status"):
            self.assertEqual(self.call(route, token="wrong")[0], 401)
        self.assertEqual(self.call("messages", {}, token="wrong")[0], 401)

    def test_retry_and_conflict(self):
        body = dict(id=str(uuid.uuid4()), number="+19295550105", body="你好 test")
        code, message = self.call("messages", body)
        self.assertEqual(code, 201)
        self.assertEqual(message["status"], "awaiting_device_integration")
        self.assertEqual(self.call("messages", body)[0], 200)
        self.assertEqual(len(self.call("messages")[1]), 1)
        body["body"] = "不同内容"
        self.assertEqual(self.call("messages", body)[0], 409)
        server.init(self.path)
        self.assertEqual(len(self.call("messages")[1]), 1)

    def test_delete_message_thread(self):
        import sqlite3
        body = dict(id=str(uuid.uuid4()), number="+19295550105", body="hello")
        self.assertEqual(self.call("messages", body)[0], 201)
        # GatewayTest 里带设备密钥，新短信是 queued（不允许删）；这里改成已收状态再测删除。
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE messages SET status='received' WHERE number=?", ("+19295550105",))
        code, result = self.call("messages/delete", {"number": "+19295550105"})
        self.assertEqual(code, 200)
        self.assertEqual(result["deleted"], 1)
        self.assertEqual(self.call("messages")[1], [])
        # 再删一次也算成功（重试幂等）。
        self.assertEqual(self.call("messages/delete", {"number": "+19295550105"})[0], 200)

    def test_delete_call(self):
        import sqlite3
        call_id = "2:call:123"
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO calls(id,number,direction,state,created_at,device_id,owner_id) "
                       "VALUES(?,?,?,?,?,?,?)",
                       (call_id, "+19295550105", "outgoing", "ended", "2026-11-06T00:00:00+00:00", 1, self.owner_id))
            db.execute("INSERT INTO call_changes(id,state,at) VALUES(?,?,?)",
                       (call_id, "ended", "2026-11-06T00:00:00+00:00"))
        self.assertEqual(self.call("calls/delete", {"id": call_id})[0], 200)
        with sqlite3.connect(self.path) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM calls WHERE id=?", (call_id,)).fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM call_changes WHERE id=?", (call_id,)).fetchone())

    def test_input_validation(self):
        body = dict(id=str(uuid.uuid4()), number="+19295550105", body="hello")
        for key, value in (("number", "123"), ("body", " "), ("id", "bad"), ("body", "中" * 501)):
            self.assertEqual(self.call("messages", {**body, key: value})[0], 400)

    def test_settings_persistence_and_validation(self):
        settings = {**server.DEFAULTS, "answer_mode": "after_delay", "transcribe": True}
        self.assertEqual(self.call("settings", settings)[0], 200)
        server.init(self.path)
        self.assertEqual(self.call("settings")[1], settings)
        # 0 现在是「永久保留」的合法值，所以非法用例改用超出上限的 366。
        for key, value in (("retention_days", 366), ("answer_delay", True), ("transcribe", "yes")):
            self.assertEqual(self.call("settings", {**settings, key: value})[0], 400)
        self.assertFalse(self.call("status")[1]["calls_enabled"])


if __name__ == "__main__":
    unittest.main()


class TelegramCardTests(unittest.TestCase):
 # 【A3】VPS 代发卡片的文案：必须和原来设备侧那张长得一样，且「新短信」与「发送号码」之间恰好隔一行
 #（设备侧旧版的「回复哪条短信」解析依赖这个结构，迁移期 TG 回复还得能用）。
 def test_sms_card_layout_and_telemetry(self):
  info=server.device_info_line({'up':'03:00:55','oper':'302720','sig':'-108dBm'})
  lines=server.sms_telegram_text('+14165550001','内容','2026-10-17 13:00','+19055550104',info).split('\n')
  self.assertEqual(lines[2],'（开机时长: 03:00:55  运营商: 302720  信号: -108dBm）')
  self.assertEqual(lines[3],'发送号码：+14165550001')
  self.assertEqual(lines[4],'发送时间：2026-10-17 13:00')
 def test_empty_telemetry_leaves_single_blank_line(self):
  text=server.sms_telegram_text('+14165550001','内容','2026-10-17 13:00','',server.device_info_line({}))
  self.assertEqual(text.split('\n')[2],'')
  self.assertEqual(server.device_info_line({}),'')
 def test_call_and_keepalive_cards(self):
  info=server.device_info_line({'sig':'-108dBm'})
  self.assertTrue(server.call_telegram_text('+1','missed','13:00','+19055550104',info).startswith('☎️\n未接来电：+1\n'))
  self.assertEqual(server.keepalive_telegram_text('#ALIVE',{'own':'+1'}),'🔔 设备在线（按键确认）\n本机号码: +1')
  self.assertEqual(server.keepalive_telegram_text('#TEST_A3',{}),'🔔 #TEST_A3')
