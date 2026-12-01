import io, json, tempfile, threading, time, unittest, urllib.request, urllib.error, wave
from pathlib import Path
from http.server import ThreadingHTTPServer
import server, voice_storage as storage

class RecordingTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name)/'voice'
        storage.init(self.root,server.DEFAULTS)
    def tearDown(self): self.tmp.cleanup()
    def audio(self, ident):
        with wave.open(str(storage.path(self.root,ident)),'wb') as f:
            f.setnchannels(1); f.setsampwidth(2); f.setframerate(8000); f.writeframes(b'\0\0'*8000)
    def test_finalize_before_exposure_and_idempotency(self):
        ident=storage.start(self.root,'test','inbound','automatic'); self.audio(ident)
        self.assertEqual(storage.listing(self.root),[])
        with self.assertRaises(FileNotFoundError): storage.open_audio(self.root,ident)
        with self.assertRaises(ValueError): storage.delete(self.root,ident)
        storage.finish(self.root,ident); storage.finish(self.root,ident)
        rows=storage.listing(self.root); self.assertEqual(len(rows),1); self.assertEqual(rows[0]['duration'],1)
        storage.delete(self.root,ident); storage.finish(self.root,ident)
        self.assertEqual(storage.listing(self.root),[])
        self.assertFalse(storage.path(self.root,ident).exists())
    def test_missing_and_path_traversal(self):
        ident=storage.start(self.root,'test','inbound','manual'); storage.finish(self.root,ident)
        self.assertEqual(storage.listing(self.root),[])
        for bad in ['../passwd','/etc/passwd','a'*31,'g'*32]:
            with self.assertRaises(ValueError): storage.path(self.root,bad)
    def test_retention_never_deletes_active_recording(self):
        active=storage.start(self.root,'test','inbound','automatic'); self.audio(active)
        done=storage.start(self.root,'test','inbound','automatic'); self.audio(done); storage.finish(self.root,done)
        with storage.connection(self.root) as db: db.execute('UPDATE recordings SET created_at=?',(time.time()-40*86400,))
        self.assertEqual(storage.cleanup(self.root),1)
        self.assertTrue(storage.path(self.root,active).exists())
    def test_authenticated_http_and_runtime_preferences(self):
        path=str(Path(self.tmp.name)/'sms.db'); server.init(path)
        http=ThreadingHTTPServer(('127.0.0.1',0),server.handler(path,'a'*32,'d'*32,voice_root=str(self.root)))
        thread=threading.Thread(target=http.serve_forever); thread.start()
        def req(route,token='a'*32,data=None):
            request=urllib.request.Request(f'http://127.0.0.1:{http.server_port}/v1/'+route,headers={'Authorization':'Bearer '+token},data=None if data is None else json.dumps(data).encode())
            try: response=urllib.request.urlopen(request)
            except urllib.error.HTTPError as e: response=e
            with response: return response.status,response.headers,response.read()
        try:
            ident=storage.start(self.root,'test','inbound','automatic'); self.audio(ident)
            self.assertEqual(req('recordings/'+ident+'/audio')[0],404)
            storage.finish(self.root,ident)
            for route in ['recordings','recordings/'+ident+'/audio']:
                self.assertEqual(req(route,token='d'*32)[0],401)
                self.assertEqual(req(route,token='')[0],401)
            status,headers,audio=req('recordings/'+ident+'/audio')
            self.assertEqual(status,200); self.assertEqual(headers['Cache-Control'],'no-store'); self.assertTrue(audio.startswith(b'RIFF'))
            prefs=dict(server.DEFAULTS,answer_mode='after_delay',recording='automatic',answer_delay=15)
            self.assertEqual(req('settings',data=prefs)[0],200)
            self.assertEqual(storage.settings(self.root),prefs)
            self.assertEqual(json.loads(req('settings')[2]),prefs)
            self.assertEqual(req('recordings/'+ident+'/delete',token='d'*32,data={})[0],401)
            self.assertEqual(req('recordings/'+ident+'/delete',data={})[0],200)
            self.assertEqual(req('recordings/'+ident+'/audio')[0],404)
        finally: http.shutdown(); thread.join(); http.server_close()

if __name__=='__main__': unittest.main()
