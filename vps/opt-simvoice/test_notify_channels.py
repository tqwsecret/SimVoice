"""第三方转发测试：校验、关键词、签名、入队和发送状态。不访问真实网络。"""
import base64
import hashlib
import hmac
import json
import sqlite3
import tempfile
import unittest
import urllib.parse
from contextlib import closing, contextmanager
from unittest import mock

import notify_channels as nc

WECOM = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abcdefgh1234"
DING = "https://oapi.dingtalk.com/robot/send?access_token=abcdefgh1234"
FEISHU = "https://open.feishu.cn/open-apis/bot/v2/hook/abcdefgh1234"
EMAIL = dict(host="smtp.example.test", port="465", username="a@qq.com", password="authcode1234",
             mail_from="a@qq.com", mail_to="b@example.com")


class Base(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = self.folder.name + "/n.sqlite3"
        with self.connection() as db:
            nc.init(db)

    def tearDown(self):
        self.folder.cleanup()

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            with db:
                yield db


class ValidationTests(Base):
    def test_webhook_only_official_https(self):
        self.assertEqual(nc.webhook_url("wecom", WECOM), WECOM)
        for bad in ("http://qyapi.weixin.qq.com/x", "https://evil.example/x",
                    "https://qyapi.weixin.qq.com.evil.example/x", "https://user:pw@qyapi.weixin.qq.com/x",
                    "https://qyapi.weixin.qq.com:8443/x", "https://127.0.0.1/x", 5):
            with self.assertRaises(ValueError):
                nc.webhook_url("wecom", bad)

    def test_blank_secret_keeps_old_value(self):
        old = dict(webhook=DING, secret="SEC1234567890")
        config = nc.normalize_config("dingtalk", {"webhook": "", "secret": ""}, old)
        self.assertEqual(config, old)

    def test_missing_required_rejected(self):
        with self.assertRaises(ValueError):
            nc.normalize_config("wecom", {"webhook": ""}, {})
        with self.assertRaises(ValueError):
            nc.normalize_config("email", dict(EMAIL, password=""), {})

    def test_unknown_field_and_channel_rejected(self):
        with self.assertRaises(ValueError):
            nc.normalize_config("wecom", {"webhook": WECOM, "x": "1"}, {})
        with self.assertRaises(ValueError):
            nc.normalize_config("nope", {}, {})

    def test_email_rules(self):
        self.assertEqual(nc.normalize_config("email", dict(EMAIL, port=587), {})["port"], "587")
        for change in (dict(port="25"), dict(host="bad host"), dict(mail_to="a@b.com\nBcc: x@y.com"), dict(mail_from="nope")):
            with self.assertRaises(ValueError):
                nc.normalize_config("email", dict(EMAIL, **change), {})

    def test_private_smtp_host_rejected_at_send(self):
        with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 0))]):
            self.assertEqual(nc.deliver("email", EMAIL, "x"), "SMTP 服务器不能是内网地址")
        with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("169.254.169.254", 0))]):
            self.assertEqual(nc.deliver("email", EMAIL, "x"), "SMTP 服务器不能是内网地址")

    def test_keywords(self):
        self.assertEqual(nc.normalize_keywords("验证码, code，银行\n"), "验证码\ncode\n银行")
        self.assertTrue(nc.matches("", "任何内容"))
        self.assertTrue(nc.matches("验证码\nCODE", "your code is 1"))
        self.assertFalse(nc.matches("验证码", "广告"))
        with self.assertRaises(ValueError):
            nc.normalize_keywords(",".join(str(i) for i in range(21)))

    def test_regex_rules(self):
        self.assertTrue(nc.matches(nc.normalize_keywords("/验证码.{0,4}[0-9]{4,6}/"), "你的验证码是 123456"))
        self.assertFalse(nc.matches(nc.normalize_keywords("/^bank/"), "my bank"))
        self.assertTrue(nc.matches(nc.normalize_keywords("广告\n/^bank/"), "BANK notice"))

    def test_catastrophic_regex_times_out_instead_of_hanging(self):
        # 有歧义的重复分支能绕过 UNSAFE_REGEX；必须在超时内返回（按不匹配处理），不能拖住服务。
        import time
        started = time.time()
        self.assertFalse(nc.matches("/(a|a)*b/", "a" * 100))
        self.assertLess(time.time() - started, 3)
        for bad in ("/(a+)+$/", "/(a|b*)*/", "/(x)\\1/", "/(?=a)b/", "/(unclosed/"):
            with self.assertRaises(ValueError):
                nc.normalize_keywords(bad)

    def test_custom_post_rules(self):
        ok = nc.normalize_config("custom", dict(url="https://example.com/hook", body='{"text":"{msg}"}'), {})
        self.assertEqual(ok["body"], '{"text":"{msg}"}')
        for bad in (dict(url="http://example.com/x"), dict(url="https://a:b@example.com/x"),
                    dict(url="https://example.com/x", body='{"text":"no placeholder"}'),
                    dict(url="https://example.com/x", body='not json {msg}')):
            with self.assertRaises(ValueError):
                nc.normalize_config("custom", bad, {})

    def test_custom_post_blocks_private_and_escapes_message(self):
        config = dict(url="https://example.com/hook", body='{"text":"{msg}"}')
        with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("10.0.0.5", 0))]):
            self.assertEqual(nc.deliver("custom", config, "x"), "这个地址不能是内网地址")
        sent = {}
        class Reply:
            def __enter__(self): return self
            def __exit__(self, *a): return False
        def fake_open(request, timeout):
            sent["data"] = request.data
            return Reply()
        with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 0))]), \
                mock.patch.object(nc.OPENER, "open", fake_open):
            self.assertIsNone(nc.deliver("custom", config, 'a"b\nc'))
        self.assertEqual(json.loads(sent["data"]), {"text": 'a"b\nc'})

    def test_list_never_returns_secrets(self):
        with self.connection() as db:
            nc.save_channel(db, 1, "email", True, "", EMAIL)
            nc.save_channel(db, 1, "dingtalk", True, "验证码", dict(webhook=DING, secret="SEC1234567890"))
            text = json.dumps(nc.list_channels(db, 1), ensure_ascii=False)
            other = nc.list_channels(db, 2)
        for secret in ("authcode1234", "SEC1234567890", "access_token"):
            self.assertNotIn(secret, text)
        self.assertIn("smtp.example.test", text)
        self.assertFalse(any(item["configured"] for item in other))   # 别的账号看不到


class SignatureTests(Base):
    def test_dingtalk_signature(self):
        with mock.patch.object(nc, "post_json", return_value={"errcode": 0}) as post:
            self.assertIsNone(nc.send_dingtalk(dict(webhook=DING, secret="S"), "hi", now=1000))
        url = post.call_args[0][0]
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        self.assertEqual(query["timestamp"], ["1000000"])
        expected = base64.b64encode(hmac.new(b"S", b"1000000\nS", hashlib.sha256).digest()).decode()
        self.assertEqual(query["sign"], [expected])

    def test_feishu_signature(self):
        with mock.patch.object(nc, "post_json", return_value={"code": 0}) as post:
            self.assertIsNone(nc.send_feishu(dict(webhook=FEISHU, secret="S"), "hi", now=1000))
        body = post.call_args[0][1]
        self.assertEqual(body["timestamp"], "1000")
        self.assertEqual(body["sign"], base64.b64encode(hmac.new(b"1000\nS", b"", hashlib.sha256).digest()).decode())

    def test_platform_error_detected(self):
        with mock.patch.object(nc, "post_json", return_value={"errcode": 93000}):
            self.assertIn("93000", nc.deliver("wecom", dict(webhook=WECOM), "hi"))
        with mock.patch.object(nc, "post_json", return_value={"code": 19021}):
            self.assertIn("19021", nc.deliver("feishu", dict(webhook=FEISHU), "hi"))

    def test_long_message_clipped_by_bytes(self):
        with mock.patch.object(nc, "post_json", return_value={"errcode": 0}) as post:
            nc.deliver("wecom", dict(webhook=WECOM), "短" * 5000)
        content = post.call_args[0][1]["text"]["content"]
        self.assertLess(len(content.encode()), 2100)
        self.assertTrue(content.endswith("已截断）"))

    def test_error_text_never_contains_webhook(self):
        with mock.patch.object(nc, "post_json", side_effect=OSError(WECOM)):
            self.assertNotIn("key=", nc.deliver("wecom", dict(webhook=WECOM), "hi"))


class QueueTests(Base):
    def setup_channels(self):
        with self.connection() as db:
            nc.save_channel(db, 1, "wecom", True, "", dict(webhook=WECOM))
            nc.save_channel(db, 1, "dingtalk", True, "验证码", dict(webhook=DING))
            nc.save_channel(db, 1, "feishu", False, "", dict(webhook=FEISHU))
            nc.save_channel(db, 2, "wecom", True, "", dict(webhook=WECOM + "other"))

    def rows(self):
        with self.connection() as db:
            return [dict(r) for r in db.execute("SELECT * FROM notify_outbox ORDER BY channel")]

    def test_enqueue_respects_owner_enabled_keywords_and_duplicates(self):
        self.setup_channels()
        with self.connection() as db:
            nc.enqueue(db, "e1", "你的验证码是 1", 1)
            nc.enqueue(db, "e1", "你的验证码是 1", 1)
            nc.enqueue(db, "e2", "广告", 1)
            nc.enqueue(db, "e3", "x", None)
        got = [(r["id"], r["channel"], r["owner_id"]) for r in self.rows()]
        self.assertEqual(sorted(got), [("e1", "dingtalk", 1), ("e1", "wecom", 1), ("e2", "wecom", 1)])

    def test_sent_clears_message(self):
        self.setup_channels()
        with self.connection() as db:
            nc.enqueue(db, "e1", "秘密短信", 1)
        with mock.patch.object(nc, "post_json", return_value={"errcode": 0}):
            nc.run(self.connection, lambda owner: True)
        row = self.rows()[0]
        self.assertEqual((row["status"], row["message"]), ("sent", ""))

    def test_retries_then_fails(self):
        self.setup_channels()
        with self.connection() as db:
            nc.enqueue(db, "e1", "x", 1)
        with mock.patch.object(nc, "post_json", side_effect=OSError("down")):
            for expected in ("queued", "queued", "failed"):
                nc.run(self.connection, lambda owner: True)
                self.assertEqual(self.rows()[0]["status"], expected)
        self.assertEqual(self.rows()[0]["message"], "")

    def test_interrupted_send_not_repeated(self):
        self.setup_channels()
        with self.connection() as db:
            nc.enqueue(db, "e1", "x", 1)
            db.execute("UPDATE notify_outbox SET status='sending'")
        with mock.patch.object(nc, "post_json") as post:
            nc.run(self.connection, lambda owner: True)
        post.assert_not_called()
        self.assertEqual(self.rows()[0]["status"], "unknown")

    def test_disabled_account_or_channel_dropped(self):
        self.setup_channels()
        with self.connection() as db:
            nc.enqueue(db, "e1", "x", 1)
        with mock.patch.object(nc, "post_json") as post:
            nc.run(self.connection, lambda owner: False)
        post.assert_not_called()
        self.assertEqual(self.rows(), [])

    def test_delete_channel_clears_queue(self):
        self.setup_channels()
        with self.connection() as db:
            nc.enqueue(db, "e1", "x", 1)
            nc.delete_channel(db, 1, "wecom")
            self.assertEqual(nc.get_config(db, 1, "wecom"), {})
        self.assertEqual(self.rows(), [])


class AccountDeletionTests(unittest.TestCase):
    def test_delete_account_clears_channels_and_queue(self):
        import voice_storage
        with tempfile.TemporaryDirectory() as root:
            voice_storage.init(root, {"retention_days": 30})
            with voice_storage.connection(root) as db:
                nc.init(db)
                nc.save_channel(db, 7, "wecom", True, "", dict(webhook=WECOM))
                nc.save_channel(db, 8, "wecom", True, "", dict(webhook=WECOM))
                nc.enqueue(db, "e1", "x", 7)
            voice_storage.delete_account(root, 7)
            with voice_storage.connection(root) as db:
                self.assertEqual(nc.get_config(db, 7, "wecom"), {})
                self.assertEqual(db.execute("SELECT COUNT(*) FROM notify_outbox WHERE owner_id=7").fetchone()[0], 0)
                self.assertTrue(nc.get_config(db, 8, "wecom"))


if __name__ == "__main__":
    unittest.main()
