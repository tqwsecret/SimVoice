"""运维巡检的纯逻辑测试，不连数据库、不发 Telegram。"""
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

    def test_parse_call_time(self):
        value = "2026-11-05T17:36:02.779Z"
        self.assertGreater(ops_health.parse_time(value), 0)
        self.assertEqual(ops_health.parse_time(""), 0)
        self.assertEqual(ops_health.parse_time("bad"), 0)


if __name__ == "__main__":
    unittest.main()
