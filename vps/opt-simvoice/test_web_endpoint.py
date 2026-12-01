"""账号分机号：账号编号 × 10000 + 1；老的 3001 起的号开机时一次性迁移，密码不变。"""
import sqlite3
import tempfile
import unittest

import server


class WebEndpointTests(unittest.TestCase):
    def test_numbering(self):
        self.assertEqual([server.web_endpoint_for(i) for i in (1, 2, 3, 9, 10, 12)],
                         ["10001", "20001", "30001", "90001", "100001", "120001"])

    def test_old_numbers_migrated_on_start(self):
        with tempfile.TemporaryDirectory() as folder:
            path = folder + "/t.sqlite3"
            server.init(path)
            with sqlite3.connect(path) as db:
                db.execute("INSERT INTO user_web_sip VALUES (1,'3001','p1','x')")
                db.execute("INSERT INTO user_web_sip VALUES (2,'3002','p2','x')")
            server.init(path)
            with sqlite3.connect(path) as db:
                rows = db.execute("SELECT owner_id, endpoint, password FROM user_web_sip ORDER BY owner_id").fetchall()
            self.assertEqual(rows, [(1, "10001", "p1"), (2, "20001", "p2")])


if __name__ == "__main__":
    unittest.main()
