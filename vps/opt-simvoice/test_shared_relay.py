import sqlite3
import unittest

import server


class SharedRelayTest(unittest.TestCase):
    """管理员登录的中转机给所有账号用；账号自己有中转机时优先用自己的。"""

    def setUp(self):
        self.saved = dict(server.RELAYS)
        server.RELAYS.clear()
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE users(id INTEGER PRIMARY KEY, role TEXT);
            INSERT INTO users VALUES(1,'admin'),(2,'user'),(3,'user');
            CREATE TABLE relay(owner_id INTEGER PRIMARY KEY, host TEXT, seen REAL, name TEXT, version TEXT);
            CREATE TABLE device(id INTEGER PRIMARY KEY, name TEXT, sip_endpoint TEXT, sip_server TEXT,
                                owner_id INTEGER, voice_relay INTEGER, relay_fb_since REAL);
        """)
        hk = server.VOICE_ROUTES.get("hk") or next(iter(server.VOICE_ROUTES.values()))
        self.db.executemany("INSERT INTO device VALUES(?,?,?,?,?,?,NULL)", [
            (1, "A", "1101", hk, 1, 1), (2, "B", "1102", hk, 2, 1), (3, "C", "1103", hk, 3, 1),
            (4, "D", "1104", hk, 2, 0)])

    def tearDown(self):
        server.RELAYS.clear()
        server.RELAYS.update(self.saved)

    def test_admin_relay_serves_everyone(self):
        self.assertIsNone(server.relay_of(2))
        server.relay_register(self.db, 1, "198.51.100.1", "北京")
        for owner in (1, 2, 3):
            self.assertEqual(server.relay_of(owner)["host"], "198.51.100.1")
            self.assertTrue(server.relay_alive(owner))
        self.assertEqual(sorted(server.relay_map(self.db, 1)["endpoints"]), ["1101", "1102", "1103"])

    def test_own_relay_wins(self):
        server.relay_register(self.db, 1, "198.51.100.1")
        server.relay_register(self.db, 3, "198.51.100.3")
        self.assertEqual(server.relay_of(3)["host"], "198.51.100.3")
        self.assertEqual(server.relay_of(2)["host"], "198.51.100.1")
        self.assertEqual(sorted(server.relay_map(self.db, 1)["endpoints"]), ["1101", "1102"])
        self.assertEqual(sorted(server.relay_map(self.db, 3)["endpoints"]), ["1103"])

    def test_user_relay_is_not_shared(self):
        server.relay_register(self.db, 2, "198.51.100.2")
        self.assertIsNone(server.relay_of(3))
        self.assertEqual(sorted(server.relay_map(self.db, 2)["endpoints"]), ["1102"])

    def test_reload_keeps_shared_flag(self):
        server.relay_register(self.db, 1, "198.51.100.1")
        server.RELAYS.clear()
        server.relay_load(self.db)
        self.assertEqual(server.relay_of(3)["host"], "198.51.100.1")


if __name__ == "__main__":
    unittest.main()
