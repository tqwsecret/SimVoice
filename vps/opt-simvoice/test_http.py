"""Real loopback HTTP round trip against a temporary database; no SIM or Telegram."""
import json
import tempfile
import threading
import unittest
import urllib.request
import uuid
from http.server import ThreadingHTTPServer
import server

class HTTPTest(unittest.TestCase):
    def test_real_network_round_trip(self):
        with tempfile.TemporaryDirectory() as folder:
            path=folder+'/test.db'
            server.init(path)
            http=ThreadingHTTPServer(('127.0.0.1',0),server.handler(path,'a'*32,'d'*32))
            thread=threading.Thread(target=http.serve_forever,daemon=True)
            thread.start()
            def call(route, body=None, device=False):
                request=urllib.request.Request('http://127.0.0.1:'+str(http.server_port)+'/v1/'+route,
                    data=json.dumps(body).encode() if body is not None else None,
                    headers={'Authorization':'Bearer '+('d' if device else 'a')*32})
                with urllib.request.urlopen(request,timeout=3) as response: return json.load(response)
            try:
                call('device/incoming',dict(id='network:1',number='9295550105',region='NANP',body='真实 HTTP 测试'),True)
                self.assertEqual(call('messages')[0]['number'],'+19295550105')
                command=call('messages',dict(id=str(uuid.uuid4()),number='+19295550105',body='模拟设备，绝不调用 SIM'))
                self.assertEqual(call('device/poll',{'ready':True},True)['command']['id'],command['id'])
                call('device/result',dict(id=command['id'],status='submitted'),True)
                self.assertEqual(call('messages')[0]['status'],'submitted')
            finally:
                http.shutdown(); thread.join(); http.server_close()

if __name__=='__main__': unittest.main()
