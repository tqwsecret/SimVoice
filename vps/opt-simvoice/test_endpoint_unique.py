"""网关端点唯一：两台设备共用一个端点时，开机迁移只留最近在线的那台。"""
import sqlite3
import tempfile
import unittest

import server


class EndpointUniqueTests(unittest.TestCase):
    def test_duplicate_endpoint_cleared_and_unique_index(self):
        with tempfile.TemporaryDirectory() as folder:
            path = folder + "/t.sqlite3"
            server.init(path)
            db = sqlite3.connect(path)
            db.execute("DROP INDEX IF EXISTS device_sip_endpoint_unique")
            db.execute("INSERT INTO device(id, sip_endpoint, seen) VALUES (2, '1101', 2000)")
            db.execute("INSERT INTO device(id, sip_endpoint, seen) VALUES (9001, '1101', 1000)")
            db.commit(); db.close()
            server.init(path)
            db = sqlite3.connect(path)
            rows = dict(db.execute("SELECT id, sip_endpoint FROM device WHERE id IN (2, 9001)").fetchall())
            self.assertEqual(rows, {2: "1101", 9001: None})
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE device SET sip_endpoint='1101' WHERE id=9001")
            db.close()


if __name__ == "__main__":
    unittest.main()
