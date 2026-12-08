import sqlite3
import unittest

import sms_delivery


class SmsDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("CREATE TABLE messages (id TEXT PRIMARY KEY, number TEXT, status TEXT)")
        sms_delivery.init_schema(self.db)

    def add(self, mid, number="95533", status="submitted"):
        self.db.execute("INSERT INTO messages(id,number,status) VALUES(?,?,?)", (mid, number, status))

    def status(self, mid):
        return self.db.execute("SELECT status, delivered_at FROM messages WHERE id=?", (mid,)).fetchone()

    def test_single_part_delivered(self):
        self.add("m1")
        sms_delivery.note_parts(self.db, 2, "m1", "95533", [7], now=1000)
        self.assertTrue(sms_delivery.store_report(self.db, 2, {"ref": 7, "st": 0, "phone": "95533"}, now=1010))
        self.assertEqual(self.status("m1")["status"], "delivered")
        self.assertEqual(self.status("m1")["delivered_at"], 1010)

    def test_report_before_refs(self):
        # 结果上报重试比回执晚到：回执先存着，有了编号再补对。
        self.add("m1", "+8613800138000")
        sms_delivery.store_report(self.db, 2, {"ref": 9, "st": 0, "phone": "8613800138000"}, now=1000)
        self.assertEqual(self.status("m1")["status"], "submitted")
        sms_delivery.note_parts(self.db, 2, "m1", "+8613800138000", [9], now=1005)
        self.assertEqual(self.status("m1")["status"], "delivered")

    def test_multipart_needs_all(self):
        self.add("m1")
        sms_delivery.note_parts(self.db, 2, "m1", "95533", [1, 2], now=1000)
        sms_delivery.store_report(self.db, 2, {"ref": 1, "st": 0}, now=1001)
        self.assertEqual(self.status("m1")["status"], "submitted")
        sms_delivery.store_report(self.db, 2, {"ref": 2, "st": 0}, now=1002)
        self.assertEqual(self.status("m1")["status"], "delivered")

    def test_temporary_then_permanent_failure(self):
        self.add("m1")
        sms_delivery.note_parts(self.db, 2, "m1", "95533", [3], now=1000)
        sms_delivery.store_report(self.db, 2, {"ref": 3, "st": 48}, now=1001)
        self.assertEqual(self.status("m1")["status"], "submitted")
        sms_delivery.store_report(self.db, 2, {"ref": 3, "st": 70}, now=1100)
        self.assertEqual(self.status("m1")["status"], "undelivered")

    def test_wrapped_ref_matches_latest_and_number(self):
        self.add("old", "+8613800000001")
        self.add("new", "+8613900000002")
        sms_delivery.note_parts(self.db, 2, "old", "+8613800000001", [5], now=1000)
        sms_delivery.note_parts(self.db, 2, "new", "+8613900000002", [5], now=2000)
        sms_delivery.store_report(self.db, 2, {"ref": 5, "st": 0, "phone": "+8613800000001"}, now=2001)
        self.assertEqual(self.status("old")["status"], "delivered")
        self.assertEqual(self.status("new")["status"], "submitted")

    def test_other_device_not_matched(self):
        self.add("m1")
        sms_delivery.note_parts(self.db, 2, "m1", "95533", [4], now=1000)
        sms_delivery.store_report(self.db, 3, {"ref": 4, "st": 0}, now=1001)
        self.assertEqual(self.status("m1")["status"], "submitted")

    def test_bad_input(self):
        self.assertFalse(sms_delivery.store_report(self.db, 2, {"ref": 300, "st": 0}))
        self.assertFalse(sms_delivery.store_report(self.db, 2, {"ref": True, "st": 0}))
        self.assertFalse(sms_delivery.store_report(self.db, 2, {"ref": 1}))
        self.assertEqual(sms_delivery.clean_refs([1, "x"]), [])
        self.assertEqual(sms_delivery.clean_refs(list(range(17))), [])

    def test_prune(self):
        self.add("m1")
        sms_delivery.note_parts(self.db, 2, "m1", "95533", [1], now=0)
        sms_delivery.prune(self.db, now=sms_delivery.KEEP_SECONDS + 10)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM sms_part").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
