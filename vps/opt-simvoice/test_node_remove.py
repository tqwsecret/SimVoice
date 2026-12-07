import unittest
from node_remove import plan_site


class PlanSiteTest(unittest.TestCase):
    SITE = {"voice_routes": {"us1": "us1.example.test", "us2": "us2.example.test"},
            "web_servers": [{"host": "us1.example.test", "ws_path": "/ws"},
                            {"host": "us1.example.test", "ws_path": "/ws-us2"}],
            "retired_voice_hosts": ["old.example.test"]}

    def test_removes_route_and_ws_and_retires_host(self):
        site, host = plan_site(self.SITE, "us2", ("192.0.2.9",))
        self.assertEqual(host, "us2.example.test")
        self.assertEqual(site["voice_routes"], {"us1": "us1.example.test"})
        self.assertEqual([s["ws_path"] for s in site["web_servers"]], ["/ws"])
        self.assertEqual(site["retired_voice_hosts"], ["old.example.test", "us2.example.test", "192.0.2.9"])
        self.assertIn("us2", self.SITE["voice_routes"])   # 不改入参

    def test_enrolled_only_node_uses_registry_host(self):
        site, host = plan_site(self.SITE, "us3", ("us3.example.test",))
        self.assertEqual(host, "us3.example.test")
        self.assertEqual(site["retired_voice_hosts"][-1], "us3.example.test")


if __name__ == "__main__":
    unittest.main()
