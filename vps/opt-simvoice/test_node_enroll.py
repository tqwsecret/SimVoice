"""节点自助注册：WSS 通道自动配置的纯逻辑部分（不碰 systemd / nginx / 真实文件）。"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import node_enroll as ne
import site_config


class TunnelPortTest(unittest.TestCase):
    def test_used_ports_from_units_and_registry(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'simvoice-us2ws-tunnel.service').write_text(
                'ExecStart=/usr/bin/ssh -N -L 127.0.0.1:18088:127.0.0.1:8088 wstunnel@us2\n')
            Path(tmp, 'simvoice-hkws-tunnel.service').write_text('-L 127.0.0.1:18089:127.0.0.1:8088\n')
            Path(tmp, 'other.service').write_text('-L 127.0.0.1:18095:127.0.0.1:8088\n')
            used = ne.used_tunnel_ports(tmp, {'us3': {'ws_port': 18090}})
        self.assertEqual(used, {18088, 18089, 18090})

    def test_pick_port_skips_used(self):
        self.assertEqual(ne.pick_port(set()), 18090)
        self.assertEqual(ne.pick_port({18090, 18091}), 18092)


class NginxTest(unittest.TestCase):
    def test_locations_skip_inline_and_portless(self):
        registry = {'us3': {'ws_port': 18090}, 'us4': {'ws_port': 18091}, 'bad': {}}
        inline = '    location = /ws-us3 {\n        proxy_pass http://127.0.0.1:18090/ws;\n'
        text = ne.nginx_locations(registry, inline)
        self.assertNotIn('/ws-us3', text)          # 站点配置里已手写，避免重复 location
        self.assertIn('location = /ws-us4 {', text)
        self.assertIn('proxy_pass http://127.0.0.1:18091/ws;', text)
        self.assertNotIn('/ws-bad', text)

    def test_ensure_include_once(self):
        site = 'server {\n    location = /ws {\n    }\n    location ^~ /v1/ {\n    }\n}\n'
        once = ne.ensure_include(site, '/x/simvoice-ws-nodes.inc')
        self.assertEqual(once.count('include /x/simvoice-ws-nodes.inc;'), 1)
        self.assertLess(once.index('include /x/'), once.index('location ^~ /v1/'))
        self.assertEqual(ne.ensure_include(once, '/x/simvoice-ws-nodes.inc'), once)

    def test_ensure_include_needs_anchor(self):
        with self.assertRaises(ValueError):
            ne.ensure_include('server {}\n', '/x/a.inc')


class SetupWebValidationTest(unittest.TestCase):
    KEY = 'ssh-ed25519 ' + 'A' * 68

    def test_rejects_bad_name_host_key(self):
        self.assertIn('节点名', ne.setup_web('US3.bad', 'us3.example.com', self.KEY, '1.2.3.4'))
        self.assertIn('域名不合法', ne.setup_web('us3', 'not a host', self.KEY, '1.2.3.4'))
        self.assertIn('主机公钥', ne.setup_web('us3', 'us3.example.com', 'ssh-rsa AAAA', '1.2.3.4'))

    def test_rejects_host_not_pointing_at_caller(self):
        with mock.patch.object(ne, 'resolves_to', return_value=False):
            error = ne.setup_web('us3', 'us3.example.com', self.KEY, '1.2.3.4')
        self.assertIn('没有解析到来访 IP', error)


class SiteMergeTest(unittest.TestCase):
    def test_merge_adds_new_node_and_keeps_manual(self):
        site = dict(voice_routes={'us1': 'us1.x', 'us3': 'manual.us3.x'},
                    web_servers=[dict(host='us1.x', ws_path='/ws'), dict(host='manual.us3.x', ws_path='/ws-us3')])
        nodes = {'us3': {'host': 'us3.x', 'ws_port': 18090}, 'us4': {'host': 'us4.x', 'ws_port': 18091},
                 'nows': {'host': 'nows.x'}, 'broken': 'x', 'nohost': {'ws_port': 1}}
        site_config.merge_nodes(site, nodes)
        self.assertEqual(site['voice_routes']['us3'], 'manual.us3.x')   # 手写优先
        self.assertEqual(site['voice_routes']['us4'], 'us4.x')
        self.assertEqual(site['voice_routes']['nows'], 'nows.x')         # 有线路，没隧道就不进 WSS 列表
        self.assertNotIn('broken', site['voice_routes'])
        self.assertNotIn('nohost', site['voice_routes'])
        paths = [s['ws_path'] for s in site['web_servers']]
        self.assertEqual(paths, ['/ws', '/ws-us3', '/ws-us4'])

    def test_merge_ignores_non_dict(self):
        site = dict(voice_routes={'us1': 'a'}, web_servers=[])
        self.assertEqual(site_config.merge_nodes(site, ['x']), site)


if __name__ == '__main__':
    unittest.main()
