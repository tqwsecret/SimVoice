import os,sqlite3,tempfile,unittest
from unittest.mock import patch
import server,tg_commands,tg_notify


class TgCommandTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.path=os.path.join(self.tmp.name,'sms.sqlite3')
  server.init(self.path)
  with tg_commands.connect(self.path) as db:tg_commands.init(db)
  # handle 的事务内复核（E2）要求 state_owner 对应的 users 行存在；多数用例都挂在账号 2 下。
  with server.connect(self.path) as db:
   db.execute("INSERT INTO users(id,email,password_hash,role,created_at,disabled) "
              "VALUES(2,'u2@example.com','x','user',0,0)")
   db.commit()
 def tearDown(self):self.tmp.cleanup()
 def rows(self,sql,args=()):
  with tg_commands.connect(self.path) as db:return [dict(r) for r in db.execute(sql,args)]
 def relay(self,value):
  with tg_commands.connect(self.path) as db:
   db.execute("INSERT INTO device(id,seen) VALUES(1,?) ON CONFLICT(id) DO UPDATE SET seen=excluded.seen",(1,))
   db.execute("UPDATE device SET tg_direct=? WHERE id=1",(value,))
   db.commit()

 def test_normalize_rejects_letters_and_keeps_plus(self):
  # 与设备侧同一口径：只允许数字/开头的+/分隔符；出现字母整条拒绝（不静默删字符）
  self.assertEqual(tg_commands.normalize('+1abc4165550000','302'),None)
  self.assertEqual(tg_commands.normalize('4165x550000','302'),None)
  self.assertEqual(tg_commands.normalize('929 555-0105','302'),'+19295550105')
  self.assertEqual(tg_commands.normalize('+8613800138000','302'),'+8613800138000')
  self.assertEqual(tg_commands.normalize('123','302'),None)

 def test_normalize_uses_sim_country_for_bare_numbers(self):
  # 大陆卡：11 位 1 开头按 +86 补（设备侧老规则只会当北美号，这里按 MCC 修正）
  self.assertEqual(tg_commands.normalize('13800138000','460'),'+8613800138000')
  self.assertEqual(tg_commands.normalize('13800138000','302'),'+13800138000')

 def test_parse_sms_and_reply_forms(self):
  message=dict(text='/sms +19295550105 你好',date=1000)
  with patch.object(tg_commands.time,'time',return_value=1000):
   self.assertEqual(tg_commands.parse_command(message,'302'),('+19295550105','你好',None))
  # 回复本机器人通知的两种卡片格式都要能取出对方号码
  for text in ('📩\n本机号码: +1(905)208-2988 新短信\n\n发送号码：+1(929)888-7909\n发送时间：2026/10/17,01:30:39\n0005',
               '0005\n\n发件号码: +19295550105\n发件时间: 2026-10-17 01:30:39\n#SMS'):
   reply=dict(text='/sms +8613800138000 回复内容',date=1000,reply_to_message=dict(text=text))
   with patch.object(tg_commands.time,'time',return_value=1000):
    self.assertEqual(tg_commands.parse_command(reply,'302'),('+8613800138000','回复内容',None))

 def test_parse_rejects_bad_input_with_notice(self):
  with patch.object(tg_commands.time,'time',return_value=1000):
   self.assertEqual(tg_commands.parse_command(dict(text='/sms +19295550105 你好',date=1),'302'),
                    (None,None,'命令已过期或设备时间未同步，请重新发送。'))
   self.assertEqual(tg_commands.parse_command(dict(text='/sms 无号码 你好',date=1000),'302'),
                    (None,None,'无法识别发送号码。请用 /sms +国家码号码 内容。'))
   self.assertEqual(tg_commands.parse_command(dict(text='随便一句',date=1000),'302'),
                    (None,None,'请使用 /sms 号码 内容，或回复本机器人的短信通知。'))

 def test_relay_gate_only_when_device_cannot_reach_telegram(self):
  # 设备能直连（tg_direct=1）或从没上报过（NULL）时，VPS 一行都不该碰 Telegram
  with tg_commands.connect(self.path) as db:self.assertFalse(tg_commands.device_relay_mode(db))
  self.relay(1)
  with tg_commands.connect(self.path) as db:self.assertFalse(tg_commands.device_relay_mode(db))
  self.relay(0)
  with tg_commands.connect(self.path) as db:self.assertTrue(tg_commands.device_relay_mode(db))

 def test_account_bot_command_goes_to_its_own_device(self):
  # 账号自己的 bot 取回的指令，只能进该账号的设备队列。
  root=os.path.join(self.tmp.name,'voice');server.voice_storage.init(root,server.DEFAULTS)
  with tg_notify.storage.connection(root) as db:
   tg_notify.init(db);tg_notify.save_account(db,2,'123456789:'+'A'*30,'77',True)
  with server.connect(self.path) as db:
   db.execute("INSERT INTO device(id,owner_id,claimed,capabilities,seen,sim_mcc) "
              "VALUES(2,2,1,'sms,voice',1,'460')")
  targets=tg_commands.account_targets(root)
  self.assertEqual(len(targets),1)
  owner,endpoint,chat=targets[0]
  self.assertEqual((owner,chat),(2,'77'));self.assertIn('AAAA',endpoint)
  updates=[{'update_id':5,'message':{'text':'/sms +8613800138000 你好','date':1000,
                                     'chat':{'id':77,'type':'private'},'from':{'id':77}}}]
  with patch.object(tg_commands,'call',side_effect=[{'id':1},updates]),\
       patch.object(tg_commands,'send',return_value=True),\
       patch.object(tg_commands.time,'time',return_value=1000):
   with tg_commands.connect(self.path) as db:
    tg_commands.init(db)
    tg_commands.poll(db,endpoint,chat,'460',2,2,root,state_owner=2,user_env=False)
  rows=self.rows("SELECT id,device_id,owner_id FROM messages")
  self.assertEqual(len(rows),1)
  self.assertEqual((rows[0]['device_id'],rows[0]['owner_id']),(2,2))
  self.assertEqual(self.rows("SELECT offset FROM tg_state_account WHERE owner_id=2")[0]['offset'],6)
  # 全局游标没被账号 bot 的轮询改动
  self.assertEqual(self.rows("SELECT offset FROM tg_state")[0]['offset'],0)

 def test_account_bot_ignores_other_chats_but_advances_cursor(self):
  root=os.path.join(self.tmp.name,'voice');server.voice_storage.init(root,server.DEFAULTS)
  with server.connect(self.path) as db:
   db.execute("INSERT INTO device(id,owner_id,claimed,capabilities,seen) VALUES(2,2,1,'sms',1)")
  updates=[{'update_id':7,'message':{'text':'/sms +8613800138000 你好','date':1000,
                                     'chat':{'id':99,'type':'private'},'from':{'id':99}}}]
  with patch.object(tg_commands,'call',side_effect=[{'id':1},updates]),\
       patch.object(tg_commands,'send',return_value=True):
   with tg_commands.connect(self.path) as db:
    tg_commands.init(db)
    tg_commands.poll(db,'https://example/botX/','77','460',2,2,root,state_owner=2,user_env=False)
  self.assertEqual(self.rows("SELECT * FROM messages"),[])
  self.assertEqual(self.rows("SELECT offset FROM tg_state_account WHERE owner_id=2")[0]['offset'],8)

 def test_update_becomes_queued_command_and_advances_cursor_once(self):
  # 注意：这里必须用字面量字典——'from' 是 Python 关键字，不能写成 dict(from=...)
  update={'update_id':41,'message':{'text':'/sms +19295550105 你好','date':1000,
                                    'chat':{'id':7,'type':'private'},'from':{'id':7}}}
  with patch.object(tg_commands,'chat_id',return_value='7'),patch.object(tg_commands,'send',return_value=True),\
       patch.object(tg_commands.time,'time',return_value=1000):
   with tg_commands.connect(self.path) as db:tg_commands.init(db)
   with tg_commands.connect(self.path) as db:
    tg_commands.handle(db,'https://example/',update,'302')
   # 同一轮里连做两次（模拟「命令插了但崩了」后重读），不能出现第二条
   with tg_commands.connect(self.path) as db:tg_commands.handle(db,'https://example/',update,'302')
  rows=self.rows("SELECT id,number,body,direction,status FROM messages")
  self.assertEqual(len(rows),1)
  self.assertEqual((rows[0]['id'],rows[0]['number'],rows[0]['direction'],rows[0]['status']),
                   ('tg:global:41','+19295550105','outbound','queued'))
  self.assertEqual(self.rows("SELECT offset FROM tg_state")[0]['offset'],42)
  self.assertEqual(len(self.rows("SELECT * FROM tg_commands")),1)

 def test_result_is_reported_back_to_telegram_once(self):
  update={'update_id':9,'message':{'text':'/sms +19295550105 你好','date':1000,
                                   'chat':{'id':7,'type':'private'},'from':{'id':7}}}
  sent=[]
  with patch.object(tg_commands,'chat_id',return_value='7'),patch.object(tg_commands,'send',side_effect=lambda t,*a:sent.append(t) or True),\
       patch.object(tg_commands.time,'time',return_value=1000):
   with tg_commands.connect(self.path) as db:tg_commands.handle(db,'https://example/',update,'302')
  with tg_commands.connect(self.path) as db:db.execute("UPDATE messages SET status='submitted' WHERE id='tg:global:9'");db.commit()
  with patch.object(tg_commands,'send',side_effect=lambda t,*a:sent.append(t) or True):
   for _ in range(2):
    with tg_commands.connect(self.path) as db:tg_commands.report_results(db)
  self.assertEqual(len(sent),2)                     # 一条「已排给设备」+ 一条「已提交运营商」
  self.assertIn('已提交运营商发送',sent[-1])
  self.assertIsNotNone(self.rows("SELECT notified FROM tg_commands")[0]['notified'])

 def test_run_skips_when_device_owns_telegram(self):
  # 设备能直连时必须完全不动 getUpdates（否则会和设备抢指令）
  self.relay(1)
  called=[]
  with patch.object(tg_commands,'api_endpoint',return_value='https://example/botX/'),\
       patch.object(tg_commands,'chat_id',return_value='7'),\
       patch.object(tg_commands,'call',side_effect=lambda *a,**k:called.append(a[1]) or None):
   tg_commands.run(self.path)
  self.assertEqual(called,[])                      # 一次 API 调用都没有


 def test_same_update_id_from_two_account_bots_queues_both(self):
  # update_id 是每个 bot 自己的序列：两个账户的 bot 同时给出 777，
  # 必须各生成一条短信；修复前第二条被 "tg:777" 这个全局主键当成重复吞掉。
  with server.connect(self.path) as db:
   db.execute("INSERT INTO device(id,owner_id,claimed,capabilities,seen) VALUES(2,2,1,'sms',1)")
  endpoints={1:'https://api.telegram.org/bot111:AAA/',2:'https://api.telegram.org/bot222:BBB/'}
  with patch.object(tg_commands,'send',return_value=True),\
       patch.object(tg_commands.time,'time',return_value=1000):
   for owner,device in ((1,1),(2,2)):
    event={'update_id':777,'message':{'text':'/sms +12025550123 owner%d'%owner,'date':1000,
                                      'chat':{'id':owner*11,'type':'private'},'from':{'id':owner*11}}}
    with tg_commands.connect(self.path) as db:
     tg_commands.handle(db,endpoints[owner],event,'302',owner_id=owner,device_id=device,
                        chat=str(owner*11),user_env=False,state_owner=owner)
  rows=self.rows("SELECT id,owner_id,device_id FROM messages ORDER BY owner_id")
  self.assertEqual([(r['owner_id'],r['device_id']) for r in rows],[(1,1),(2,2)])
  self.assertEqual({r['id'] for r in rows},{'tg:111:777','tg:222:777'})
  # 两个账本的游标各自前进，互不影响
  self.assertEqual([r['offset'] for r in self.rows("SELECT offset FROM tg_state_account ORDER BY owner_id")],
                   [778,778])

 def test_replayed_update_from_same_bot_is_still_one_message(self):
  # 同一个 bot 的同一事件重放（崩溃后重读）仍只一条，不能因为换了主键格式变成两条
  endpoint='https://api.telegram.org/bot111:AAA/'
  event={'update_id':7,'message':{'text':'/sms +12025550123 hi','date':1000,
                                  'chat':{'id':11,'type':'private'},'from':{'id':11}}}
  with patch.object(tg_commands,'send',return_value=True),\
       patch.object(tg_commands.time,'time',return_value=1000):
   for _ in range(2):
    with tg_commands.connect(self.path) as db:
     tg_commands.handle(db,endpoint,event,'302',owner_id=1,device_id=1,chat='11',user_env=False,state_owner=1)
  self.assertEqual(len(self.rows("SELECT * FROM messages")),1)
  self.assertEqual(self.rows("SELECT id FROM messages")[0]['id'],'tg:111:7')

 def test_bot_change_resets_cursor_but_unknown_bot_keeps_it(self):
  # 换 bot → update_id 序列不同，必须清零游标（否则新 bot 的指令全被跳过）；
  # 老库补出来的 bot=NULL 时保留旧游标（清零会把已执行过的更新重新发一遍短信）。
  seen=[]
  def api(endpoint,method,payload,timeout=30):
   seen.append((method,dict(payload)))
   return {'id':1} if method=='getMe' else []
  with tg_commands.connect(self.path) as db:
   db.execute("INSERT INTO tg_state_account(owner_id,offset,bot) VALUES(1,500,'999')")
   db.execute("INSERT INTO tg_state_account(owner_id,offset) VALUES(2,500)")
   db.commit()
  with patch.object(tg_commands,'call',side_effect=api):
   for owner,device in ((1,1),(2,2)):
    with tg_commands.connect(self.path) as db:
     tg_commands.poll(db,'https://api.telegram.org/bot111:AAA/','11','302',owner,device,None,
                      state_owner=owner,user_env=False)
  self.assertEqual([p['offset'] for method,p in seen if method=='getUpdates'],[0,500])

 def test_old_schema_gains_bot_column_without_moving_cursor(self):
  # 老库升级：补 bot 列后游标原样保留；重复执行 init 也幂等
  old=os.path.join(self.tmp.name,'legacy.sqlite3')
  db=sqlite3.connect(old)
  db.executescript("CREATE TABLE tg_state(id INTEGER PRIMARY KEY, offset INTEGER NOT NULL DEFAULT 0);"
                   "CREATE TABLE tg_state_account(owner_id INTEGER PRIMARY KEY, offset INTEGER NOT NULL DEFAULT 0);"
                   "INSERT INTO tg_state VALUES(1,500);")
  db.commit();db.close()
  with tg_commands.connect(old) as db:
   tg_commands.init(db);tg_commands.init(db)
   row=db.execute("SELECT offset,bot FROM tg_state WHERE id=1").fetchone()
  self.assertEqual((row['offset'],row['bot']),(500,None))


 def test_legacy_unknown_bot_binds_on_empty_poll_then_change_detected(self):
  # 验收复现：旧库迁移 offset=500、bot=NULL。
  # ① 配 bot111 空轮询：必须绑定 bot111 且**保留** 500（盲目清零会把已执行的更新重放成重复短信）；
  # ② 配置换成 bot222：必须识别换 bot、游标清零——修复前 bot 永远 NULL、检测永不触发，
  #    bot222 低于 500 的更新全被跳过（漏指令）。
  with tg_commands.connect(self.path) as db:
   db.execute("INSERT INTO tg_state_account(owner_id,offset) VALUES(1,500)")
   db.commit()
  seen=[]
  def api(endpoint,method,payload,timeout=30):
   seen.append((method,dict(payload)));return {'id':1} if method=='getMe' else []
  with patch.object(tg_commands,'call',side_effect=api):
   with tg_commands.connect(self.path) as db:
    tg_commands.poll(db,'https://api.telegram.org/bot111:AAA/','11','302',1,1,None,
                     state_owner=1,user_env=False)
  self.assertEqual(self.rows("SELECT offset,bot FROM tg_state_account WHERE owner_id=1"),
                   [{'offset':500,'bot':'111'}])
  with patch.object(tg_commands,'call',side_effect=api):
   with tg_commands.connect(self.path) as db:
    tg_commands.poll(db,'https://api.telegram.org/bot222:BBB/','11','302',1,1,None,
                     state_owner=1,user_env=False)
  self.assertEqual(self.rows("SELECT offset,bot FROM tg_state_account WHERE owner_id=1"),
                   [{'offset':0,'bot':'222'}])
  # 两次 getUpdates 的 offset：先沿用旧游标 500，换 bot 后从 0 开始
  self.assertEqual([p['offset'] for m,p in seen if m=='getUpdates'],[500,0])

 def test_fresh_account_binds_bot_on_first_empty_poll(self):
  # 新账号（tg_state_account 无行）：首次空轮询也要建立 (bot, 0)；否则换 bot 同样识别不出。
  seen=[]
  def api(endpoint,method,payload,timeout=30):
   seen.append((method,dict(payload)));return {'id':1} if method=='getMe' else []
  with patch.object(tg_commands,'call',side_effect=api):
   with tg_commands.connect(self.path) as db:
    tg_commands.poll(db,'https://api.telegram.org/bot111:AAA/','11','302',2,2,None,
                     state_owner=2,user_env=False)
  self.assertEqual(self.rows("SELECT offset,bot FROM tg_state_account WHERE owner_id=2"),
                   [{'offset':0,'bot':'111'}])
  with patch.object(tg_commands,'call',side_effect=api):
   with tg_commands.connect(self.path) as db:
    tg_commands.poll(db,'https://api.telegram.org/bot222:BBB/','11','302',2,2,None,
                     state_owner=2,user_env=False)
  self.assertEqual([p['offset'] for m,p in seen if m=='getUpdates'],[0,0])

 def test_crash_retry_after_empty_poll_does_not_duplicate_messages(self):
  # 崩溃重试：拉到 3 条全部入库后，下一轮（崩溃重启/定时器重跑）万一又拿到同样 3 条，
  # ident 主键 + INSERT OR IGNORE 去重：messages 不翻倍、短信不重发、「已排给设备」回执也不重复。
  with server.connect(self.path) as db:
   db.execute("INSERT INTO device(id,owner_id,claimed,capabilities,seen) VALUES(2,2,1,'sms',1)")
  endpoint='https://api.telegram.org/bot222:BBB/'
  updates=[{'update_id':i,'message':{'text':'/sms +12025550123 n%d'%i,'date':1000,
                                  'chat':{'id':11,'type':'private'},'from':{'id':11}}} for i in (0,1,2)]
  sent=[]
  with patch.object(tg_commands,'call',side_effect=[{'id':1},updates,{'id':1},updates]),\
       patch.object(tg_commands,'send',side_effect=lambda *a,**k:sent.append(a) or True),\
       patch.object(tg_commands.time,'time',return_value=1000):
   for _ in range(2):
    with tg_commands.connect(self.path) as db:
     tg_commands.poll(db,endpoint,'11','302',2,2,None,state_owner=2,user_env=False)
  self.assertEqual(len(self.rows("SELECT id FROM messages")),3)
  self.assertEqual(len(sent),3)
  # 游标停在 3，重放的旧 update 不能把它拨回去
  self.assertEqual(self.rows("SELECT offset FROM tg_state_account WHERE owner_id=2")[0]['offset'],3)


 def _two_sim_account(self):
  # 账号 2 两台已认领设备：序号 1=车库(北美 302)、序号 2=客厅(大陆 460)，与 App 列表同序（按 id）
  with server.connect(self.path) as db:
   db.execute("INSERT INTO device(id,owner_id,claimed,capabilities,seen,name,sim_mcc) "
              "VALUES(2,2,1,'sms,voice',1,'车库','302'),(3,2,1,'sms,voice',1,'客厅','460')")

 def _account_update(self, uid, text, reply=None):
  message={'text':text,'date':1000,'chat':{'id':11,'type':'private'},'from':{'id':11}}
  if reply is not None:message['reply_to_message']=reply
  return {'update_id':uid,'message':message}

 def _handle_account(self, update, mcc='302', device_id=2):
  sent=[]
  with patch.object(tg_commands,'send',side_effect=lambda t,*a:sent.append(t) or True),\
       patch.object(tg_commands.time,'time',return_value=1000):
   with tg_commands.connect(self.path) as db:
    tg_commands.handle(db,'https://api.telegram.org/bot222:BBB/',update,mcc,
                       owner_id=2,device_id=device_id,chat='11',user_env=False,state_owner=2)
  return sent

 def test_smsN_routes_to_numbered_device_with_its_own_mcc(self):
  # 【R3 多 SIM】/sms2 用第 2 台设备发；号码按**那台设备**的 sim_mcc 归一化（大陆 11 位补 +86）。
  self._two_sim_account()
  sent=self._handle_account(self._account_update(50,'/sms2 13800138000 你好'))
  rows=self.rows("SELECT device_id,number,body FROM messages")
  self.assertEqual(len(rows),1)
  self.assertEqual((rows[0]['device_id'],rows[0]['number']),(3,'+8613800138000'))
  self.assertEqual(len(sent),1)
  # /sms1 走第 1 台（北美规则补 +1）
  self._handle_account(self._account_update(51,'/sms1 9295550105 hi'))
  row=self.rows("SELECT device_id,number FROM messages WHERE id='tg:222:51'")[0]
  self.assertEqual((row['device_id'],row['number']),(2,'+19295550105'))

 def test_sms_without_ref_keeps_fallback_device(self):
  # 不带序号的老用法不变：首选设备（sms 能力优先）收指令。
  self._two_sim_account()
  self._handle_account(self._account_update(52,'/sms +19295550105 你好'))
  self.assertEqual(self.rows("SELECT device_id FROM messages"),[{'device_id':2}])

 def test_smsN_invalid_ref_notices_and_never_queues(self):
  # 序号超出范围：回一条「没有第 N 台」提示并列出序号，**绝不入队**（不能默默用首选设备发错卡）。
  self._two_sim_account()
  sent=self._handle_account(self._account_update(53,'/sms5 +19295550105 你好'))
  self.assertEqual(self.rows("SELECT * FROM messages"),[])
  self.assertEqual(len(sent),1)
  self.assertIn('没有第 5 台设备',sent[0])
  self.assertIn('1=车库',sent[0]);self.assertIn('2=客厅',sent[0])

 def test_reply_routes_by_sim_line_in_card(self):
  # 回复带「SIM：名字」行的通知卡片 → 路由回收件那张卡；号码用该设备的 mcc。
  self._two_sim_account()
  card=('📩\nSIM：客厅\n本机号码: +8613900000000 新短信\n\n'
        '发送号码：+8613800138000\n发送时间：2026/10/31,10:00:00\n original')
  self._handle_account(self._account_update(54,'好的收到',reply={'text':card}))
  rows=self.rows("SELECT device_id,number,body FROM messages")
  self.assertEqual(len(rows),1)
  self.assertEqual((rows[0]['device_id'],rows[0]['number'],rows[0]['body']),
                   (3,'+8613800138000','好的收到'))

 def test_reply_without_sim_line_refuses_with_multiple_devices(self):
  # 【E1】旧卡片没有 SIM 行、名下两台设备：原卡无法可靠识别，拒发并列出 /sms序号。
  self._two_sim_account()
  card='📩\n本机号码: +1(905)208-2988 新短信\n\n发送号码：+1(929)888-7909\n发送时间：2026/10/17,01:30:39\n0005'
  sent=self._handle_account(self._account_update(55,'收到',reply={'text':card}))
  self.assertEqual(self.rows("SELECT * FROM messages"),[])
  self.assertEqual(len(sent),1)
  self.assertIn('没有 SIM 信息',sent[0])
  self.assertIn('1=车库（#2）',sent[0]);self.assertIn('2=客厅（#3）',sent[0])

 def test_reply_without_sim_line_single_device_still_routes(self):
  # 【E1】无 SIM 行的旧卡片 + 名下只有一台设备：唯一候选就是原卡，行为与之前一致。
  with server.connect(self.path) as db:
   db.execute("INSERT INTO device(id,owner_id,claimed,capabilities,seen,name,sim_mcc) "
              "VALUES(2,2,1,'sms,voice',1,'车库','302')")
   db.commit()
  card='📩\n本机号码: +1(905)208-2988 新短信\n\n发送号码：+1(929)888-7909\n发送时间：2026/10/17,01:30:39\n0005'
  self._handle_account(self._account_update(55,'收到',reply={'text':card}))
  self.assertEqual(self.rows("SELECT device_id FROM messages"),[{'device_id':2}])

 def test_reply_unknown_sim_name_refuses(self):
  # 【E1】卡片里的 SIM 名一个都对不上（改名/删卡）：拒发并列出序号，绝不落到首选设备发错卡。
  self._two_sim_account()
  card=('📩\nSIM：已删除的卡\n本机号码: +8613900000000 新短信\n\n'
        '发送号码：+8613800138000\n发送时间：t\nx')
  sent=self._handle_account(self._account_update(56,'收到',reply={'text':card}))
  self.assertEqual(self.rows("SELECT * FROM messages"),[])
  self.assertEqual(len(sent),1)
  self.assertIn('已删除的卡',sent[0])
  self.assertIn('1=车库（#2）',sent[0]);self.assertIn('2=客厅（#3）',sent[0])

 def test_reply_card_id_owned_by_other_account_refuses(self):
  # 【E1】归属变化：卡片 #3 那台已转让给别的账户 → 不在本账户设备列表，按失效 id 拒发。
  self._two_sim_account()
  with server.connect(self.path) as db:
   db.execute("INSERT INTO users(id,email,password_hash,role,created_at,disabled) "
              "VALUES(3,'u3@example.com','x','user',0,0)")
   db.execute("UPDATE device SET owner_id=3 WHERE id=3")
   db.commit()
  card=('📩\nSIM：客厅（#3）\n本机号码: +8613900000000 新短信\n\n'
        '发送号码：+8613800138000\n发送时间：t\noriginal')
  sent=self._handle_account(self._account_update(56,'收到',reply={'text':card}))
  self.assertEqual(self.rows("SELECT * FROM messages"),[])
  self.assertEqual(len(sent),1)
  self.assertIn('#3',sent[0])

 def _duplicate_sim_account(self):
  # 账号 2 两台已认领设备**同名**「门店」（id 2/3）：复现「回复第二台的通知却选中第一台」。
  with server.connect(self.path) as db:
   db.execute("INSERT INTO device(id,owner_id,claimed,capabilities,seen,name,sim_mcc) "
              "VALUES(2,2,1,'sms,voice',1,'门店','302'),(3,2,1,'sms,voice',1,'门店','460')")

 def test_reply_routes_by_stable_id_with_duplicate_names(self):
  # 【安全 2026-11-02】新卡片带「（#id）」：两台同名 SIM 也精确路由回收件那台（第二台）。
  self._duplicate_sim_account()
  card=('📩\nSIM：门店（#3）\n本机号码: +8613900000000 新短信\n\n'
        '发送号码：+8613800138000\n发送时间：t\noriginal')
  self._handle_account(self._account_update(57,'好的收到',reply={'text':card}))
  rows=self.rows("SELECT device_id,number,body FROM messages")
  self.assertEqual(len(rows),1)
  self.assertEqual((rows[0]['device_id'],rows[0]['number'],rows[0]['body']),
                   (3,'+8613800138000','好的收到'))

 def test_reply_ambiguous_duplicate_names_refuses(self):
  # 【安全 2026-11-02】旧卡片只有名字、又有两台同名：绝不猜一台发，回提示让用户用 /smsN。
  self._duplicate_sim_account()
  card=('📩\nSIM：门店\n本机号码: +8613900000000 新短信\n\n'
        '发送号码：+8613800138000\n发送时间：t\noriginal')
  sent=self._handle_account(self._account_update(58,'好的收到',reply={'text':card}))
  self.assertEqual(self.rows("SELECT * FROM messages"),[])
  self.assertEqual(len(sent),1)
  self.assertIn('同名 SIM',sent[0])
  self.assertIn('1=门店（#2）',sent[0]);self.assertIn('2=门店（#3）',sent[0])

 def test_reply_stale_id_refuses(self):
  # 【安全 2026-11-02】卡片里的 id 已不在账号名下（设备已删除/解绑）：拒发并提示，不回落首选设备。
  self._two_sim_account()
  card=('📩\nSIM：旧卡（#9）\n本机号码: +8613900000000 新短信\n\n'
        '发送号码：+8613800138000\n发送时间：t\noriginal')
  sent=self._handle_account(self._account_update(59,'收到',reply={'text':card}))
  self.assertEqual(self.rows("SELECT * FROM messages"),[])
  self.assertEqual(len(sent),1)
  self.assertIn('#9',sent[0])

 # ------------------------------------------------ 【安全 2026-11-02 E2】注销/解绑/转让 与在途轮询交错
 def _inflight_poll(self, update, hook):
  # 模拟「getUpdates 网络在途期间另一请求改库」：hook 在响应返回前提交，随后 handle 用旧快照处理。
  endpoint='https://api.telegram.org/bot222:BBB/'
  def api(ep,method,payload,timeout=30):
   if method=='getMe':return {'id':1}
   hook()
   return [update]
  sent=[]
  with patch.object(tg_commands,'call',side_effect=api),\
       patch.object(tg_commands,'send',side_effect=lambda t,*a:sent.append(t) or True),\
       patch.object(tg_commands.time,'time',return_value=1000):
   with tg_commands.connect(self.path) as db:
    tg_commands.poll(db,endpoint,'11','460',2,2,None,state_owner=2,user_env=False)
  return sent

 def test_inflight_update_after_account_deletion_revives_nothing(self):
  # 【E2】在途期间账户被注销：绝不能重建 messages/tg_commands/tg_state_account，也不回执。
  self._two_sim_account()
  def hook():
   with server.connect(self.path) as db:
    server.delete_user_account(db,2)
  sent=self._inflight_poll(self._account_update(60,'/sms +8613800138000 你好'),hook)
  self.assertEqual(self.rows("SELECT * FROM messages"),[])
  self.assertEqual(self.rows("SELECT * FROM tg_commands"),[])
  self.assertEqual(self.rows("SELECT * FROM tg_state_account WHERE owner_id=2"),[])
  self.assertEqual(sent,[])

 def test_inflight_command_after_all_devices_unbound_refuses(self):
  # 【E2】账户仍在、在途期间设备全部解绑：拒发并提示；游标照推（update 必须消费掉，不能堵队列）。
  self._two_sim_account()
  def hook():
   with server.connect(self.path) as db:
    db.execute("UPDATE device SET owner_id=NULL,claimed=0 WHERE owner_id=2")
    db.commit()
  sent=self._inflight_poll(self._account_update(61,'/sms +8613800138000 你好'),hook)
  self.assertEqual(self.rows("SELECT * FROM messages"),[])
  self.assertEqual(self.rows("SELECT offset FROM tg_state_account WHERE owner_id=2"),
                   [{'offset':62}])
  self.assertEqual(len(sent),1)
  self.assertIn('没有可用设备',sent[0])

 def test_inflight_reply_after_device_transfer_refuses(self):
  # 【E2】在途期间卡片那台设备被转让给别的账户：回复旧卡片 → 拒发（不回退其它设备），游标照推。
  self._two_sim_account()
  with server.connect(self.path) as db:
   db.execute("INSERT INTO users(id,email,password_hash,role,created_at,disabled) "
              "VALUES(3,'u3@example.com','x','user',0,0)")
   db.commit()
  def hook():
   with server.connect(self.path) as db:
    db.execute("UPDATE device SET owner_id=3 WHERE id=2")
    db.commit()
  card=('📩\nSIM：车库（#2）\n本机号码: +8613900000000 新短信\n\n'
        '发送号码：+8613800138000\n发送时间：t\noriginal')
  sent=self._inflight_poll(self._account_update(61,'收到',reply={'text':card}),hook)
  self.assertEqual(self.rows("SELECT * FROM messages"),[])
  self.assertEqual(self.rows("SELECT offset FROM tg_state_account WHERE owner_id=2"),
                   [{'offset':62}])
  self.assertEqual(len(sent),1)
  self.assertIn('#2',sent[0])

 def test_account_device_valid_rechecks_users_and_ownership(self):
  # 【E2】事务内复核的四种局面：合法放行；账户没了/设备转让/设备未认领一律拦截；老路径不拦。
  self._two_sim_account()
  with tg_commands.connect(self.path) as db:
   self.assertTrue(tg_commands.account_device_valid(db,2,2))
   self.assertTrue(tg_commands.account_device_valid(db,None,2))
   self.assertFalse(tg_commands.account_device_valid(db,9,2))
   db.execute("UPDATE device SET owner_id=3 WHERE id=2")
   self.assertFalse(tg_commands.account_device_valid(db,2,2))
   db.execute("UPDATE device SET owner_id=2,claimed=0 WHERE id=2")
   self.assertFalse(tg_commands.account_device_valid(db,2,2))

 def test_account_device_valid_rejects_disabled_account(self):
  # 【N2】停用账户（users.disabled=1）不能再通过 TG 发短信，即使账户行还在、设备还归属它。
  self._two_sim_account()
  with tg_commands.connect(self.path) as db:
   self.assertTrue(tg_commands.account_device_valid(db,2,2))
   db.execute("UPDATE users SET disabled=1 WHERE id=2")
   self.assertFalse(tg_commands.account_device_valid(db,2,2))


if __name__=='__main__':unittest.main()
