"""运维巡检的测试：纯逻辑 + 只读一次临时数据库，不碰线上库、不发 Telegram。"""
import os
import sqlite3
import tempfile
import unittest

import ops_health


class OpsHealthTests(unittest.TestCase):
    def test_online_device_has_no_issue(self):
        now = 100000
        devices = [{"id": 1, "name": "SIM1", "seen": now - 5}]
        self.assertEqual(ops_health.device_issues(now, devices, {}, 600), {})

    def test_offline_device_is_reported(self):
        now = 100000
        devices = [{"id": 1, "name": "SIM1", "seen": now - 900}]
        issues = ops_health.device_issues(now, devices, {}, 600)
        self.assertIn("device:1", issues)
        self.assertIn("SIM1 离线", issues["device:1"])

    def test_recent_call_suppresses_offline(self):
        now = 100000
        devices = [{"id": 1, "name": "SIM1", "seen": now - 900}]
        states = {1: ("answered", now - 120)}
        self.assertEqual(ops_health.device_issues(now, devices, states, 600), {})

    def test_stale_call_does_not_suppress_offline(self):
        now = 100000
        devices = [{"id": 1, "name": "SIM1", "seen": now - 900}]
        states = {1: ("answered", now - 7 * 3600)}
        self.assertIn("device:1", ops_health.device_issues(now, devices, states, 600))

    def test_ended_call_does_not_suppress_offline(self):
        now = 100000
        devices = [{"id": 1, "name": "SIM1", "seen": now - 900}]
        states = {1: ("ended", now - 30)}
        self.assertIn("device:1", ops_health.device_issues(now, devices, states, 600))

    def test_plan_only_reports_new_and_recovered(self):
        alerts, recoveries = ops_health.plan_actions(
            {"device:1": "SIM1 离线（最后心跳 15 分钟前）"},
            {"device:2": "SIM2 离线（最后心跳 10 分钟前）"},
        )
        self.assertEqual(alerts, ["- SIM2 离线（最后心跳 10 分钟前）"])
        self.assertEqual(recoveries, ["- SIM1 离线（最后心跳 15 分钟前）"])

    def test_disk_threshold(self):
        self.assertEqual(ops_health.disk_issue(1, 80, "US1 /"), {})
        self.assertIn("disk", ops_health.disk_issue(1, 95, "US1 /"))
        self.assertIn("us2:disk", ops_health.disk_issue(1, 95, "US2 /", "us2:disk"))

    def test_only_bound_devices_are_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sms.sqlite3")
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE device (id INTEGER PRIMARY KEY, name TEXT, seen REAL, "
                           "imei TEXT, claimed INTEGER, owner_id INTEGER)")
                db.execute("CREATE TABLE calls (id TEXT PRIMARY KEY, device_id INTEGER, state TEXT, created_at TEXT)")
                db.execute("CREATE TABLE call_changes (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT, state TEXT, at TEXT)")
                db.execute("INSERT INTO device VALUES (1,'SIM1',1000,'',1,100)")        # 老设备：没 IMEI 但上过线
                db.execute("INSERT INTO device VALUES (2,'SIM2',2000,'8600',1,100)")    # 正常绑定
                db.execute("INSERT INTO device VALUES (3,'SIM3',3000,'8601',0,NULL)")   # 已收回/删除
                db.execute("INSERT INTO device VALUES (4,'SIM4',0,NULL,1,100)")         # 空占位行
            original = ops_health.DB_PATH
            ops_health.DB_PATH = path
            try:
                devices, _ = ops_health.load_snapshot()
            finally:
                ops_health.DB_PATH = original
        self.assertEqual([d["id"] for d in devices], [1, 2])

    def test_parse_call_time(self):
        value = "2026-11-05T17:36:02.779Z"
        self.assertGreater(ops_health.parse_time(value), 0)
        self.assertEqual(ops_health.parse_time(""), 0)
        self.assertEqual(ops_health.parse_time("bad"), 0)


if __name__ == "__main__":
    unittest.main()
