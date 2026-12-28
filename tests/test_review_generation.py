import unittest
from datetime import datetime
from unittest.mock import patch, Mock

from review_generate import diagnosis, JST, Model, videos, decision
from review_sim import simulate, fill
from review_monthly import extract


class GenerationTests(unittest.TestCase):
    def test_month_boundaries_and_rejection(self):
        text = '2026年11月末基準\n組入上位10銘柄\n'+''.join(
            f'会社{i} 業種 1.00%\n' for i in range(10))
        self.assertEqual(extract('obune_japan', text)['date'], '2026-11-30')
        with self.assertRaises((ValueError, KeyError)):
            extract('obune_japan', text.replace('会社9', '会社8'))
        with self.assertRaises((ValueError, KeyError)):
            extract('obune_japan', text.replace('1.00%', ''))

    def test_diagnostics_do_not_leak_content(self):
        self.assertEqual(diagnosis(RuntimeError('model 503')), 'model 503')
        self.assertEqual(diagnosis(RuntimeError('generation 409')), 'generation 409')
        self.assertEqual(diagnosis(RuntimeError('model 503 confidential')), 'RuntimeError')
        self.assertEqual(diagnosis(ValueError('secret')), 'ValueError')

    def test_fills(self):
        bar=dict(o=100,h=104,l=94)
        self.assertEqual(fill(dict(side='buy',limit=95),bar,99),95)
        self.assertEqual(fill(dict(side='sell',limit=102),bar,99),102)
        self.assertIsNone(fill(dict(side='sell',limit=105),bar,99))
        self.assertIsNone(fill(dict(side='buy',reference=80),bar,99))
        self.assertIsNone(fill(dict(side='buy'),dict(o=108,h=108,l=108),100))
        self.assertIsNone(fill(dict(side='sell'),dict(o=92,h=92,l=92),100))

    def test_hold_then_execute_on_next_day(self):
        rows={str(i):[str(i),'X',1000,100000,12,None,[1500],0,0,0,0,.1]+[None]*9+[20e9]+[None]*5+[1000] for i in range(1000,1020)}
        signals={c:[0,70,20,3,2,8,-.1,0] for c in reversed(rows)}
        pos=[[str(i),'X',100,1000,'2026-12-18','hold'] for i in range(1000,1008)]
        old=dict(day='2026-12-25',cash=950000,pos=pos,history=[])
        orders=dict(market_view='ok',policy='ok',sells=[dict(code='1000',reason='x')],
                    buys=[dict(code='1019',budget=700000,reason='y',catalyst='z')])
        result=simulate(old,'2026-12-28',rows,{},signals,lambda _:orders)
        self.assertEqual(result['pos'],pos)
        self.assertEqual(len(result['orders']),2)
        self.assertNotIn('orders',old)
        bars={c:dict(o=1000,h=1100,l=900) for c in rows}
        result2=simulate(result,'2026-12-29',rows,bars,signals,
                         lambda _:dict(market_view='ok',policy='ok',sells=[],buys=[]))
        self.assertAlmostEqual(result2['cash'],349200)
        self.assertEqual(result2['pos'][-1][2],700)
        self.assertEqual(len(result2['trades']),2)
        with self.assertRaises(ValueError):
            simulate(result,'2026-12-28',rows,bars,signals,None)

    def test_incomplete_prices_do_not_publish(self):
        def api(action,**kwargs):
            if action=='start':
                return dict(day='2026-12-25',fin='2026-12-24',parts=2,n=4200)
            self.assertEqual(action,'pages')
            return []
        with self.assertRaises(ValueError):
            decision(None,api)

    def test_video_retry_reuses_clip(self):
        cache=[]
        stamp=datetime(2026,12,27,23,tzinfo=JST)
        class Engine:
            left=3
            def __call__(self,prompt,vid=None):
                if vid:
                    return dict(market='ok',stocks=[],key_points=[])
                return dict(summary='week',report_md='## ok',hot_themes=[],hot_stocks=[])
        def api(action,**kw):
            if action=='report':
                return None
            if action=='videos':
                return [['高橋ダン',[['abcdefghijk','決算','2026-12-27T09:00:00Z']]]]
            if action=='archive':
                return []
            if action=='clips':
                return cache[:1]
            if action=='publish':
                cache.append(kw['data'])
        for _ in range(2):
            videos(stamp,'weekly',Engine(),api)
        self.assertEqual(len(cache),3)
        self.assertEqual(cache[2]['videos'][0]['id'],'abcdefghijk')

    @patch.dict('os.environ',{'REVIEW_FREE_CONFIRMED':'yes','GEMINI_API_KEY':'test'})
    @patch('review_generate.requests.post')
    def test_no_retry_quota(self,post):
        post.return_value=Mock(status_code=429)
        model=Model(7)
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                model('prompt')
        post.assert_called_once()

    def test_saved_only_report_and_upgrade(self):
        stamp=datetime(2026,12,27,23,tzinfo=JST)
        clip=dict(id='abcdefghijk',title='決算',published='2026-12-27T09:00:00Z',channel='高橋ダン',
                  market='ok',themes=['A','A'],key_points=['point'])
        saved=[]
        def api(action,**kw):
            if action=='report':
                return saved[-1] if saved else None
            if action=='videos':
                return [[clip['channel'],[[clip['id'],clip['title'],clip['published']]]]]
            if action=='archive':
                return []
            if action=='clips':
                return [clip]
            if action=='publish':
                saved.append(kw['data'])
        engine=Mock(left=2,side_effect=RuntimeError('model 429'))
        with self.assertRaisesRegex(ValueError,'partial analysis'):
            videos(stamp,'weekly',engine,api)
        self.assertTrue(saved[0]['provisional'])
        self.assertIn('point',saved[0]['report_md'])
        self.assertNotIn('A（2本）',saved[0]['report_md'])
        videos(stamp,'weekly',Model(0),api,cached_only=True)
        engine.side_effect=None
        engine.return_value=dict(summary='week',report_md='body',hot_stocks=[],hot_themes=[])
        videos(stamp,'weekly',engine,api)
        self.assertEqual(len(saved),2)
        self.assertFalse(saved[1]['provisional'])

    @patch.dict('os.environ',{'REVIEW_FREE_CONFIRMED':'yes'})
    @patch('review_generate.time.sleep')
    def test_separate_video_calls_and_aggregation(self,sleep):
        from review_generate import quota_window
        engine=Model(3)
        engine.generate=Mock(return_value={})
        engine('a','abcdefghijk')
        engine('b','abcdefghijk')
        engine('c')
        self.assertEqual([c.args for c in sleep.call_args_list],[(20,),(20,)])
        response=Mock()
        response.json.return_value={'error':{'details':[{'violations':[
            {'quotaId':'RequestsPerDayPerProject-private'},{'quotaId':'TokensPerMinutePerProject'}]}]}}
        self.assertEqual(quota_window(response),'day,minute')
        response.json.side_effect=ValueError('private')
        self.assertEqual(quota_window(response),'unknown')

    def test_video_model_inherits_legacy_output_contract(self):
        import youtube_insights as yt
        from review_generate import VideoModel
        model=VideoModel(2)
        self.assertEqual(model.settings([{'fileData':{}}]),{'mediaResolution':'MEDIA_RESOLUTION_LOW'})
        self.assertEqual(model.settings([{'text':'report'}])['responseJsonSchema'],yt.AGGREGATE_JSON_SCHEMA)
        self.assertEqual(model.parse('json {"test":1}'),{'test':1})
        with self.assertRaises(ValueError):
            model.parse('not json')
        self.assertNotIn('mediaResolution',Model(1).settings([]))
