""" 语音节点同步：主控发状态、节点落地、录音回传。"""
import io
import json
import tempfile
import unittest
import wave
from unittest.mock import patch
from pathlib import Path

import node_ingest
import node_sync
import voice_storage as storage


def wav_bytes(seconds=1):
    raw = io.BytesIO()
    with wave.open(raw, 'wb') as out:
        out.setnchannels(1); out.setsampwidth(2); out.setframerate(8000)
        out.writeframes(b'\0\0' * 8000 * seconds)
    return raw.getvalue()


class NodeTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.main = self.folder.name + '/main'
        self.node = self.folder.name + '/node'
        storage.init(self.main, {'answer_mode': 'off'})
        storage.init(self.node, {'answer_mode': 'off'})
        self.ident = 'a' * 32

    def tearDown(self):
        self.folder.cleanup()

    def send(self, ident=None, number='+8610000'.encode().hex(), device='2'):
        node_ingest.ingest(self.main, (ident or self.ident, device, 'outbound', 'manual', '1793700000.5', number),
                           io.BytesIO(wav_bytes()))

    def test_recording_lands_ready_with_device_and_is_idempotent(self):
        self.send()
        self.send()    # 回执丢失后重传
        rows = storage.listing(self.main)
        self.assertEqual([(r['id'], r['number'], r['device_id']) for r in rows], [(self.ident, '+8610000', 2)])
        self.assertEqual(rows[0]['duration'], 1)
        self.assertEqual(rows[0]['transcript_status'], 'not_requested')

    def test_bad_metadata_is_refused_without_writing(self):
        for args in (('../../etc', '2', 'outbound', 'manual', '1.0', ''),
                     (self.ident, 'x', 'outbound', 'manual', '1.0', ''),
                     (self.ident, '2', 'sideways', 'manual', '1.0', ''),
                     (self.ident, '2', 'outbound', 'rm', '1.0', ''),
                     (self.ident, '2', 'outbound', 'manual', 'now', ''),
                     (self.ident, '2', 'outbound', 'manual', '1.0', 'zz')):
            with self.assertRaises(ValueError):
                node_ingest.ingest(self.main, args, io.BytesIO(b''))
        self.assertEqual(list((Path(self.main) / 'recordings').iterdir()), [])

    def test_retry_recovers_file_renamed_before_database_commit(self):
        storage.path(self.main, self.ident).write_bytes(wav_bytes())
        self.assertEqual(storage.listing(self.main), [])
        self.send()
        self.assertEqual([row['id'] for row in storage.listing(self.main)], [self.ident])

    def test_oversized_upload_is_bounded_and_temp_file_removed(self):
        with patch.object(node_ingest, 'MAX_AUDIO', 32):
            with self.assertRaises(ValueError):
                self.send()
        self.assertEqual(list((Path(self.main) / 'recordings').iterdir()), [])

    def test_state_round_trip_including_cleared_override(self):
        (Path(self.main) / 'policy.json').write_text(json.dumps({'admin': 1, 'devices': {'2': 1}, 'push_tokens': {'t': 1},
                                                                'endpoints': {'1003': {'owner': 1, 'secret': 'x'}}}))
        storage.save_settings(self.main, {'answer_mode': 'immediate', 'recording': 'all'})
        storage.save_device_settings(self.main, 2, {'answer_mode': 'after_delay'})
        storage.save_device_settings(self.node, 9, {'answer_mode': 'off'})
        node_sync.apply_state(self.node, json.loads(json.dumps(node_ingest.state(self.main))))
        self.assertEqual(storage.policy(self.node)['devices'], {'2': 1})
        self.assertNotIn('push_tokens', storage.policy(self.node))
        self.assertEqual(storage.policy(self.node)['endpoints'], {'1003': {'owner': 1}})
        self.assertEqual(storage.settings(self.node)['recording'], 'all')
        self.assertEqual(storage.device_settings(self.node, 2), {'answer_mode': 'after_delay'})
        self.assertEqual(storage.device_settings(self.node, 9), {})

    def endpoint_conf(self):
        conf = Path(self.folder.name) / 'asterisk'
        conf.mkdir()
        (conf / 'pjsip.conf').write_text('''[1001]
type=endpoint
auth=auth-1001
dtmf_mode=inband
[auth-1001]
type=auth
username=1001
password=gatewaysecret1
[1001]
type=aor
[1102]
type=endpoint
auth=auth-1102
[auth-1102]
type=auth
username=1102
password=unusedslotpass
''')
        (conf / 'simvoice-app.conf').write_text('''[1003]
type=endpoint
auth=simvoice-app-auth
dtmf_mode=rfc4733
[simvoice-app-auth]
type=auth
username=1003
password=appsecretvalue1
''')
        return conf

    def test_only_assigned_endpoints_are_exported(self):
        found = node_ingest.voice_endpoints({'device_endpoints': {'1': '1001'}, 'endpoints': {'1003': {'owner': 1}}},
                                            self.endpoint_conf())
        self.assertEqual(found['gateways'], [dict(endpoint='1001', username='1001', password='gatewaysecret1',
                                                  dtmf_mode='inband')])
        self.assertEqual([x['endpoint'] for x in found['apps']], ['1003'])    # 没分配的 1102 不下发

    def test_endpoints_render_and_only_reload_on_change(self):
        target = Path(self.folder.name) / 'node.conf'
        data = node_ingest.voice_endpoints({'device_endpoints': {'1': '1001'}, 'endpoints': {'1003': {}}},
                                           self.endpoint_conf())
        self.assertTrue(node_sync.apply_endpoints(data, target, reload=False))
        text = target.read_text()
        self.assertIn('dtmf_mode=inband', text)
        self.assertIn('context=from-device', text)
        self.assertIn('context=from-simvoice-voice', text)
        self.assertIn('auth=auth-1003', text)
        self.assertFalse(node_sync.apply_endpoints(data, target, reload=False))
        self.assertFalse(node_sync.apply_endpoints({'gateways': [], 'apps': []}, target, reload=False))
        self.assertEqual(target.read_text(), text)    # 主控发空列表不能清掉现有账号

    def test_bad_endpoint_value_is_refused(self):
        bad = dict(gateways=[dict(endpoint='1001', username='1001', password='x\n[evil]', dtmf_mode='info')],
                   apps=[dict(endpoint='1003', username='1003', password='appsecretvalue1', dtmf_mode='rfc4733')])
        with self.assertRaises(ValueError):
            node_sync.apply_endpoints(bad, Path(self.folder.name) / 'x.conf', reload=False)
        self.assertFalse((Path(self.folder.name) / 'x.conf').exists())

    def test_reload_confirmed_needs_explicit_success(self):
        ok = "Module 'res_pjsip.so' reloaded successfully.\n"
        self.assertTrue(node_sync.reload_confirmed(ok))
        self.assertFalse(node_sync.reload_confirmed(""))
        self.assertFalse(node_sync.reload_confirmed(ok + "The module 'res_pjsip.so' reported a reload failure.\n"))
        self.assertFalse(node_sync.reload_confirmed("Module load is queued and will be reloaded later.\n"))

    def test_reload_failure_keeps_pending_and_retries(self):
        target = Path(self.folder.name) / 'node.conf'
        data = node_ingest.voice_endpoints({'device_endpoints': {'1': '1001'}, 'endpoints': {'1003': {}}},
                                           self.endpoint_conf())
        calls = []
        class Result:
            def __init__(self, out): self.returncode, self.stdout, self.stderr = 0, out, b''
        outputs = [b"The module 'res_pjsip.so' reported a reload failure.\n",
                   b"Module 'res_pjsip.so' reloaded successfully.\n"]
        real_run, real_chown, real_missing = node_sync.subprocess.run, node_sync.os.chown, node_sync.missing_endpoints
        node_sync.subprocess.run = lambda *a, **k: (calls.append(a), Result(outputs[len(calls) - 1]))[1]
        node_sync.os.chown = lambda *a, **k: None
        node_sync.missing_endpoints = lambda endpoints: []
        try:
            with self.assertRaises(RuntimeError):
                node_sync.apply_endpoints(data, target)       # 退出码 0 但输出失败：不算成功
            self.assertTrue(node_sync.apply_endpoints(data, target))   # 文件没变，也要再重载
            self.assertEqual(len(calls), 2)
            self.assertFalse(node_sync.apply_endpoints(data, target))  # 成功后才不再重载
        finally:
            node_sync.subprocess.run, node_sync.os.chown = real_run, real_chown
            node_sync.missing_endpoints = real_missing

    def test_missing_endpoints_parses_show_output(self):
        class Result:
            stdout = (b" Endpoint:  <Endpoint/CID.....>  <State>\n Endpoint:  1001   Not in use   0 of inf\n"
                      b" Endpoint:  10001  Unavailable   0 of inf\n")
        real = node_sync.subprocess.run
        node_sync.subprocess.run = lambda *a, **k: Result()
        try:
            data = dict(gateways=[dict(endpoint='1001')], apps=[dict(endpoint='1003')], web=[dict(endpoint='10001')])
            self.assertEqual(node_sync.missing_endpoints(data), ['1003'])
        finally:
            node_sync.subprocess.run = real

    def test_relay_gateway_gets_media_address(self):
        # 走阿里云中转的网关：SDP 报中转 IP；其余网关不带 media_address。
        policy = {'device_endpoints': {'1': '1001', '2': '1102'}, 'endpoints': {'1003': {}},
                  'relay_endpoints': {'1102': '203.0.113.50'}}
        data = node_ingest.voice_endpoints(policy, self.endpoint_conf())
        by_name = {item['endpoint']: item for item in data['gateways']}
        self.assertEqual(by_name['1102']['media_address'], '203.0.113.50')
        self.assertNotIn('media_address', by_name['1001'])
        text = node_sync.render_endpoints(data)
        section = text.split('[1102]')[1].split('[auth-1102]')[0]
        self.assertIn('media_address=203.0.113.50', section)
        self.assertNotIn('media_address', text.split('[1001]')[1].split('[auth-1001]')[0])
        by_name['1102']['media_address'] = '1.2.3.4\n[evil]'
        with self.assertRaises(ValueError):
            node_sync.render_endpoints(data)

    def test_five_digit_web_endpoint_renders(self):
        data = dict(gateways=[dict(endpoint='1001', username='1001', password='gatewaysecret1', dtmf_mode='info')],
                    apps=[dict(endpoint='1003', username='1003', password='appsecretvalue1', dtmf_mode='rfc4733')],
                    web=[dict(endpoint='10001', username='10001', password='websecretvalue1')])
        text = node_sync.render_endpoints(data)
        self.assertIn('[10001]', text)
        self.assertIn('webrtc=yes', text)
        data['web'][0]['endpoint'] = '10001x'
        with self.assertRaises(ValueError):
            node_sync.render_endpoints(data)

    def test_empty_policy_never_overwrites_last_good(self):
        (Path(self.node) / 'policy.json').write_text(json.dumps({'admin': 1}))
        with self.assertRaises(ValueError):
            node_sync.apply_state(self.node, {'policy': {}, 'settings': {}})
        self.assertEqual(storage.policy(self.node), {'admin': 1})

    def test_only_finished_recordings_are_pending_and_forget_removes_them(self):
        ident = storage.start(self.node, '+861', 'inbound', 'manual', 2)
        self.assertEqual(node_sync.pending(self.node), [])
        storage.path(self.node, ident).write_bytes(wav_bytes())
        storage.finish(self.node, ident)
        self.assertEqual([r['id'] for r in node_sync.pending(self.node)], [ident])
        node_sync.forget(self.node, ident)
        self.assertEqual(node_sync.pending(self.node), [])
        self.assertFalse(storage.path(self.node, ident).exists())


if __name__ == '__main__':
    unittest.main()
