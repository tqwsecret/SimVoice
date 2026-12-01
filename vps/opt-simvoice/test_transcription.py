import tempfile,unittest
from unittest.mock import patch
from pathlib import Path
import server,voice_storage as storage,transcription as jobs
import transcribe_worker as worker
class TranscriptionTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.root=self.tmp.name;storage.init(self.root,server.DEFAULTS)
  self.ident=storage.start(self.root,'test','inbound','automatic')
 def tearDown(self):self.tmp.cleanup()
 def ready(self):
  with storage.connection(self.root) as db:db.execute("UPDATE recordings SET status='ready' WHERE id=?",(self.ident,))
 def test_only_ready_and_idempotent(self):
  jobs.enqueue(self.root);self.assertIsNone(jobs.claim(self.root));self.ready()
  jobs.enqueue(self.root);jobs.enqueue(self.root);self.assertEqual(jobs.claim(self.root),self.ident);self.assertIsNone(jobs.claim(self.root))
  jobs.complete(self.root,self.ident,'hello');jobs.enqueue(self.root);self.assertIsNone(jobs.claim(self.root))
  self.assertEqual(storage.listing(self.root)[0]['transcript'],'hello')
 def test_delete_processing_never_resurrects(self):
  self.ready();jobs.enqueue(self.root);jobs.claim(self.root);storage.delete(self.root,self.ident)
  jobs.complete(self.root,self.ident,'must disappear');jobs.enqueue(self.root)
  with storage.connection(self.root) as db:self.assertEqual(db.execute('SELECT count(*) FROM transcripts').fetchone()[0],0)
 def test_interrupted_retry_and_bounded_recovery(self):
  self.ready();jobs.enqueue(self.root)
  for _ in range(3):self.assertEqual(jobs.claim(self.root),self.ident);jobs.recover(self.root)
  self.assertIsNone(jobs.claim(self.root));jobs.retry(self.root,self.ident);self.assertEqual(jobs.claim(self.root),self.ident)
  jobs.defer(self.root,self.ident);self.assertEqual(jobs.claim(self.root),self.ident)
 def test_worker_disabled_and_call_busy(self):
  self.ready()
  with patch.object(worker,'ROOT',self.root),patch.object(worker,'idle',return_value=True),patch.object(worker,'transcribe') as run:
   worker.main();run.assert_not_called()
  prefs=dict(server.DEFAULTS,transcribe=True);storage.save_settings(self.root,prefs)
  with patch.object(worker,'ROOT',self.root),patch.object(worker,'idle',return_value=False),patch.object(worker,'transcribe') as run:
   worker.main();run.assert_not_called()
  with patch.object(worker,'ROOT',self.root),patch.object(worker,'idle',return_value=True),patch.object(worker,'transcribe',side_effect=worker.Busy()):worker.main()
  self.assertEqual(storage.listing(self.root)[0]['transcript_status'],'queued')
  with patch.object(worker,'ROOT',self.root),patch.object(worker,'idle',return_value=True),patch.object(worker,'transcribe',return_value='local result'):worker.main()
  self.assertEqual(storage.listing(self.root)[0]['transcript'],'local result')
 def test_sanitize_drops_hallucinations(self):
  self.assertEqual(worker.sanitize('不可不可 不可不可 不可不可 不可不可'),'')
  self.assertEqual(worker.sanitize('请不吝点赞 订阅 转发 打赏支持'),'')
  self.assertEqual(worker.sanitize('吃飯嗎?吃了嗎?'),'吃飯嗎?吃了嗎?')
  self.assertEqual(worker.sanitize('好的 好的 好的'),'好的 好的 好的')
  # 检测到中文却吐波兰语：跨语言幻觉，按空文本处理
  self.assertEqual(worker.sanitize('Elena błuka baja, błuka','zh'),'')
  self.assertEqual(worker.sanitize('Elena błuka baja, błuka','pl'),'')
  self.assertEqual(worker.sanitize('hello there','en'),'hello there')
  self.assertEqual(worker.sanitize('你好，我是小明','zh'),'你好，我是小明')
  # 中文里的连续重复（SenseVoice 在退化音频上会吐「你你好你你好…」）
  self.assertEqual(worker.sanitize('你你好你你好你你好你你好','zh'),'')
  self.assertEqual(worker.sanitize('你今天吃饭了吗','zh'),'你今天吃饭了吗')
  # 前半句听得清、结尾是复读幻觉：保留前半句，砍掉尾巴
  self.assertEqual(worker.sanitize('吃饭了吗吃饭了吗吃饭了吗','zh'),'')
  # 没有规律的高频复读（「不卡卡卡不卡…」）→ 整段判为幻觉
  self.assertEqual(worker.sanitize('吃饭了去吃饭的不太难的卡不卡卡卡不卡不卡不卡不卡卡卡不卡不卡不卡。','zh'),'')
 def test_long_recording_splits_into_short_chunks(self):
  import wave
  file=storage.path(self.root,self.ident)
  with wave.open(str(file),'wb') as w:
   w.setnchannels(1);w.setsampwidth(2);w.setframerate(8000);w.writeframes(b'\0\0'*8000*100)
  storage.finish(self.root,self.ident)
  seen=[]
  def fake(path,language='auto'):
   with wave.open(str(path),'rb') as chunk: seen.append(chunk.getnframes()/chunk.getframerate())
   return 'x'
  with patch.object(worker,'idle',return_value=True),patch.object(worker,'run_sensevoice',fake),patch.object(worker,'call_settings',return_value={'transcribe':True}):
   self.assertEqual(worker.transcribe(self.root,self.ident),'x\nx\nx')
  self.assertEqual(len(seen),3)
  self.assertLessEqual(max(seen),45)    # 超过约 70 秒的一段会被 448M 内存上限杀掉
  self.assertAlmostEqual(sum(seen),100,places=2)
if __name__=='__main__':unittest.main()
