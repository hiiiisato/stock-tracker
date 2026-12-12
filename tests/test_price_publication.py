"""隔離DBで公開・ロールバック・参照経路を通し、取得層の継続処理も検証する。"""
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal as D
import re
import sqlite3
import unittest
from unittest.mock import Mock, patch

import app
import price_store as store
import price_verification as verification
from price_pipeline import _with_official_values, check_integrity
from corporate_actions import parse_monthly_pdf, parse_disclosure_ratio, resolve_disclosures
from price_adjustments import Action, PriceBasisError, StalePublication, normalize


sqlite3.register_adapter(D, str)
sqlite3.register_adapter(date, lambda d: d.isoformat())
sqlite3.register_adapter(datetime, lambda d: d.isoformat(" "))
sqlite3.register_converter("DATE", lambda b: date.fromisoformat(b.decode()))
sqlite3.register_converter("DECIMAL", lambda b: D(b.decode()))
sqlite3.register_converter("DATETIME", lambda b: datetime.fromisoformat(b.decode()))


class Cursor:
    def __init__(self, connection):
        self.cur = connection.cursor()

    def execute(self, query, args=()):
        query = query.replace("%s", "?").replace(" FOR UPDATE", "").replace("INSERT IGNORE", "INSERT OR IGNORE")
        query = re.sub(r"ON DUPLICATE KEY UPDATE (.*)", lambda m: "ON CONFLICT DO UPDATE SET " + re.sub(r"VALUES\(`?(\w+)`?\)", r"excluded.\1", m[1]), query, flags=re.S)
        self.cur.execute(query, args)

    def fetchone(self): return self.cur.fetchone()
    def fetchall(self): return self.cur.fetchall()


class PublicationTest(unittest.TestCase):
    def test_theme_reindex_compounds_correctly_across_small_transactions(self):
        import theme_score
        conn=Mock();cur=conn.cursor.return_value
        cur.fetchall.return_value=[(date(2026,9,1)+timedelta(days=i),1,1,100,0.5,999,None,None) for i in range(3)]
        with patch.object(theme_score,'PRICE_DERIVED_COMMIT_ROWS',2), \
                patch.object(theme_score,'bulk_upsert') as save,patch.object(store,'bump_generation') as changed:
            self.assertEqual(theme_score._update_derived(conn),3)
        chunks=[call.args[3] for call in save.call_args_list]
        self.assertEqual([len(c) for c in chunks],[2,1])
        self.assertEqual([r[2] for c in chunks for r in c],[100.,101.,102.01])
        self.assertEqual(conn.commit.call_count,3)
        changed.assert_called_once_with(cur)

    def test_theme_day_rebuilds_history_when_price_series_revision_changes(self):
        import theme_score
        conn=Mock();conn.cursor.return_value.fetchall.return_value=[('historical_prices_revision','2'),('theme_history_revision','1')]
        with patch.object(theme_score,'get_conn',return_value=conn),patch.object(theme_score,'compute_all') as rebuild:
            theme_score.compute_day(date(2026,9,29))
        rebuild.assert_called_once_with()

    def setUp(self):
        self.conn = sqlite3.connect(":memory:", detect_types=sqlite3.PARSE_DECLTYPES)
        self.conn.executescript("""
          CREATE TABLE daily_prices (id INTEGER PRIMARY KEY, code TEXT, date DATE, open DECIMAL, high DECIMAL,
            low DECIMAL, close DECIMAL, volume INT, turnover INT, adj_open DECIMAL, adj_high DECIMAL,
            adj_low DECIMAL, adj_close DECIMAL, adj_volume DECIMAL, adj_factor DECIMAL, change_pct DECIMAL,
            price_basis TEXT, price_version TEXT, UNIQUE(code,date));
          CREATE TABLE corporate_actions (code TEXT,ex_date DATE,old_shares DECIMAL,new_shares DECIMAL,
            kind TEXT,status TEXT,source TEXT,source_url TEXT,record_date DATE,effective_date DATE,price_ratio DECIMAL);
          CREATE TABLE price_adjustment_state (code TEXT PRIMARY KEY,status TEXT,action_digest TEXT,
            published_version TEXT,price_date DATE,basis TEXT,error TEXT,updated_at DATETIME,source_observed_at DATETIME,series_revision TEXT,published_from DATE);
          CREATE TABLE price_official_checks (code TEXT,date DATE,open DECIMAL,high DECIMAL,low DECIMAL,close DECIMAL,volume INT,
            official_adj_close DECIMAL,official_adj_open DECIMAL,official_adj_high DECIMAL,official_adj_low DECIMAL,official_adj_volume DECIMAL,
            status TEXT,error TEXT,checked_at DATETIME,reference_basis_date DATE,PRIMARY KEY (code,date));
          CREATE TABLE price_sync_state (name TEXT PRIMARY KEY,value TEXT,error TEXT,checked_at DATETIME);
          CREATE VIEW price_history AS SELECT p.id,p.code,p.date,p.adj_open AS open,p.adj_high AS high,
            p.adj_low AS low,p.adj_close AS close,p.adj_volume AS volume,p.adj_close AS adj_close FROM daily_prices p
            JOIN price_adjustment_state s ON s.code=p.code WHERE s.status='published'
            AND (s.published_from IS NULL OR p.date>=s.published_from);
          INSERT INTO corporate_actions (code,ex_date,old_shares,new_shares,kind,status,source,source_url)
            VALUES ('285A','2026-09-29',1,3,'split','confirmed','jpx_monthly','https://www.jpx.co.jp/');
        """)
        @contextmanager
        def db():
            with self.conn:
                yield Cursor(self.conn)
        self.db = db
        self.patches = [patch.object(store, "db", db), patch.object(store, "publication_generation", return_value="test")]
        for p in self.patches: p.start()
        self.action = Action("285A", date(2026,9,29), D(1), D(3))
        self.basis = date(2026,10,30)
        source = [dict(code="285A",date="2026-09-28",open=6000,high=6300,low=5700,close=6000,volume=100),
                  dict(code="285A",date="2026-09-29",open=2000,high=2200,low=1900,close=2100,volume=330)]
        self.rows = normalize(source,[self.action],self.basis,"raw")

    def tearDown(self):
        for p in reversed(self.patches): p.stop()
        app._cache.clear()
        self.conn.close()

    def publish(self, sid="original", observed=datetime(2026,10,30,8)):
        with self.db() as cur:
            store.publish(cur,"285A",self.rows,[self.action],self.basis,"raw",sid,observed)

    def test_shared_chart_api_publishes_same_adjusted_ohlcv_and_replay_is_idempotent(self):
        self.publish()
        first = store.load_candles(["285A"],date(2026,9,1))
        self.publish()
        self.assertEqual(first,store.load_candles(["285A"],date(2026,9,1)))
        self.assertEqual(first["285A"][0],dict(date="2026-09-28",open=2000.,high=2100.,low=1900.,close=2000.,volume=300.))
        with patch("watchlist_workspace.jst_today",return_value=self.basis):
            response=app.app.test_client().get("/api/watchlist/chart/285A")
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.json,first["285A"])
        self.assertEqual(response.headers["Cache-Control"],"no-store")

    def test_failure_after_price_write_rolls_back_price_and_publication_together(self):
        self.publish()
        original = store.bulk_upsert
        def fail(cur,table,*args,**kwargs):
            if table == "price_adjustment_state": raise RuntimeError("interrupted")
            return original(cur,table,*args,**kwargs)
        self.rows[0]["adj_close"]=D(1)
        with patch.object(store,"bulk_upsert",side_effect=fail), self.assertRaises(RuntimeError):
            self.publish("broken")
        self.assertEqual(store.load_candles(["285A"],date(2026,9,1))["285A"][0]["close"],2000.)

    def test_history_revision_changes_only_when_past_series_is_rebuilt(self):
        self.publish()
        revision=lambda:self.conn.execute("SELECT series_revision FROM price_adjustment_state").fetchone()[0]
        first=revision()
        self.publish("daily_increment")
        self.assertEqual(revision(),first)
        with self.db() as cur:
            store.publish(cur,"285A",self.rows,[self.action],self.basis,"raw","corrected_history",rebuild=True)
        self.assertNotEqual(revision(),first)

    def test_limited_rebuild_retains_but_does_not_publish_unverified_older_rows(self):
        self.publish()
        with self.db() as cur:
            store.publish(cur,'285A',self.rows[-1:],[self.action],self.basis,'raw','verified_window',rebuild=True)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM daily_prices').fetchone()[0],2)
        self.assertEqual([r['date'] for r in store.load_candles(['285A'],date(2026,9,1))['285A']],['2026-09-29'])

    def test_expired_schedule_candidate_needs_official_record_date_and_complete_calendar(self):
        import corporate_actions as official
        self.conn.executescript("""CREATE TABLE disclosures (code TEXT,title TEXT,pdf_url TEXT,disclosed_at DATE);
            CREATE TABLE trading_calendar (date DATE,is_holiday INT);
            INSERT INTO disclosures VALUES ('1321','受益権分割','https://www2.jpx.co.jp/disc/13210/140120260825525905.pdf','2026-08-25');
            INSERT INTO trading_calendar VALUES ('2026-10-05',0),('2026-10-06',0);""")
        document=Mock(); document.__enter__=Mock(return_value=document); document.__exit__=Mock(return_value=False)
        document.pages=[Mock(extract_text=Mock(return_value='NEXT FUNDS 日経225 (1321) 1口を100口に分割 2026年10月6日 2026年10月7日 NEXT FUNDS 別銘柄 (1328) 1口を50口に分割 2026年10月30日'))]
        with patch.object(official,'db',self.db),patch.object(official,'get_bytes',return_value=b'pdf'), \
                patch.object(official,'_remember_document'),patch.object(official,'put_action') as put, \
                patch('pdfplumber.open',return_value=document):
            self.assertTrue(official.confirm_disclosed_candidate('1321',date(2026,10,5)))
            action=put.call_args.args[0]
            self.assertEqual((action.before,action.after,action.record_date),(D(1),D(100),date(2026,10,6)))
            document.pages=[Mock(extract_text=Mock(return_value='対象ETF NEXT FUNDS 日経225 (1321) NEXT FUNDS 金 (1328) 分割比率 (1321)1口を100口に分割 (1328)1口を50口に分割 分割基準日/分割効力発生日 (1321)2026年10月6日2026年10月7日 (1328)2026年10月30日2026年11月2日'))]
            self.assertTrue(official.confirm_disclosed_candidate('1321',date(2026,10,5)))
            self.conn.execute("DELETE FROM trading_calendar WHERE date='2026-10-06'");self.conn.commit()
            self.assertFalse(official.confirm_disclosed_candidate('1321',date(2026,10,5)))

    def test_historical_technical_close_and_ma_use_the_same_basis(self):
        from compute_price_stats import compute_stock_stats, STAT_COLS
        prices=[(date(2026,9,21+i),2000.,2100.,1900.,300.,6000.,100) for i in range(5)]
        stats=dict(zip(STAT_COLS,compute_stock_stats(prices,(2100,1900),(2100,1900),None,{})))
        self.assertEqual(stats['close'],2000.)
        self.assertEqual(stats['ma5'],2000.)
        self.assertEqual(stats['turnover_day'],0.01)  # 生終値×生出来高=60万円。

    def test_long_history_reader_batches_codes_and_rejects_unsafe_identifiers(self):
        self.publish()
        self.conn.execute("INSERT INTO daily_prices (code,date,close) VALUES ('9999','2026-10-01',10)")
        self.conn.commit()
        with self.db() as cur:
            rows=list(store.iter_price_rows(cur,("code","date","close"),batch_size=1,since=date(2026,9,1)))
            self.assertEqual(len(rows),2)
            self.assertTrue(all(r[0]=='285A' for r in rows))  # 未公開の9999は共通ビューから出ない。
            with self.assertRaises(ValueError):list(store.iter_price_rows(cur,("close;DROP TABLE daily_prices",)))

    def test_stale_result_cannot_overwrite_newer_snapshot_and_hold_hides_chart(self):
        self.publish()
        with self.assertRaises(StalePublication): self.publish("late",datetime(2026,10,29,8))
        store.hold("285A","official mismatch")
        self.assertEqual(store.load_candles(["285A"],date(2026,9,1)),{})
        self.assertEqual(app.app.test_client().get("/api/watchlist/chart/285A").status_code,503)

    def test_action_change_during_fetch_rejects_old_series(self):
        self.conn.execute("UPDATE corporate_actions SET new_shares=5"); self.conn.commit()
        with self.assertRaises(PriceBasisError): self.publish()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM daily_prices").fetchone()[0],0)

    def test_official_ohlcv_replaces_bad_provider_values_after_basis_is_confirmed(self):
        self.conn.execute("INSERT INTO price_official_checks (code,date,open,high,low,close,volume) VALUES ('285A','2026-09-28',6000,6300,5700,6000,100)")
        self.conn.commit()
        source=[dict(code="285A",date="2026-09-28",open=2000,high=10,low=1900,close=2000,volume=999)]
        with patch("price_pipeline.db",self.db):
            candidate=_with_official_values("285A",source,[self.action],self.basis,"split_adjusted","raw")
        self.assertEqual(source[0]["high"],10)  # 取得原本は加工しない。
        result=normalize(candidate,[self.action],self.basis,"split_adjusted",volume_basis="raw")
        self.assertEqual(result[0]["high"],D(6300))
        self.assertEqual(result[0]["adj_high"],D(2100))
        self.assertEqual(result[0]["adj_volume"],D(300))

    def test_official_audit_detects_bad_adjusted_high_even_when_close_is_correct(self):
        self.publish()
        self.conn.execute("INSERT INTO price_official_checks (code,date,open,high,low,close,volume,official_adj_close,official_adj_open,official_adj_high,official_adj_low,official_adj_volume) VALUES ('285A','2026-09-28',6000,6300,5700,6000,100,2000,2000,2100,1900,300)")
        self.conn.execute("UPDATE daily_prices SET adj_high=20000 WHERE date='2026-09-28'"); self.conn.commit()
        with patch.object(verification,"db",self.db),patch.object(verification,"free_cutoff",return_value=self.basis):
            result=verification.audit_date(date(2026,9,28),refetch=False)
        self.assertEqual(result["mismatches"],["285A"])
        self.assertIn("adjusted_high",store.state_for("285A")["error"])

    def test_official_audit_preserves_reference_values_and_bumps_once_for_multiple_holds(self):
        target = date(2026, 9, 28)
        for code, official_close in (("1001", 95), ("1002", 105), ("1003", 100)):
            self.conn.execute("""INSERT INTO daily_prices (code,date,close) VALUES (?,?,100)""", (code, target))
            self.conn.execute("""INSERT INTO price_official_checks (code,date,close) VALUES (?,?,?)""",
                              (code, target, official_close))
        self.conn.commit()
        with patch.object(verification, "db", self.db), patch.object(verification, "free_cutoff", return_value=self.basis):
            result = verification.audit_date(target, refetch=False)
        self.assertEqual(result, {"date": str(target), "checked": 3, "mismatches": ["1001", "1002"]})
        self.assertEqual(
            self.conn.execute("SELECT code,close,status FROM price_official_checks ORDER BY code").fetchall(),
            [("1001", D(95), "mismatch"), ("1002", D(105), "mismatch"), ("1003", D(100), "matched")],
        )
        states = dict(self.conn.execute("SELECT name,value FROM price_sync_state"))
        self.assertEqual(states, {"jquants_date:2026-09-28": "3", store.PUBLICATION_GENERATION: "1"})
        self.assertEqual(self.conn.execute("SELECT code FROM price_adjustment_state ORDER BY code").fetchall(),
                         [("1001",), ("1002",)])

    def test_integrity_checks_null_prices_and_split_adjusted_series(self):
        self.publish()
        self.conn.execute("UPDATE daily_prices SET adj_high=20000 WHERE code='285A' AND date='2026-09-28'")
        self.conn.execute("""INSERT INTO daily_prices (code,date,close,adj_close,open,adj_open,price_basis)
                             VALUES ('1001','2026-09-28',100,100,100,NULL,'raw'),
                                    ('1002','2026-09-28',100,100,NULL,NULL,'raw'),
                                    ('1003','2026-09-28',100,NULL,NULL,NULL,'raw')""")
        self.conn.commit()
        with patch("price_pipeline.db", self.db), patch("price_pipeline.ensure_schema"), \
             patch("price_pipeline.jst_today", return_value=self.basis):
            self.assertEqual(check_integrity()["held"], ["1001", "1003", "285A"])


class OfficialFetchTest(unittest.TestCase):
    def test_official_bonus_allocation_is_added_to_existing_shares(self):
        line="2814 佐藤食品工業 SATO FOODS INDUSTRIES CO.,LTD. 2025.12.29 2025.12.31 1:0.1 株式無償割当て"
        pdf=Mock();pdf.pages=[Mock()];pdf.pages[0].extract_text.return_value=line
        with patch("pdfplumber.open") as open_pdf:
            open_pdf.return_value.__enter__.return_value=pdf
            action=parse_monthly_pdf(b"fixture","https://www.jpx.co.jp/")[0]
        self.assertEqual(action.kind,"bonus")
        self.assertEqual(action.after,D("1.1"))
        row=dict(code="2814",date="2025-12-26",open=1100,high=1100,low=1100,close=1100,volume=1000)
        adjusted=normalize([row],[action],date(2026,1,1),"raw")[0]
        self.assertEqual(adjusted["adj_close"],D(1000))
        self.assertEqual(adjusted["adj_volume"],D(1100))
        confirmed=parse_disclosure_ratio("2025年12月31日を基準日とし普通株式1株につき0.1株の割合で無償割当します。",action,"株式無償割当てのお知らせ")
        self.assertEqual(confirmed.after,D("1.1"))

    def test_rate_limit_response_defers_the_shared_account_before_retrying(self):
        limited=Mock(status_code=429);success=Mock(status_code=200)
        success.json.return_value={"data":[{"Date":"2026-01-05"}]}
        with patch.object(verification.requests,"get",side_effect=[limited,success]), \
             patch.object(verification,"reserve_request_slot") as reserve,patch.object(verification,"defer_requests") as defer:
            self.assertEqual(len(verification.fetch_bars(target=date(2026,1,5))),1)
        self.assertEqual(reserve.call_count,2)
        defer.assert_called_once()

    def test_unparsed_later_correction_blocks_old_ratio_instead_of_republishing_it(self):
        action=Action("285A",date(2026,9,29),D(1),D(3),record_date=date(2026,9,30))
        cur=Mock();cur.fetchall.side_effect=[[("285A",)],[("（訂正）株式分割のお知らせ","https://www2.jpx.co.jp/disc/example.pdf")]]
        @contextmanager
        def db(): yield cur
        pdf=Mock();pdf.pages=[Mock()];pdf.pages[0].extract_text.return_value="2026年9月30日を基準日とする株式分割の比率を訂正します。詳細は別表。"
        with patch("corporate_actions.load_actions",return_value={"285A":[action]}),patch("corporate_actions.db",db), \
             patch("corporate_actions.get_bytes",return_value=b"pdf"),patch("corporate_actions._remember_document"), \
             patch("corporate_actions.put_action",return_value=True) as put,patch("pdfplumber.open") as open_pdf:
            open_pdf.return_value.__enter__.return_value=pdf
            result=resolve_disclosures()
        self.assertTrue(result["errors"])
        self.assertEqual(put.call_args.args[0].status,"conflict")
        end=cur.execute.call_args.args[1][2]
        self.assertGreater(end.date(),action.record_date)  # 実施後の訂正も読む。

    def test_expired_free_window_dates_do_not_block_the_new_verification_queue(self):
        cur=Mock()
        cur.fetchall.side_effect=[[(date(2026,8,13),),(date(2026,8,14),)],
                                   [("jquants_date:2024-01-01",)],[("jquants_date:2024-02-01",)]]
        @contextmanager
        def db(): yield cur
        def audited(target): return {"date":str(target),"checked":1,"mismatches":[]}
        with patch.object(verification,"db",db), patch.object(verification,"ensure_schema"), \
             patch.object(verification,"jst_today",return_value=date(2026,11,7)), \
             patch.object(verification,"audit_date",side_effect=audited) as audit:
            verification.run_audit()
        self.assertEqual([c.args[0] for c in audit.call_args_list],[date(2026,8,14),date(2026,8,13)])

    def test_pagination_uses_documented_from_to_and_preserves_all_pages(self):
        replies = [Mock(status_code=200),Mock(status_code=200)]
        replies[0].json.return_value={"data":[{"Date":"2026-01-05"}],"pagination_key":"page2"}
        replies[1].json.return_value={"data":[{"Date":"2026-01-06"}]}
        with patch.object(verification.requests,"get",side_effect=replies) as get, patch.object(verification,"reserve_request_slot"):
            result=verification.fetch_bars(code="285A",since=date(2026,1,1),until=date(2026,1,31))
        self.assertEqual(len(result),2)
        params=get.call_args.kwargs["params"]
        self.assertEqual(params,{"code":"285A","from":"2026-01-01","to":"2026-01-31","pagination_key":"page2"})

    def test_empty_official_day_is_not_recorded_as_verified(self):
        with patch.object(verification,"fetch_bars",return_value=[]), patch.object(verification,"remember_bars") as remember:
            with self.assertRaises(RuntimeError):verification.audit_date(date(2025,1,6))
        remember.assert_not_called()

    def test_jpx_etf_row_and_multi_issue_disclosure_select_the_right_code(self):
        line="ETF 1306 NEXT FUNDS TOPIX Exchange Traded Fund 2026.03.30 2026.03.31 1:10 受益権分割"
        pdf=Mock();pdf.pages=[Mock()];pdf.pages[0].extract_text.return_value=line
        with patch("pdfplumber.open") as open_pdf:
            open_pdf.return_value.__enter__.return_value=pdf
            result=parse_monthly_pdf(b"fixture","https://www.jpx.co.jp/")
        self.assertEqual(result[0].price_factor,D("0.1"))
        action=Action("1546",date(2026,11,4),D(1),D(1),status="needs_ratio",record_date=date(2026,11,5))
        result=parse_disclosure_ratio("2026年11月5日 （1328）1口を50口に分割 （1546）1口を400口に分割",action)
        self.assertEqual(result.after,D(400))


if __name__ == "__main__": unittest.main()
