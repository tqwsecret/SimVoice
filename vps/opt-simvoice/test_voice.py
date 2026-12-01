import json, tempfile, threading, unittest, urllib.request, urllib.error
from http.server import ThreadingHTTPServer
import server

class VoiceTest(unittest.TestCase):
    def test_private_provisioning(self):
        for configured in (False, True):
            with self.subTest(configured=configured), tempfile.TemporaryDirectory() as tmp:
                db=tmp+'/db'; server.init(db)
                credentials=dict(host='voip.example.test',port=5080,username='1003',password='s'*48)
                http=ThreadingHTTPServer(('127.0.0.1',0), server.handler(db,'a'*32,'d'*32,credentials if configured else None))
                thread=threading.Thread(target=http.serve_forever); thread.start()
                def fetch(token, route='voice/account'):
                    req=urllib.request.Request(f'http://127.0.0.1:{http.server_port}/v1/'+route,headers={'Authorization':'Bearer '+token})
                    try: response=urllib.request.urlopen(req)
                    except urllib.error.HTTPError as e: response=e
                    with response: return response.status, response.headers, json.load(response)
                try:
                    for token in ('', 'd'*32, 'wrong'):
                        status,_,body=fetch(token)
                        self.assertEqual(status,401); self.assertNotIn('password',body)
                    status,headers,body=fetch('a'*32)
                    self.assertEqual(status,200 if configured else 503)
                    self.assertEqual(headers['Cache-Control'],'no-store')
                    if configured:
                        # App 的凭据保持原样；另外多一份 WebRTC 端点（账号编号 × 10000 + 1，管理员是 10001）。
                        self.assertEqual({key: body[key] for key in credentials}, credentials)
                        web=body.get('web') or {}
                        self.assertEqual(web.get('host'),'voip.example.test')
                        self.assertEqual(web.get('username'),'10001')
                        self.assertTrue(web.get('password'))
                        self.assertEqual(web.get('ws_path'),'/ws')
                    self.assertEqual(fetch('a'*32,'status')[2]['calls_enabled'],configured)
                finally: http.shutdown(); thread.join(); http.server_close()

if __name__=='__main__': unittest.main()
