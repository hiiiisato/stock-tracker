import io
import json
import unittest
import zipfile
from unittest.mock import patch
from review_market import generate, free_model, market_inputs
from review_rights import after_split, notices
from review_dividends import forecast


class IndependentMarket(unittest.TestCase):
    def setUp(self):
        self.day = '2026-12-30'
        self.rows = {str(i): [str(i), 'test', 150 if i==1001 else 100, 100, 100000, None] for i in range(1001,1007)}
        self.groups = [('sector','業種',list(self.rows),[]), ('theme','テーマ',list(self.rows),[90]*6)]
        self.item = dict(code='1001', pdf='140120261230123456', title='業績予想の修正に関するお知らせ',
                         pub=self.day+' 13:00:00', name='test')

    def test_sector_and_winsorized_theme(self):
        sectors, themes, _ = market_inputs(self.day,self.rows,self.groups)
        self.assertAlmostEqual(sectors[0]['avg_chg'],50/6)
        self.assertAlmostEqual(themes[0]['avg_chg'],25/6,places=4)
        self.assertEqual(sectors[0]['n_up'],1)

    def test_replay_disclosures_and_partial_retry(self):
        output = 'DISC:'+self.item['pdf']+' '+json.dumps(dict(summary='業績予想を変更しました。',direction='上方',
                                                         ripple='test',themes=['テーマ','unknown']),ensure_ascii=False)
        responses = iter([output,'業種別騰落率を使用。'*9])
        invoke=lambda prior: generate(self.day,self.rows,self.groups,[self.item],prior,lambda _:next(responses),
                                      lambda *_:('開示原文','sha'),lambda _:None)
        r=invoke(None)
        self.assertTrue(r['complete'])
        self.assertEqual(r['facts']['sectors'],[['業種',1,6]])
        self.assertAlmostEqual(r['facts']['themes'][0][1],1/6,places=3)
        self.assertEqual(r['cards'][0]['category'],'earnings_up')
        self.assertEqual(len(r['cards'][0]['related']),1)
        self.assertIsNone(invoke(r))
        r['summary']=''
        r['complete']=False
        responses=iter(['再度市況考察を生成。'*8])
        self.assertTrue(invoke(r)['complete'])

    def test_unverified_project_denied(self):
        with patch.dict('os.environ',{'REVIEW_FREE_KEY_DIGEST':'invalid'}), patch('requests.post') as model:
            with self.assertRaises(ValueError):
                free_model('test')
            model.assert_not_called()

    def test_etf_does_not_break_feed_or_get_truncated(self):
        entry=dict(company_code='12344',document_url='https://www.release.tdnet.info/inbs/140120261230123456.pdf',
                   title='開示',company_name='test',pubdate=self.item['pub'])
        payload={'total_count':1,'items':[{'Tdnet':entry}]}
        self.assertEqual(notices('20261230',lambda _:json.dumps(payload))[0]['code'],'12344')
        payload['total_count']=2
        with self.assertRaises(ValueError):
            notices('20261230',lambda _:json.dumps(payload))

    def test_unverified_basis(self):
        self.assertIsNone(after_split({'status':'needs_ratio'},self.day,b'','2026-12-29'))

    def test_forecast_zero_and_mixed_basis(self):
        def file(values):
            buf=io.BytesIO()
            with zipfile.ZipFile(buf,'w') as z:
                content='<ix:nonnumeric name="SecuritiesCode">10010</ix:nonnumeric><ix:nonnumeric name="FiscalYearEnd">2027-03-31</ix:nonnumeric>'
                for name,value in values.items():
                    cid='CurrentYearDuration_'+name+'Member_CurrentMember_ForecastMember'
                    content+=f'<context id="{cid}"><startdate>2026-04-01</startdate><enddate>2027-03-31</enddate></context><ix:nonfraction name="DividendPerShare" contextref="{cid}">{value}</ix:nonfraction>'
                z.writestr('tse-rvdf-id-ixbrl.htm',content)
            return buf.getvalue()
        entry=dict(code='1001',kind='split',ex='2026-12-29',record='2026-12-31',ratio=['2','1'],status='confirmed')
        get=lambda d,events:forecast(file(d),'1001','2026-11-01',self.day,'test',events)
        self.assertEqual(get({'Annual':0},{})[0],0)
        self.assertEqual(get({'SecondQuarter':40,'YearEnd':20},{'a':entry})[0],40)
        self.assertIsNone(get({'YearEnd':20},{'a':entry}))
        self.assertIsNone(get({'Annual':15},{'a':dict(entry,status='needs_ratio')}))
