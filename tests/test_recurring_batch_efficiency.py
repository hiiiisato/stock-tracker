from datetime import date, timedelta
from decimal import Decimal
import unittest
from unittest.mock import Mock, patch

import requests

import compute_stats_history as history
import money_flow
import price_store
import theme_master
import theme_score


class ThemeSyncTest(unittest.TestCase):
    def run_sync(self, list_status, member_status):
        conn = Mock()
        cur = conn.cursor.return_value
        cur.fetchall.return_value = [(i, f"テーマ{i}") for i in range(120)]

        def failure(status):
            response = requests.Response()
            response.status_code = status
            return requests.HTTPError(str(status), response=response)

        with (
            patch.object(theme_master, "get_conn", return_value=conn),
            patch.object(theme_master, "ensure_tables"),
            patch.object(theme_master, "ensure_manual_and_longrun"),
            patch.object(theme_master, "fetch_theme_list", side_effect=failure(list_status)),
            patch.object(theme_master, "fetch_members", side_effect=failure(member_status)) as fetch,
            patch.object(theme_master.time, "sleep"),
        ):
            result = theme_master.sync(verbose=False)
        self.assertEqual(result["synced"], 0)
        self.assertEqual(cur.execute.call_count, 1)
        return fetch.call_count

    def test_stops_after_repeated_site_denial_but_continues_on_individual_missing_pages(self):
        self.assertEqual(self.run_sync(405, 405), 2)
        self.assertEqual(self.run_sync(404, 404), 120)

    def test_rate_limit_on_list_blocks_followup_requests(self):
        self.assertEqual(self.run_sync(429, 405), 0)

    def test_member_errors_do_not_establish_site_wide_denial_on_their_own(self):
        self.assertEqual(self.run_sync(404, 405), 120)


class ThemeStatsTest(unittest.TestCase):
    def test_bulk_raw_read_rewrites_only_a_changed_day(self):
        first, second = date(2026, 1, 5), date(2026, 1, 6)
        conn = Mock()
        cur = conn.cursor.return_value
        cur.fetchall.side_effect = [
            [(first, "1234", 1, 100), (second, "1234", -1, 200)],
            [(first, 1, 1, Decimal("1.0000"), 100, 100, Decimal("1.0000")),
             (second, 1, 1, Decimal("1.0000"), 200, 200, Decimal("1.0000"))],
        ]
        members = {1: [{"code": "1234", "weight": 60}]}
        with patch.object(theme_score, "bulk_upsert") as save:
            count = theme_score._compute_raw_days(conn, [first, second], members)
        self.assertEqual(count, 1)
        self.assertEqual(cur.execute.call_count, 2)
        self.assertEqual(save.call_args.args[3], [(second, 1, 1, -1.0, 200, -200, 0.0)])

    def test_full_derived_recalculation_writes_only_differing_values(self):
        first, second = date(2026, 1, 5), date(2026, 1, 6)
        conn = Mock()
        conn.cursor.return_value.fetchall.return_value = [
            (first, 1, 1, 100, Decimal("0.5"), Decimal("100.0000"), Decimal("1.0000"), Decimal("0.0000")),
            (second, 1, 1, 100, Decimal("0.5"), Decimal("99.0000"), Decimal("1.0000"), Decimal("0.0000")),
        ]
        with patch.object(theme_score, "bulk_upsert") as save, patch.object(price_store, "bump_generation"):
            self.assertEqual(theme_score._update_derived(conn), 1)
        self.assertEqual(save.call_args.args[3], [(second, 1, 101.0, 1.0, 0.4)])


class MoneyFlowWriteTest(unittest.TestCase):
    def test_only_changed_new_and_obsolete_keys_are_written(self):
        week = date(2026, 12, 11)
        stable = (week, "theme", "A", "A", 5, 100.0, 2.0, None, None, 1.0, 1.0, 40.0,
                  None, "neutral", week, "[]", "2026-12-11 00:00:00")
        changed_key = (week, "theme", "B", *stable[3:])
        removed = (week, "theme", "C", *stable[3:])
        new = (week, "theme", "D", *stable[3:])
        changed = (*changed_key[:5], 200.0, *changed_key[6:])
        cur = Mock()
        cur.fetchall.return_value = [row[:-1] for row in (stable, changed_key, removed)]
        with patch.object(money_flow, "bulk_upsert") as save:
            count = money_flow._save_weekly_rows(cur, [week], [stable, changed, new])
        self.assertEqual(count, 2)
        self.assertEqual(save.call_args.args[3], [changed, new])
        self.assertIn("DELETE FROM money_flow_weekly", cur.execute.call_args.args[0])
        self.assertEqual(cur.execute.call_args.args[1], list(removed[:3]))


class ScreeningHistoryReadTest(unittest.TestCase):
    def test_historical_price_read_uses_only_requested_codes_and_date_range(self):
        start, stop = date(2024, 1, 1), date(2025, 1, 1)
        cur = Mock()
        cur.fetchall.return_value = [("7203", start)]
        rows = list(price_store.iter_price_rows(cur, ("code", "date"), since=start, before=stop, codes=["7203"]))
        self.assertEqual(rows, [("7203", start)])
        cur.execute.assert_called_once()
        sql, params = cur.execute.call_args.args
        self.assertIn("p.date < %s", sql)
        self.assertIn("p.code IN (%s)", sql)
        self.assertEqual(params, [start, stop, "7203"])

    def test_established_schema_uses_no_alter_statements(self):
        conn = Mock()
        cur = conn.cursor.return_value
        cur.fetchall.return_value = [(column,) for column in history.HISTORY_COLS]
        with patch.object(history, "get_conn", return_value=conn), patch("screening_snapshot.ensure_schema"):
            history._ensure_table()
        self.assertFalse(any(call.args[0].startswith("ALTER") for call in cur.execute.call_args_list))

    def test_daily_load_keeps_market_week_end_for_a_repaired_stock(self):
        last = date(2026, 12, 11)
        old_week_end = date(2024, 11, 8)
        conn = Mock()
        cur = conn.cursor.return_value
        cur.fetchall.side_effect = [[("7203", "rev")], [("7203",)], [(old_week_end,)]]
        cur.fetchone.side_effect = [(history.FINANCIAL_FORMULA_VERSION,), (last,)]
        prices = {"7203": [(old_week_end - timedelta(days=1),)], "1234": [(last,)]}
        with (
            patch.object(history, "_ensure_table"),
            patch.object(history, "get_conn", return_value=conn),
            patch.object(history, "_load_all", return_value=(prices, {}, {}, {}, {}, [], {})) as load,
            patch.object(history, "_compute_snapshot", return_value=[]) as calculate,
            patch.object(history, "_finalize_sync_state"),
        ):
            history.run(latest_only=True)
        load.assert_called_once_with(cur, last - timedelta(days=510), {"7203"})
        by_date = {call.args[0]: set(call.args[1]) for call in calculate.call_args_list}
        self.assertNotIn(old_week_end - timedelta(days=1), by_date)
        self.assertEqual(by_date[old_week_end], {"7203"})
        self.assertEqual(by_date[last], {"7203", "1234"})
