import time
import uuid
from concurrent.futures import ThreadPoolExecutor
import test_server
import server

class GatewayTest(test_server.APITest):
    def setUp(self):
        super().setUp()
        self.api = server.handler(self.path, 'a'*32, 'd'*32)

    def device(self, route, body):
        return self.call('device/'+route, body, token='d'*32)

    def enqueue(self):
        item = dict(id=str(uuid.uuid4()), number='+19295550105', body='中文 hello')
        self.assertEqual(self.call('messages', item)[0], 201)
        return item

    def test_retry_and_conflict(self):
        item = self.enqueue()
        self.assertEqual(self.call('messages', item)[1]['status'], 'queued')
        self.assertEqual(self.call('messages', {**item, 'body':'changed'})[0],409)
        self.assertEqual(len(self.call('messages')[1]),1)

    def test_full_round_trip(self):
        incoming = dict(id='test:1', number='+19295550105', body='你好')
        self.assertEqual(self.device('incoming', incoming)[0],200)
        self.assertEqual(self.device('incoming', incoming)[0],200)
        self.assertEqual(self.device('incoming', {**incoming,'body':'changed'})[0],409)
        self.assertEqual(len(self.call('messages')[1]),1)
        item = self.enqueue()
        claimed = self.device('poll', {'ready':True})[1]['command']
        self.assertEqual(claimed['id'], item['id'])
        self.assertIsNone(self.device('poll', {'ready':True})[1]['command'])
        result = dict(id=item['id'],status='submitted')
        self.assertEqual(self.device('result',result)[0],200)
        self.assertEqual(self.device('result',result)[0],200)
        self.assertEqual(self.device('result',{**result,'status':'failed'})[0],409)
        self.assertTrue(self.call('status')[1]['device_connected'])
        items = self.call('sync?after=0')[1]['items']
        self.assertEqual({m['status'] for m in items},{'received','submitted'})

    def test_call_events_upsert_and_freeze(self):
        # 同一次通话：先响铃 → 接听 → 挂断，是同一条记录不断更新；到终态后冻结。
        ringing = dict(id='call:1', number='9295550105', region='NANP', state='ringing', source_time='2026-10-16 10:00')
        self.assertEqual(self.device('call', ringing)[0], 200)
        # 北美号码被归一化成 +1 开头
        self.assertEqual(self.call('calls?after=0')[1]['items'][0]['number'], '+19295550105')
        self.assertEqual(self.device('call', {**ringing, 'state': 'answered'})[0], 200)
        self.assertEqual(self.device('call', {**ringing, 'state': 'ended'})[0], 200)
        # 关键：返回的是每一条状态变化（带当时的状态），不是最终状态。
        # App 靠这个判断要不要弹「来电」通知——响铃与挂断若落在两次轮询之间，只看最终状态就会漏掉来电。
        items = self.call('calls?after=0')[1]['items']
        self.assertEqual({i['id'] for i in items}, {'device:call:1'})
        self.assertEqual([i['state'] for i in items], ['ringing', 'answered', 'ended'])
        # 终态后不能改回 ringing，也不能换成别的号
        self.assertEqual(self.device('call', {**ringing, 'state': 'ringing'})[0], 409)
        self.assertEqual(self.device('call', {**ringing, 'number': '+19295550106'})[0], 409)
        self.assertEqual(self.device('call', {**ringing, 'state': 'ended'})[0], 200)

    def test_calls_cursor_and_validation(self):
        for index in range(3):
            body = dict(id='call:%d' % index, number='+19298887%03d' % index, state='missed')
            self.assertEqual(self.device('call', body)[0], 200)
        first = self.call('calls?after=0')[1]
        self.assertEqual(len(first['items']), 3)
        self.assertEqual(self.call('calls?after=' + str(first['cursor']))[1]['items'], [])
        self.assertEqual(self.call('calls?after=-1')[0], 400)
        self.assertEqual(self.device('call', dict(id='bad/id', number='+1', state='ringing'))[0], 400)
        self.assertEqual(self.device('call', dict(id='call:x', number='+19295550105', state='talking'))[0], 400)
        self.assertEqual(self.device('call', dict(id='call:x', number='+19295550105', state='ringing', direction='sideways'))[0], 400)
        # 通话接口用设备密钥，短信/通话读取用 App 密钥，互不通用
        self.assertEqual(self.call('calls', token='d'*32)[0], 401)
        self.assertEqual(self.call('device/call', dict(id='call:x', number='+19295550105', state='ringing'), token='a'*32)[0], 401)

    def test_token_isolation(self):
        self.assertEqual(self.call('device/poll',{'ready':True})[0],401)
        self.assertEqual(self.call('messages',token='d'*32)[0],401)
        self.assertEqual(self.call('settings',server.DEFAULTS,token='d'*32)[0],401)

    def test_no_claim_when_not_ready_or_legacy(self):
        legacy = server.handler(self.path,'a'*32)
        self.api, current = legacy, self.api
        self.enqueue()
        self.api = current
        self.assertIsNone(self.device('poll',{'ready':True})[1]['command'])
        self.enqueue()
        self.assertIsNone(self.device('poll',{'ready':False})[1]['command'])

    def test_claim_loss_is_unknown_never_requeued(self):
        item = self.enqueue()
        self.device('poll',{'ready':True})
        with server.connect(self.path) as db:
            db.execute('UPDATE delivery SET claimed=?',(time.time()-181,))
        self.assertIsNone(self.device('poll',{'ready':True})[1]['command'])
        self.assertEqual(self.call('messages')[1][0]['status'],'unknown')
        self.assertEqual(self.device('result',dict(id=item['id'],status='submitted'))[0],200)

    def test_atomic_concurrent_claims(self):
        for _ in range(3): self.enqueue()
        with ThreadPoolExecutor(max_workers=5) as pool:
            replies=list(pool.map(lambda _:self.device('poll',{'ready':True}),range(5)))
        self.assertEqual(sum(r[1]['command'] is not None for r in replies),1)

    def test_expiration_sync_and_malformed(self):
        item=self.enqueue()
        with server.connect(self.path) as db:
            # 模拟老库的行：没有 expires_at，按 created_at + 600 判断过期。
            db.execute("UPDATE messages SET created_at='2000-01-01T00:00:00+00:00', expires_at=NULL WHERE id=?",(item['id'],))
        self.assertIsNone(self.device('poll',{'ready':True})[1]['command'])
        self.assertEqual(self.call('messages')[1][0]['status'],'expired')
        self.assertEqual(self.call('sync?after=-1')[0],400)
        self.assertEqual(self.device('incoming',dict(id='bad/id',number='x',body='y'))[0],400)
        self.assertEqual(self.device('result',dict(id=item['id'],status='delivered'))[0],400)
        first=self.call('sync?after=0')[1]
        self.assertEqual(self.call('sync?after='+str(first['cursor']))[1]['items'],[])
