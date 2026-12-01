"""升级状态超时兜底：老脚本装失败后一直报 installing，App 不能永远被锁住。"""
import sqlite3
import tempfile
import unittest

import server


class OtaStateTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = self.folder.name + "/t.sqlite3"
        server.init(self.path)
        self.db = sqlite3.connect(self.path)
        self.db.execute("INSERT INTO device(id, seen) VALUES (7, 0)")

    def tearDown(self):
        self.db.close()
        self.folder.cleanup()

    def report(self, raw, now):
        return server.ota_effective_state(self.db, 7, raw, raw, now=now)

    def test_null_timestamp_after_migration_starts_clock(self):
        self.db.execute("UPDATE device SET ota_state='installing', ota_raw='installing', ota_state_at=NULL WHERE id=7")
        self.assertEqual(self.report("installing", 1000), "installing")
        self.assertEqual(self.report("installing", 1000 + 3601), "up_to_date")

    def test_stays_cleared_on_repeated_reports(self):
        self.assertEqual(self.report("installing", 1000), "installing")
        for t in (5000, 5025, 9000):
            self.assertEqual(self.report("installing", t), "up_to_date")

    def test_new_attempt_restarts_clock(self):
        self.report("installing", 1000)
        self.assertEqual(self.report("installing", 5000), "up_to_date")
        self.assertEqual(self.report("checking", 5100), "checking")       # 新一次升级
        self.assertEqual(self.report("installing", 5200), "installing")   # 重新计时
        self.assertEqual(self.report("installing", 5200 + 3601), "up_to_date")


if __name__ == "__main__":
    unittest.main()
