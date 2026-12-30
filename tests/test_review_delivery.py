import json
import unittest
from datetime import datetime, timedelta
from review_delivery import process, weekly, JST, LINE


class Dispatch(unittest.TestCase):
    def setUp(self):
        self.env=dict(REVIEW_BASE_URL='https://example.test.workers.dev',
                      REVIEW_DELIVERY_KEY='d'*64, LINE_USER_ID='U'+'a'*32,
                      LINE_CHANNEL_ACCESS_TOKEN='fake', REVIEW_CHANNELS='[]')
        self.now=datetime(2027,1,3,22,10,tzinfo=JST)
        self.calls=[]
        self.usage=40
        self.fail=False

    def call(self,url,key,body=None,retry=None):
        if url.startswith(LINE):
            self.assertEqual(key,'fake')
            if url.endswith('consumption'):
                return {'totalUsage':self.usage}
            if url.endswith('quota'):
                return {'type':'limited','value':200}
            self.assertEqual(body['to'],self.env['LINE_USER_ID'])
            self.calls.append(('push',retry))
            if self.fail:
                raise TimeoutError()
            return {}
        self.assertEqual(key,'d'*64)
        self.calls.append((body['kind'],body['action']))
        if body['action']=='inspect':
            return dict(last=0,pending=False)
        if body['action']=='next':
            return dict(id='a'*64,text='【株式分析・新サイト】まとめ',
                        path={'daily':'/daily/2027-01-01','prices':'/watchlist','weekly':''}[body['kind']])
        return {}

    def test_cycle(self):
        process('automatic', self.env,self.now,self.call,lambda *a: {'items':[]})
        for k in ('daily','weekly','prices'):
            self.assertIn((k,'ack'),self.calls)
        self.assertIn(('weekly','publish'),self.calls)

    def test_retry_key_and_ack(self):
        self.fail=True
        with self.assertRaises(SystemExit):
            process('daily',self.env,self.now,self.call)
        self.assertIn(('daily','fail'),self.calls)
        self.assertNotIn(('daily','ack'),self.calls)
        self.fail=False
        process('daily',self.env,self.now,self.call)
        keys=[k for a,k in self.calls if a=='push']
        self.assertEqual(keys[0],keys[1])

    def test_quota(self):
        for self.usage in [190,None,-1]:
            with self.assertRaises(SystemExit):
                process('daily',self.env,self.now,self.call)
            self.assertEqual(self.calls,[])

    def test_weekly_window(self):
        rows=[(self.now-timedelta(hours=i),str(i),'半導体') for i in (0,1,2,3,200)]
        a=weekly(range(10),self.now,lambda _: rows)
        b=weekly(range(10),self.now+timedelta(hours=8),lambda _: rows)
        self.assertEqual(a,b)
        self.assertEqual([v['id'] for v in a['items']],['1','2'])
        with self.assertRaises(RuntimeError):
            weekly(range(10),self.now,lambda _: [])

    def test_retry_missing_only(self):
        calls=[]
        def fetch(c):
            calls.append(c)
            if c in (4,5,6) and calls.count(c)==1:
                raise TimeoutError()
            return [(self.now-timedelta(hours=1),str(c),'決算')]
        result=weekly(range(10),self.now,fetch)
        self.assertEqual(result['coverage'],10)
        self.assertEqual(calls,list(range(10))+[4,5,6])

    def test_persist_partial_and_retry_only_failures(self):
        cache={}
        def buffer(action,**x):
            if action=='cache':
                return cache
            cache.update(x['channels'])
        def read(c):
            if c>=6:
                raise TimeoutError()
            return [(self.now-timedelta(hours=2),str(c),'日経平均')]
        with self.assertRaises(RuntimeError):
            weekly(range(10),self.now,read,buffer)
        self.assertEqual(len(cache),6)
        def recover(c):
            self.assertGreaterEqual(c,6)
            return [(self.now-timedelta(hours=2),str(c),'決算')]
        result=weekly(range(10),self.now,recover,buffer)
        self.assertEqual(result['coverage'],10)
        self.assertEqual(len(result['items']),10)

    def test_paired_dispatch_does_not_send_other_kinds(self):
        for kind in ('daily', 'prices', 'weekly'):
            self.calls.clear()
            process(kind,self.env,self.now,self.call,lambda *_:{'items':[]})
            self.assertEqual([pair for pair in self.calls if pair[1]=='ack'],[(kind,'ack')])

    def test_fallback_does_not_start_a_week_or_evaluate_prices(self):
        process('recovery',self.env,self.now,self.call,lambda *_:self.fail('feed'))
        self.assertEqual([pair for pair in self.calls if pair[1]=='next'],[('daily','next')])
