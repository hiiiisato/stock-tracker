import unittest
from compute_price_stats import price_extrema

class PriceRangeTest(unittest.TestCase):
    def test_sql_bounds(self):
        for values in ([12.5], [1,3,2,0], [-1,5,5], [0,0]):
            pair=None
            for v in values:
                pair=price_extrema(pair,v)
            self.assertEqual(pair,(max(values),min(values)))

class SnapshotBudgetTest(unittest.TestCase):
    def test_current_skips_history(self):
        from datetime import date
        from unittest.mock import Mock
        import zlib
        from screening_snapshot import load_snapshot
        cur = Mock()
        day = date(2026, 12, 18)
        cur.fetchone.side_effect = [(day,), ('id', zlib.compress(b'[{"_is_active": true,"code":"7203"},{"_is_active":false}]'))]
        self.assertEqual(load_snapshot(cur,current=True), (day,[{'code':'7203'}],'id'))
        self.assertEqual(cur.execute.call_count,2)
        for call in cur.execute.call_args_list:
            self.assertNotIn('price_stats_history',call.args[0])

    def test_history_only_and_pre_ready(self):
        from datetime import date
        from unittest.mock import Mock
        from screening_snapshot import available_snapshot_dates
        cur = Mock()
        a,b,c = [date(2026,12,n) for n in (14,15,16)]
        cur.fetchall.side_effect = [[], [(a,),(b,)], [('id',b)],[(a,),(c,)]]
        self.assertEqual(available_snapshot_dates(cur),[a,b])
        self.assertEqual(available_snapshot_dates(cur),[a,b])
        self.assertEqual(cur.execute.call_args.args[1],(b,))

    def test_cache_retains_date_and_id_without_second_load(self):
        from datetime import date
        from unittest.mock import Mock, patch
        import app
        with patch.object(app, '_cache', {}), patch('price_store.publication_generation',return_value=1), patch.object(app,'get_conn',return_value=Mock()) as conn, patch('screening_snapshot.load_snapshot',return_value=(date(2026,12,18), [], 'v1')):
            for _ in range(2):
                with app.app.test_request_context('/api/screen'):
                    body,status,headers=app.api_screen()
                    self.assertEqual((body,status),('[]',200))
                    self.assertEqual(headers['X-Screen-Snapshot-Date'],'2026-12-18')
                    self.assertEqual(headers['X-Screen-Snapshot-Id'],'v1')
            conn.assert_called_once()
