import tempfile,unittest,json,os
from datetime import datetime,timedelta,timezone
from unittest.mock import patch
import server,voice_storage as storage,transcription as jobs,tg_notify
import transcribe_worker as worker
class TelegramNotifyTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.root=self.tmp.name;storage.init(self.root,server.DEFAULTS)
  self.ident=storage.start(self.root,'+19295550105','inbound','automatic')
  # notify 只在「归属已验证」时才入队：夹具补一份策略表（设备 1 → 管理员 1）。
  with open(os.path.join(self.root,'policy.json'),'w') as f: json.dump({'admin':1,'devices':{'1':1}},f)
  # 管理员没配自己的 bot 时回落全局 env；测试里给 admin 一个全局目标。
  env=patch.dict(os.environ,{'SIMVOICE_TELEGRAM_API':'https://api.telegram.org/botTEST/sendMessage',
                             'SIMVOICE_TELEGRAM_CHAT_ID':'42'})
  env.start();self.addCleanup(env.stop)
 def test_api_queues_without_sender_credentials(self):
  with patch.dict(os.environ, {}, clear=True):
   server.enqueue_telegram(self.root,'device:regression','synthetic',owner_id=1)
  self.assertEqual(len(self.rows()),1)
  with patch.object(tg_notify,'send',return_value=None) as send:
   tg_notify.run(self.root)
  self.assertEqual(send.call_args.args[1],1)
  self.assertEqual(self.rows()[0]['status'],'sent')

 def test_unconfigured_user_never_uses_admin_target(self):
  with patch.dict(os.environ, {}, clear=True):
   server.enqueue_telegram(self.root,'device:private','synthetic',owner_id=2)
  with patch.object(tg_notify,'send',return_value=None) as send:
   tg_notify.run(self.root)
  send.assert_not_called()

 def tearDown(self):self.tmp.cleanup()
 def transcribe(self,text='你好'):
  with storage.connection(self.root) as db:db.execute("UPDATE recordings SET status='ready',duration=6.2 WHERE id=?",(self.ident,))
  jobs.enqueue(self.root);self.assertEqual(jobs.claim(self.root),self.ident);jobs.complete(self.root,self.ident,text)
 def rows(self):
  with storage.connection(self.root) as db:return [dict(r) for r in db.execute('SELECT * FROM tg_outbox')]
 def _setup_push_policy(self, owner_id, tokens, notify_app=1, disabled=0):
  # 模拟 write_policy 成功后的状态：voice 库缓存（status=ok）+ 主库权威夹具。
  # 发送器现在会在投递前读主库复核归属/停用/notify_app，所以主库必须存在且一致。
  main=os.path.join(self.tmp.name,'main.sqlite3')
  server.init(main)
  with server.connect(main) as db:
   db.execute("INSERT INTO user_preferences(owner_id,data) VALUES(?,?) "
              "ON CONFLICT(owner_id) DO UPDATE SET data=excluded.data",
              (owner_id,json.dumps(dict(server.DEFAULTS,notify_app=bool(notify_app)))))
   db.execute("UPDATE users SET disabled=? WHERE id=?", (disabled, owner_id))
   db.execute("DELETE FROM push_tokens WHERE user_id=?", (owner_id,))
   for token in tokens:
    db.execute("INSERT INTO push_tokens(token,user_id,name,kind,cancel_voip,created_at,updated_at) "
               "VALUES(?,?,?,?,?,?,?)", (token, owner_id, 'test', 'alert', 0, 0.0, 0.0))
   db.commit()
  with storage.connection(self.root) as db:
   tg_notify.init(db)
   db.execute("INSERT INTO policy_state(key,value) VALUES('status','ok') "
              "ON CONFLICT(key) DO UPDATE SET value='ok'")
   db.execute("INSERT INTO policy_state(key,value) VALUES('main_db',?) "
              "ON CONFLICT(key) DO UPDATE SET value=excluded.value",(os.path.abspath(main),))
   db.execute("INSERT INTO policy_account(owner_id,disabled,notify_app,notify_telegram) "
              "VALUES(?,?,?,1) ON CONFLICT(owner_id) DO UPDATE SET "
              "disabled=excluded.disabled, notify_app=excluded.notify_app",
              (owner_id, disabled, notify_app))
   db.execute("DELETE FROM policy_push_token WHERE owner_id=?", (owner_id,))
   for token in tokens:
    db.execute("INSERT INTO policy_push_token(token,owner_id,disabled) VALUES(?,?,?)",
               (token, owner_id, disabled))
   db.commit()
 def test_single_idempotent_message_after_done(self):
  tg_notify.notify(self.root,self.ident);self.assertEqual(self.rows(),[]) # No transcript yet.
  self.transcribe();tg_notify.notify(self.root,self.ident);tg_notify.notify(self.root,self.ident)
  rows=self.rows();self.assertEqual(len(rows),1);self.assertEqual(rows[0]['status'],'queued')
  with storage.connection(self.root) as db:created=db.execute('SELECT created_at FROM recordings WHERE id=?',(self.ident,)).fetchone()[0]
  stamp=datetime.fromtimestamp(created,timezone(timedelta(hours=8))).strftime('%Y-%m-%d %H:%M')
  self.assertEqual(rows[0]['message'],'📞 通话转写\n号码: +19295550105\n方向: 来电\n时间: '+stamp+'\n时长: 6 秒\n内容:\n你好')
 def test_empty_text_is_not_queued(self):
  self.transcribe('   ');tg_notify.notify(self.root,self.ident);self.assertEqual(self.rows(),[])
 def test_switch_off_skips_and_cancels_pending(self):
  self.transcribe()
  storage.save_settings(self.root,dict(server.DEFAULTS,notify_telegram=False))
  # TG 关了也会入队（为了推手机通知），只是 run() 不再发 TG。
  tg_notify.notify(self.root,self.ident);self.assertEqual(len(self.rows()),1)
  storage.save_settings(self.root,server.DEFAULTS);tg_notify.notify(self.root,self.ident)
  self.assertEqual(len(self.rows()),1)
  storage.save_settings(self.root,dict(server.DEFAULTS,notify_telegram=False));tg_notify.run(self.root)
  self.assertEqual(self.rows(),[])
 def test_sender_marks_sent(self):
  self.transcribe();tg_notify.notify(self.root,self.ident)
  with patch.object(tg_notify,'send',return_value=None):tg_notify.run(self.root)
  rows=self.rows();self.assertEqual((rows[0]['status'],rows[0]['attempts'],rows[0]['error']),('sent',0,''));self.assertTrue(rows[0]['sent_at'])
 def test_sender_bounded_retries_then_failed(self):
  self.transcribe();tg_notify.notify(self.root,self.ident)
  with patch.object(tg_notify,'send',return_value='network'):
   for _ in range(3):tg_notify.run(self.root)
  rows=self.rows();self.assertEqual((rows[0]['status'],rows[0]['attempts'],rows[0]['error']),('failed',3,'network'))
  with patch.object(tg_notify,'send',return_value=None):tg_notify.run(self.root)
  self.assertEqual(self.rows()[0]['status'],'failed')
 def test_interrupted_send_is_not_resent(self):
  # 这条原来叫 test_one_message_per_run_and_interrupted_recovery，断言的是
  # 「上一轮被中断的 sending 会改回 queued 并被重发」。但 Telegram 可能其实已经收到了那条消息，
  # 重发就会造成接收方重复收到。行为已改为把 sending 标成 'unknown' 且不再重发；
  # 测试跟着改成断言新语义——新断言比旧的更严：它要求 send 根本不被调用。
  self.transcribe();tg_notify.notify(self.root,self.ident)
  with storage.connection(self.root) as db:db.execute("UPDATE tg_outbox SET status='sending'")
  with patch.object(tg_notify,'send',return_value=None) as sender:tg_notify.run(self.root)
  self.assertFalse(sender.called) # 中断过的 sending 不再重发
  self.assertEqual(self.rows()[0]['status'],'unknown')
  self.assertEqual(self.rows()[0]['attempts'],0)
  storage.delete(self.root,self.ident);self.assertEqual(self.rows(),[])
 def test_worker_queues_after_transcription(self):
  storage.save_settings(self.root,dict(server.DEFAULTS,transcribe=True))
  with storage.connection(self.root) as db:db.execute("UPDATE recordings SET status='ready',duration=6.2 WHERE id=?",(self.ident,))
  with patch.object(worker,'ROOT',self.root),patch.object(worker,'idle',return_value=True),patch.object(worker,'transcribe',return_value='本地结果'):worker.main()
  rows=self.rows();self.assertEqual(len(rows),1);self.assertIn('本地结果',rows[0]['message'])
 def test_account_bot_takes_priority_and_owner_is_recorded(self):
  token='123456789:'+'A'*30
  with storage.connection(self.root) as db:
   tg_notify.init(db);tg_notify.save_account(db,1,token,'-1009',True)
  api,chat=tg_notify.target(self.root,1)
  self.assertEqual(chat,'-1009');self.assertIn(token,api)
  self.transcribe();tg_notify.notify(self.root,self.ident)
  self.assertEqual(self.rows()[0]['owner_id'],1)
 def test_unconfigured_regular_account_is_not_queued(self):
  # 【每账号 TG】普通账号没配自己的 bot：不发 TG、也不借用管理员的全局 env。
  # 但会先入队推一次手机通知，run() 发现没 TG 目标就清掉。
  with open(os.path.join(self.root,'policy.json'),'w') as f:
   json.dump({'admin':1,'devices':{'1':2}},f)
  self.transcribe();tg_notify.notify(self.root,self.ident)
  self.assertEqual(len(self.rows()),1)   # 入队等 APNs
  tg_notify.run(self.root)
  self.assertEqual(self.rows(),[])        # 没 TG 目标，run() 清掉
 def test_disabled_account_does_not_fall_back_to_global(self):
  # 明确配置后又关掉：管理员也不能再收到（否则会出现「关了还收到」）。
  with storage.connection(self.root) as db:
   tg_notify.init(db);tg_notify.save_account(db,1,'123456789:'+'A'*30,'-1009',False)
  self.assertEqual(tg_notify.target(self.root,1),('',''))
 def test_run_drops_pending_when_account_turns_off(self):
  self.transcribe();tg_notify.notify(self.root,self.ident)
  self.assertEqual(len(self.rows()),1)
  with open(os.path.join(self.root,'policy.json'),'w') as f:
   json.dump({'admin':1,'accounts':{'1':{'notify_telegram':False}},'devices':{'1':1}},f)
  tg_notify.run(self.root);self.assertEqual(self.rows(),[])
 def test_backlog_does_not_repeat_phone_push(self):
  self.transcribe();tg_notify.notify(self.root,self.ident)
  first=self.ident
  self.ident=storage.start(self.root,'synthetic','inbound','automatic')
  self.transcribe();tg_notify.notify(self.root,self.ident)
  with patch.object(tg_notify,'push_transcript_apns') as push, patch.object(tg_notify,'send',return_value=None):
   tg_notify.run(self.root);tg_notify.run(self.root)
  self.assertEqual([c.args[2] for c in push.call_args_list],[first,self.ident])

 def test_telegram_retries_do_not_repeat_phone_push(self):
  self.transcribe();tg_notify.notify(self.root,self.ident)
  with patch.object(tg_notify,'push_transcript_apns') as push, patch.object(tg_notify,'send',return_value='network'):
   for _ in range(3):tg_notify.run(self.root)
  self.assertEqual(push.call_count,1)
  self.assertEqual(self.rows()[0]['status'],'failed')

 def test_deleted_tg_queue_does_not_reset_phone_push(self):
  self.transcribe();tg_notify.notify(self.root,self.ident)
  storage.save_settings(self.root,dict(server.DEFAULTS,notify_telegram=False))
  with patch.object(tg_notify,'push_transcript_apns') as push:
   tg_notify.run(self.root)
   tg_notify.notify(self.root,self.ident)
   tg_notify.run(self.root)
  self.assertEqual(push.call_count,1)

 def test_interrupted_phone_attempt_is_not_replayed(self):
  self.transcribe();tg_notify.notify(self.root,self.ident)
  with patch.object(tg_notify,'push_transcript_apns',side_effect=RuntimeError('interrupted')):
   with self.assertRaises(RuntimeError):tg_notify.run(self.root)
  with patch.object(tg_notify,'push_transcript_apns') as push, patch.object(tg_notify,'send',return_value=None):
   tg_notify.run(self.root)
  push.assert_not_called()

 def test_sender_waits_for_phone_request(self):
  self._setup_push_policy(1, ['a'*64])
  with patch.object(tg_notify.apns,'enqueue') as enqueue:
   tg_notify.push_transcript_apns(self.root,1,self.ident)
  self.assertFalse(enqueue.call_args.kwargs['background'])

 def test_migration_does_not_replay_legacy_alerts(self):
  self.transcribe();tg_notify.notify(self.root,self.ident)
  with storage.connection(self.root) as db:
   db.execute('DROP TABLE transcript_push')
   tg_notify.init(db)
   self.assertEqual(db.execute('SELECT state FROM transcript_push WHERE id=?',(self.ident,)).fetchone()[0],'unknown')
  with patch.object(tg_notify,'push_transcript_apns') as push, patch.object(tg_notify,'send',return_value=None):
   tg_notify.run(self.root)
  push.assert_not_called()

 def test_notify_app_off_sends_no_transcript_push(self):
  # App 通知关了：转写完成不能再调 APNs（修复前策略里没有这个字段，照发）。
  self._setup_push_policy(1, ['a'*64], notify_app=0)
  with patch.object(tg_notify.apns,'enqueue') as enqueue:
   tg_notify.push_transcript_apns(self.root,1,self.ident)
  enqueue.assert_not_called()
 def test_notify_app_on_still_sends_one_transcript_push(self):
  self._setup_push_policy(1, ['a'*64], notify_app=1)
  with patch.object(tg_notify.apns,'enqueue') as enqueue:
   tg_notify.push_transcript_apns(self.root,1,self.ident)
  self.assertEqual(enqueue.call_count,1)

if __name__=='__main__':unittest.main()
