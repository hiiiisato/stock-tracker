from contextlib import contextmanager
from datetime import date
import unittest
from unittest.mock import Mock, call, patch

from pymysql.err import OperationalError

import price_store
import valuation_metrics


class _Cursor:
    def __init__(self, *, updated=0, rebuild_codes=()):
        self.updated = updated
        self.rebuild_codes = list(rebuild_codes)
        self.rowcount = 0
        self.calls = []

    def execute(self, sql, params=()):
        self.calls.append((sql, list(params)))
        self.rowcount = self.updated if sql.lstrip().startswith("UPDATE") else 0

    def fetchall(self):
        return [(code,) for code in self.rebuild_codes]


class ValuationPriceRefreshTest(unittest.TestCase):
    def _run(self, cursor, codes=None, rebuilt=0):
        @contextmanager
        def fake_db():
            yield cursor

        with (
            patch.object(valuation_metrics, "db", fake_db),
            patch.object(valuation_metrics, "ensure_schema"),
            patch.object(valuation_metrics, "bump_generation") as bump,
            patch.object(
                valuation_metrics,
                "rebuild_valuation_metrics",
                return_value=rebuilt,
            ) as rebuild,
        ):
            result = valuation_metrics.refresh_valuation_prices(codes)
        return result, bump, rebuild

    def test_normal_day_is_one_set_update_without_financial_joins(self):
        cursor = _Cursor(updated=4_190)
        result, bump, rebuild = self._run(cursor)
        update_sql = cursor.calls[0][0]
        self.assertEqual(result, 4_190)
        self.assertIn("UPDATE valuation_metrics_current", update_sql)
        self.assertNotIn("per_share_fact", update_sql)
        bump.assert_called_once_with(cursor, price_store.VALUATION_GENERATION)
        rebuild.assert_not_called()

    def test_only_missing_or_digest_changed_codes_are_fully_rebuilt(self):
        cursor = _Cursor(updated=12, rebuild_codes=("1926", "7203"))
        result, _bump, rebuild = self._run(cursor, ["1926", "7203"], rebuilt=2)
        self.assertEqual(result, 14)
        rebuild.assert_called_once_with(["1926", "7203"])
        self.assertTrue(all("s.code IN" in sql for sql, _params in cursor.calls))


class ValuationBatchTest(unittest.TestCase):
    def test_lock_timeout_retries_only_the_failed_batch(self):
        target = date(2026, 12, 12)
        with (
            patch.object(valuation_metrics, "db"),
            patch.object(valuation_metrics, "ensure_schema"),
            patch.object(valuation_metrics, "BATCH_CODES", 1),
            patch.object(valuation_metrics, "_rebuild_batch",
                         side_effect=[1, OperationalError(1205, "lock timeout"), 1]) as rebuild,
            patch.object(valuation_metrics.time, "sleep") as sleep,
        ):
            result = valuation_metrics.rebuild_valuation_metrics(["7203", "1926"], basis_date=target)
        self.assertEqual(result, 2)
        self.assertEqual(rebuild.call_args_list, [call(["1926"], target), call(["7203"], target), call(["7203"], target)])
        sleep.assert_called_once_with(1)

    def test_changed_price_version_is_reloaded_before_any_write(self):
        target = date(2026, 12, 12)
        old_version = ("7203", target, target, "old", "digest")
        new_version = ("7203", target, target, "new", "digest")
        first = Mock()
        first.fetchall.side_effect = [[(*old_version, 3000, None, None)], [], [], [], [new_version]]
        second = Mock()
        second.fetchall.side_effect = [[(*new_version, 3001, None, None)], [], [], [], [new_version]]
        sessions = iter((Mock(), first, second))

        @contextmanager
        def fake_db():
            yield next(sessions)

        with (
            patch.object(valuation_metrics, "db", fake_db),
            patch.object(valuation_metrics, "ensure_schema"),
            patch.object(valuation_metrics, "bulk_upsert") as save,
            patch.object(valuation_metrics, "bump_generation") as bump,
            patch.object(valuation_metrics.time, "sleep"),
        ):
            result = valuation_metrics.rebuild_valuation_metrics(["7203"], basis_date=target)
        self.assertEqual(result, 1)
        self.assertEqual(save.call_count, 2)
        self.assertIs(save.call_args_list[0].args[0], second)
        self.assertEqual(save.call_args_list[0].args[3][0][:5], new_version)
        self.assertIn("UPDATE stock_fundamentals", second.execute.call_args.args[0])
        bump.assert_called_once_with(second, price_store.VALUATION_GENERATION)


class PublicationGenerationTest(unittest.TestCase):
    def test_cache_tracks_both_generations_and_accepts_a_missing_valuation_generation(self):
        price, valuation = price_store.PUBLICATION_GENERATION, price_store.VALUATION_GENERATION
        cursor = Mock()
        cursor.fetchall.side_effect = [[(price, "5")], [(valuation, "1"), (price, "5")],
                                       [(price, "6"), (valuation, "1")]]

        @contextmanager
        def fake_db():
            yield cursor

        with (
            patch.object(price_store, "db", fake_db),
            patch.object(price_store, "_generation_cache", (0.0, None)),
            patch.object(price_store.time, "monotonic", side_effect=[0, 4, 5, 10]),
        ):
            initial = price_store.publication_generation()
            cached = price_store.publication_generation()
            valuation_updated = price_store.publication_generation()
            price_updated = price_store.publication_generation()
        self.assertEqual(initial, cached)
        self.assertEqual(len({initial, valuation_updated, price_updated}), 3)
        self.assertEqual(cursor.execute.call_count, 3)
        self.assertEqual(cursor.execute.call_args.args[1], (price, valuation))


if __name__ == "__main__":
    unittest.main()
