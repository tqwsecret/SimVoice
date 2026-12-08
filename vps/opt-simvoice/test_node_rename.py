import unittest
from node_rename import drop_server_name, plan_site


class PlanSiteTest(unittest.TestCase):
    SITE = {"voice_routes": {"us1": "us1.example.test", "us3": "us3.example.test"},
            "web_servers": [{"host": "us1.example.test", "ws_path": "/ws"},
                            {"host": "us3.example.test", "ws_path": "/ws-us3"}],
            "retired_voice_hosts": ["old.example.test"],
            "node_sync_ssh": "xdnode@us1.example.test"}

    def test_master_rename(self):
        site, old = plan_site(self.SITE, "us1", "user.example.test")
        self.assertEqual(old, "us1.example.test")
        self.assertEqual(site["voice_routes"], {"us1": "user.example.test", "us3": "us3.example.test"})
        self.assertEqual(site["web_servers"][0], {"host": "user.example.test", "ws_path": "/ws"})
        self.assertEqual(site["retired_voice_hosts"], ["old.example.test", "us1.example.test"])
        self.assertEqual(site["node_sync_ssh"], "xdnode@user.example.test")
        self.assertEqual(self.SITE["voice_routes"]["us1"], "us1.example.test")   # 不改入参

    def test_node_rename_keeps_others(self):
        site, old = plan_site(self.SITE, "us3", "backup.example.test")
        self.assertEqual(old, "us3.example.test")
        self.assertEqual(site["web_servers"][1], {"host": "backup.example.test", "ws_path": "/ws-us3"})
        self.assertEqual(site["node_sync_ssh"], "xdnode@us1.example.test")

    def test_new_host_leaves_retired_list(self):
        site = dict(self.SITE, retired_voice_hosts=["back.example.test"])
        new, _ = plan_site(site, "us3", "back.example.test")
        self.assertNotIn("back.example.test", new["retired_voice_hosts"])

    def test_server_name(self):
        text = "server {\n    server_name user.example.test us1.example.test;\n}\nserver {\n  server_name us1.example.test;\n}\n"
        out, changed = drop_server_name(text, "us1.example.test")
        self.assertEqual(changed, 1)
        self.assertIn("server_name user.example.test;", out)
        self.assertIn("  server_name us1.example.test;", out)   # 只剩它一个的不动


class RunTest(unittest.TestCase):
    def test_missing_command_does_not_crash(self):
        from node_rename import run
        self.assertNotEqual(run(["no-such-command-simvoice"]).returncode, 0)


if __name__ == "__main__":
    unittest.main()
