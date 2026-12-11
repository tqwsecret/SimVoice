import sqlite3
import unittest

import node_sync
import server


class MediaDtlsTest(unittest.TestCase):
    """语音加密只给报了能力、没关开关、不走主控本机的板子开；节点配置和下发给板子的开关一致。"""

    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("CREATE TABLE device(id INTEGER PRIMARY KEY, media_sec TEXT, media_dtls INTEGER, "
                        "sip_server TEXT, sip_endpoint TEXT)")
        hk = server.VOICE_ROUTES.get("hk") or [h for n, h in server.VOICE_ROUTES.items() if n != "us1"][0]
        us1 = server.VOICE_ROUTES["us1"]
        self.db.executemany("INSERT INTO device VALUES(?,?,?,?,?)", [
            (1, "dtls", 1, hk, "1101"),         # 手动开了
            (7, "dtls", None, hk, "1107"),      # 默认关
            (2, "none", None, hk, "1102"),      # 固件不支持
            (3, None, None, hk, "1103"),        # 老固件没报
            (4, "dtls", 0, hk, "1104"),         # 手动关了
            (5, "dtls", None, us1, "1105"),     # 走主控本机（没配加密）
            (6, "dtls", 1, hk, None)])          # 没有语音端点

    def test_only_capable_enabled_node_devices(self):
        self.assertEqual(server.dtls_endpoints(self.db), ["1101"])

    def test_store_reports_change_once(self):
        self.assertTrue(server.store_media_sec(self.db, 2, {"media_sec": "dtls"}))
        self.assertFalse(server.store_media_sec(self.db, 2, {"media_sec": "dtls"}))
        self.assertFalse(server.store_media_sec(self.db, 2, {"media_sec": "bogus"}))
        self.assertFalse(server.store_media_sec(self.db, 3, {}))
        self.assertEqual(server.dtls_endpoints(self.db), ["1101"])   # 报了能力也默认不开

    def test_node_render(self):
        base = dict(endpoint="1101", username="1101", password="x" * 12, dtmf_mode="info")
        text = node_sync.render_endpoints(dict(gateways=[dict(base, dtls=True)], apps=[], web=[]))
        self.assertIn("media_encryption=dtls\nmedia_encryption_optimistic=yes\n", text)
        self.assertIn("dtls_setup=actpass", text)
        plain = node_sync.render_endpoints(dict(gateways=[base], apps=[], web=[]))
        self.assertNotIn("media_encryption", plain)


if __name__ == "__main__":
    unittest.main()
