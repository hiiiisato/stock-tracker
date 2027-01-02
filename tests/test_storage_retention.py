import base64
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import gzip
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zlib

from compute_stats_history import HISTORY_COLS, _history_row_changed
import db_storage_maintenance as maintenance
from financial_metric_engine import FINANCIAL_FORMULA_VERSION
from price_store import (
    classify_price_snapshot_protection,
    is_price_snapshot_auto_prune_enabled,
    prune_routine_snapshots,
)
from screening_snapshot import (
    DEFAULT_KEEP_VERSIONS,
    is_auto_prune_enabled,
    prune_snapshot_versions,
    publish_snapshot,
    serialize_history_rows,
)


class _MetadataCursor:
    def execute(self, _sql, _params=None):
        return None

    def fetchall(self):
        return [("7203", "トヨタ自動車", 1)]


class _InMemoryScreeningCursor:
    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self.inserts = 0
        self.deletes = 0
        self._last_result = []

    def execute(self, sql, params=None):
        params = params or ()
        s = " ".join(sql.split())
        if s.startswith("SELECT snapshot_date, row_count, quality_json FROM screening_snapshots"):
            ready = [r for r in self.rows if r["status"] == "ready"]
            ready.sort(key=lambda r: (r["snapshot_date"], r["published_at"]), reverse=True)
            self._last_result = [
                (ready[0]["snapshot_date"], ready[0]["row_count"], ready[0]["quality_json"])
            ] if ready else []
        elif s.startswith("SELECT snapshot_id, content_digest, financial_formula_version FROM screening_snapshots"):
            target_date = params[0]
            ready = [r for r in self.rows if r["status"] == "ready" and r["snapshot_date"] == target_date]
            ready.sort(key=lambda r: (r["published_at"], r["created_at"], r["snapshot_id"]), reverse=True)
            self._last_result = [
                (ready[0]["snapshot_id"], ready[0]["content_digest"], ready[0]["financial_formula_version"])
            ] if ready else []
        elif s.startswith("SELECT snapshot_id, snapshot_date FROM screening_snapshots"):
            if "AND snapshot_date=%s" in s:
                target_date = params[0]
                ready = [r for r in self.rows if r["status"] == "ready" and r["snapshot_date"] == target_date]
                ready.sort(key=lambda r: (r["published_at"], r["created_at"], r["snapshot_id"]), reverse=True)
            else:
                ready = [r for r in self.rows if r["status"] == "ready"]
                ready.sort(key=lambda r: (r["snapshot_date"], -r["published_at"].timestamp(), r["snapshot_id"]))
            self._last_result = [(r["snapshot_id"], r["snapshot_date"]) for r in ready]
        elif s.startswith("SELECT snapshot_id, snapshot_date, content_digest, status, row_count, quality_json, financial_formula_version, payload, created_at, published_at FROM screening_snapshots WHERE snapshot_id IN"):
            wanted = set(params)
            self._last_result = [
                (
                    r["snapshot_id"], r["snapshot_date"], r["content_digest"], r["status"],
                    r["row_count"], r["quality_json"], r["financial_formula_version"],
                    r["payload"], r["created_at"], r["published_at"],
                )
                for r in self.rows if r["snapshot_id"] in wanted
            ]
        elif s.startswith("DELETE FROM screening_snapshots WHERE snapshot_id IN"):
            drop_set = set(params)
            before = len(self.rows)
            self.rows = [r for r in self.rows if r["snapshot_id"] not in drop_set]
            self.deletes += before - len(self.rows)
            self._last_result = []
        elif s.startswith("INSERT INTO screening_snapshots"):
            sid, sdate, digest, row_count, quality_json, formula_ver, payload = params
            now = datetime(2027, 1, 2, 12, 0, len(self.rows) + self.inserts)
            self.rows = [r for r in self.rows if r["snapshot_id"] != sid]
            self.rows.append({
                "snapshot_id": sid,
                "snapshot_date": sdate,
                "content_digest": digest,
                "status": "ready",
                "row_count": row_count,
                "quality_json": quality_json,
                "financial_formula_version": formula_ver,
                "payload": payload,
                "created_at": now,
                "published_at": now,
            })
            self.inserts += 1
            self._last_result = []
        else:
            raise AssertionError(f"Unexpected SQL: {s}")

    def fetchone(self):
        return self._last_result[0] if self._last_result else None

    def fetchall(self):
        return list(self._last_result)


def _make_screening_backup(bdir: Path, count: int, *, corrupt_index: int | None = None, corrupt_mode: str = "zlib") -> list[str]:
    """テスト用の screening_snapshots バックアップ一式を作成する。"""
    bdir.mkdir(parents=True, exist_ok=True)
    fpath = bdir / "screening_snapshots_obsolete.jsonl.gz"
    ids_path = bdir / "screening_snapshots_obsolete_ids.txt"
    ids = []
    with gzip.open(fpath, "wt", encoding="utf-8") as gz:
        for i in range(count):
            sid = f"sid_{i:04d}"
            ids.append(sid)
            payload_json = json.dumps([{"code": "7203", "seq": i}], separators=(",", ":")).encode("utf-8")
            content_digest = hashlib.sha256(payload_json).hexdigest()
            compressed = zlib.compress(payload_json)
            if corrupt_index == i:
                if corrupt_mode == "zlib":
                    compressed = b"not-valid-zlib-bytes"
                elif corrupt_mode == "digest":
                    content_digest = "0" * 64
            rec = {
                "snapshot_id": sid,
                "snapshot_date": "2026-12-30",
                "content_digest": content_digest,
                "status": "ready",
                "row_count": 1,
                "quality_json": "{}",
                "financial_formula_version": FINANCIAL_FORMULA_VERSION,
                "payload_sha256": hashlib.sha256(compressed).hexdigest(),
                "payload_b64": base64.b64encode(compressed).decode("ascii"),
            }
            gz.write(json.dumps(rec) + "\n")
    ids_path.write_text("\n".join(sorted(ids)) + "\n", encoding="utf-8")
    manifest = {
        "created_at_utc": "2027-01-02T00:00:00+00:00",
        "files": {
            fpath.name: {
                "table": "screening_snapshots",
                "id_field": "snapshot_id",
                "rows": len(ids),
                "sha256": maintenance._sha256_file(fpath),
                "ids_file": ids_path.name,
                "ids_file_sha256": maintenance._sha256_file(ids_path),
                "ids_sha256": maintenance._ids_sha256(ids),
            }
        },
    }
    (bdir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return ids


class StorageRetentionTest(unittest.TestCase):
    def _stock(self, close_price=3312):
        values = {column: None for column in HISTORY_COLS}
        values.update({
            "code": "7203",
            "snapshot_date": date(2026, 12, 30),
            "market": "プライム",
            "close": close_price,
            "ma25": 3200,
            "ma50": 3150,
            "ma75": 3086.1867,
            "per": 10.2,
            "pbr": 0.98,
            "roe": 10.1,
            "div_yield": 3.02,
            "market_cap": 50_000_000_000_000,
            "cf_positive": 1,
            "turnover_20d": 962.95,
            "dev_ma75": 7.32,
        })
        row = tuple(values[column] for column in HISTORY_COLS)
        return serialize_history_rows(_MetadataCursor(), [row], HISTORY_COLS)[0]

    def test_auto_prune_is_disabled_by_default_until_explicitly_enabled(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SCREENING_AUTO_PRUNE_ENABLED", None)
            os.environ.pop("PRICE_SNAPSHOT_AUTO_PRUNE_ENABLED", None)
            self.assertFalse(is_auto_prune_enabled())
            self.assertFalse(is_price_snapshot_auto_prune_enabled())

            cur = _InMemoryScreeningCursor()
            d = date(2026, 12, 30)
            publish_snapshot(cur, d, [self._stock(3000)])
            publish_snapshot(cur, d, [self._stock(3100)])
            publish_snapshot(cur, d, [self._stock(3200)])
            # 既定ではバックアップ完了前の自動削除が走らないため3件すべて残る
            self.assertEqual(0, cur.deletes)
            self.assertEqual(3, len(cur.rows))

    def test_publish_skips_identical_content_and_prunes_only_after_verified_backup(self):
        cur = _InMemoryScreeningCursor()
        d = date(2026, 12, 30)

        with tempfile.TemporaryDirectory() as tmp:
            archive_dir = Path(tmp) / "auto_prune_archive"
            sid1 = publish_snapshot(cur, d, [self._stock(3000)], auto_prune=True, archive_dir=archive_dir)
            sid1_again = publish_snapshot(cur, d, [self._stock(3000)], auto_prune=True, archive_dir=archive_dir)
            self.assertEqual(sid1, sid1_again)
            self.assertEqual(1, cur.inserts)

            sid2 = publish_snapshot(cur, d, [self._stock(3100)], auto_prune=True, archive_dir=archive_dir)

            # 退避先未設定（SCREENING_PRUNE_ARCHIVE_DIR 未設定）では自動削除を実行しない
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("SCREENING_PRUNE_ARCHIVE_DIR", None)
                sid3 = publish_snapshot(cur, d, [self._stock(3200)], auto_prune=True, archive_dir=None)
            self.assertEqual(0, cur.deletes)
            self.assertEqual(3, len(cur.rows))

            # バックアップ失敗時は自動削除を実行しない（ファイルが存在するパスをディレクトリ扱いして失敗させる）
            bad_path = Path(tmp) / "not_a_dir"
            bad_path.write_text("file", encoding="utf-8")
            sid4 = publish_snapshot(cur, d, [self._stock(3300)], auto_prune=True, archive_dir=bad_path)
            self.assertEqual(0, cur.deletes)
            self.assertEqual(4, len(cur.rows))

            # 正常な退避先が指定された場合のみ、全件検証付きバックアップ後に2世代へ自動整理される
            sid5 = publish_snapshot(cur, d, [self._stock(3400)], auto_prune=True, archive_dir=archive_dir)
            self.assertEqual(3, cur.deletes)
            self.assertEqual({sid4, sid5}, {r["snapshot_id"] for r in cur.rows})
            self.assertEqual(DEFAULT_KEEP_VERSIONS, len(cur.rows))
            archived_gz = list(archive_dir.glob("screening_auto_prune_*.jsonl.gz"))
            archived_sha = list(archive_dir.glob("screening_auto_prune_*.sha256"))
            self.assertEqual(1, len(archived_gz))
            self.assertEqual(1, len(archived_sha))
            with gzip.open(archived_gz[0], "rt", encoding="utf-8") as gz:
                restored_ids = {json.loads(line)["snapshot_id"] for line in gz}
            self.assertEqual({sid1, sid2, sid3}, restored_ids)

    def test_verify_backup_catches_corruption_after_50th_record_and_verifies_isolated_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok_dir = Path(tmp) / "ok_65"
            _make_screening_backup(ok_dir, 65)
            res = maintenance.verify_backup(ok_dir)
            meta = res["screening_snapshots_obsolete.jsonl.gz"]
            self.assertEqual(65, meta["rows"])
            self.assertTrue(meta["all_rows_zlib_verified"])
            self.assertTrue(meta["isolated_restore_verified"])
            self.assertTrue((ok_dir / "verified_receipt.json").exists())

            # 51件目以降（index=55）の zlib 破損を確実に検知
            bad_zlib_dir = Path(tmp) / "bad_zlib_55"
            _make_screening_backup(bad_zlib_dir, 65, corrupt_index=55, corrupt_mode="zlib")
            with self.assertRaises(Exception):
                maintenance.verify_backup(bad_zlib_dir)

            # 51件目以降（index=60）の content_digest 不一致を確実に検知
            bad_dig_dir = Path(tmp) / "bad_digest_60"
            _make_screening_backup(bad_dig_dir, 65, corrupt_index=60, corrupt_mode="digest")
            with self.assertRaises(ValueError):
                maintenance.verify_backup(bad_dig_dir)

    def test_backup_refuses_overwrite_and_git_repo_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            existing = Path(tmp) / "existing"
            existing.mkdir()
            (existing / "manifest.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                maintenance._ensure_safe_new_backup_dir(existing)

            # .git を含む親ディレクトリ配下は拒否
            fake_repo = Path(tmp) / "repo"
            (fake_repo / ".git").mkdir(parents=True)
            with self.assertRaises(ValueError):
                maintenance._ensure_safe_new_backup_dir(fake_repo / "backups")

    def test_delete_requires_verified_backup(self):
        with self.assertRaises(ValueError):
            maintenance.compact_screening_snapshots(dry_run=False, verified_backup_dir=None)
        with self.assertRaises(ValueError):
            maintenance.prune_obsolete_price_snapshots(dry_run=False, verified_backup_dir=None)
        with self.assertRaises(ValueError):
            maintenance.drop_verified_archive_table(
                "screening_snapshots_archive_20270102_000000", confirm_verified=False
            )
        with self.assertRaises(ValueError):
            maintenance.drop_verified_archive_table("screening_snapshots", confirm_verified=True)

    def test_compact_aborts_on_unbacked_update_or_concurrent_modification_and_retains_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            bdir = Path(tmp) / "backup_1"
            _make_screening_backup(bdir, 1)  # sid_0000 のみバックアップ済み

            class _FakeConn:
                def __init__(self, cur):
                    self._cur = cur
                    self.committed = 0

                def cursor(self):
                    return self._cur

                def commit(self):
                    self.committed += 1

                def close(self):
                    pass

            class _CompactCursor:
                def __init__(self, *, extra_unbacked=False, concurrent_change=False, lock_fail=False, archive_exists=False):
                    self.extra_unbacked = extra_unbacked
                    self.concurrent_change = concurrent_change
                    self.lock_fail = lock_fail
                    self.archive_exists = archive_exists
                    self.count_calls = 0
                    self.executed = []
                    self._res = []

                def execute(self, sql, params=None):
                    s = " ".join(sql.split())
                    self.executed.append(s)
                    if s.startswith("SELECT GET_LOCK"):
                        self._res = [(0 if self.lock_fail else 1,)]
                    elif s.startswith("SELECT COUNT(*) FROM information_schema.TABLES"):
                        self._res = [(1 if self.archive_exists else 0,)]
                    elif s.startswith("SELECT COUNT(*), MAX(published_at) FROM screening_snapshots"):
                        self.count_calls += 1
                        if self.concurrent_change and self.count_calls >= 2:
                            self._res = [(4, datetime(2027, 1, 2, 13, 0, 0))]
                        else:
                            self._res = [(3, datetime(2027, 1, 2, 12, 0, 0))]
                    elif s.startswith("SELECT snapshot_id, snapshot_date, status FROM screening_snapshots"):
                        rows = [
                            ("keep_new", date(2026, 12, 30), "ready"),
                            ("keep_prev", date(2026, 12, 30), "ready"),
                            ("sid_0000", date(2026, 12, 30), "ready"),
                        ]
                        if self.extra_unbacked:
                            rows.append(("sid_unbacked_new", date(2026, 12, 30), "ready"))
                        self._res = rows
                    elif s.startswith("SELECT COUNT(*) FROM `screening_snapshots_compact_tmp"):
                        self._res = [(2,)]
                    elif s.startswith("SELECT snapshot_date, snapshot_id FROM `screening_snapshots_compact_tmp"):
                        self._res = [(date(2026, 12, 30), "keep_new")]
                    else:
                        self._res = []

                def fetchone(self):
                    return self._res[0] if self._res else None

                def fetchall(self):
                    return list(self._res)

                def close(self):
                    pass

            # 1) バックアップ後に未バックアップ行が増えている場合は中断
            c1 = _CompactCursor(extra_unbacked=True)
            with patch.object(maintenance, "get_conn", return_value=_FakeConn(c1)):
                with self.assertRaises(RuntimeError):
                    maintenance.compact_screening_snapshots(dry_run=False, verified_backup_dir=bdir)
            self.assertFalse(any("RENAME TABLE" in s for s in c1.executed))

            # 2) コピー中の同時更新検知時は中断し tmp のみ片付ける
            c2 = _CompactCursor(concurrent_change=True)
            with patch.object(maintenance, "get_conn", return_value=_FakeConn(c2)):
                with self.assertRaises(RuntimeError):
                    maintenance.compact_screening_snapshots(dry_run=False, verified_backup_dir=bdir)
            self.assertFalse(any("RENAME TABLE" in s for s in c2.executed))
            self.assertTrue(any("DROP TABLE IF EXISTS `screening_snapshots_compact_tmp" in s for s in c2.executed))

            # 3) ロック取得失敗時は即中断
            c3 = _CompactCursor(lock_fail=True)
            with patch.object(maintenance, "get_conn", return_value=_FakeConn(c3)):
                with self.assertRaises(RuntimeError):
                    maintenance.compact_screening_snapshots(dry_run=False, verified_backup_dir=bdir)

            # 4) 既存アーカイブテーブルがある場合は無条件 DROP せずエラー停止
            c4 = _CompactCursor(archive_exists=True)
            with patch.object(maintenance, "get_conn", return_value=_FakeConn(c4)):
                with self.assertRaises(FileExistsError):
                    maintenance.compact_screening_snapshots(
                        dry_run=False,
                        verified_backup_dir=bdir,
                        archive_table_name="screening_snapshots_archive_20270102_000000",
                    )
            self.assertFalse(any("DROP TABLE" in s for s in c4.executed))

            # 5) 正常完了時は RENAME のみ実行し、旧アーカイブテーブルは自動 DROP しない
            c5 = _CompactCursor()
            with patch.object(maintenance, "get_conn", return_value=_FakeConn(c5)):
                res = maintenance.compact_screening_snapshots(
                    dry_run=False,
                    verified_backup_dir=bdir,
                    archive_table_name="screening_snapshots_archive_20270102_010000",
                )
            self.assertTrue(res["compacted"])
            self.assertEqual("screening_snapshots_archive_20270102_010000", res["old_table_retained_as"])
            self.assertTrue(any("RENAME TABLE" in s for s in c5.executed))
            self.assertFalse(any("DROP TABLE" in s for s in c5.executed))

    def test_history_row_changed_ignores_series_revision_only_change(self):
        base = {col: None for col in HISTORY_COLS}
        base.update({
            "code": "7203",
            "snapshot_date": date(2026, 12, 30),
            "close": Decimal("3312.0000"),
            "roe": Decimal("10.1234"),
            "source_series_revision": "rev_old",
            "financial_formula_version": FINANCIAL_FORMULA_VERSION,
        })
        rev_only = dict(base, source_series_revision="rev_new")
        split_changed = dict(base, close=Decimal("1656.0000"), source_series_revision="rev_new")
        fin_changed = dict(base, roe=Decimal("12.5000"))

        row_base = tuple(base[c] for c in HISTORY_COLS)
        self.assertFalse(_history_row_changed(row_base, tuple(rev_only[c] for c in HISTORY_COLS)))
        self.assertTrue(_history_row_changed(row_base, tuple(split_changed[c] for c in HISTORY_COLS)))
        self.assertTrue(_history_row_changed(row_base, tuple(fin_changed[c] for c in HISTORY_COLS)))

    def test_price_snapshot_protection_uses_purpose_references_and_fail_safe(self):
        def _pack(obj):
            return zlib.compress(json.dumps(obj).encode("utf-8"))

        d1 = date(2026, 11, 1)
        d2 = date(2026, 11, 14)
        d_long = date(2026, 12, 15)

        # 通常日次は削除可能
        prot, _ = classify_price_snapshot_protection(
            source="yahoo", basis="provider_observation", date_from=d1, date_to=d2,
            payload=_pack({"rows": [], "purpose": "daily_incremental", "split_events": []}),
        )
        self.assertFalse(prot)

        # 行数に関係なく repair / full_history / split_events / 期間幅>21日 / 参照元 / 修復中コード / 展開不能 / NULL日付は保護
        for kwargs in (
            dict(source="legacy", basis="unknown", date_from=d1, date_to=d2, payload=_pack({"rows": []})),
            dict(source="yahoo", basis="provider_observation", date_from=d1, date_to=d2, payload=_pack({"rows": [], "purpose": "repair"})),
            dict(source="yahoo", basis="provider_observation", date_from=d1, date_to=d2, payload=_pack({"rows": [], "split_events": [{"date": "2026-11-05"}]})),
            dict(source="yahoo", basis="provider_observation", date_from=d1, date_to=d_long, payload=_pack({"rows": [], "purpose": "daily_incremental"})),
            dict(source="yahoo", basis="provider_observation", date_from=d1, date_to=d2, payload=_pack({"rows": [], "purpose": "daily_incremental"}), referenced_ids={"id1"}, snapshot_id="id1"),
            dict(source="yahoo", basis="provider_observation", date_from=d1, date_to=d2, payload=_pack({"rows": [], "purpose": "daily_incremental"}), protected_codes={"7203"}, code="7203"),
            dict(source="yahoo", basis="provider_observation", date_from=d1, date_to=d2, payload=b"corrupt-bytes"),
            dict(source="yahoo", basis="provider_observation", date_from=None, date_to=d2, payload=_pack({"rows": []})),
        ):
            prot, _ = classify_price_snapshot_protection(**kwargs)
            self.assertTrue(prot, f"Should be protected: {kwargs}")

    def test_prune_routine_snapshots_enforces_sql_read_limit_and_max_delete(self):
        old = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=40)
        ok_payload = zlib.compress(json.dumps({"rows": [], "purpose": "daily_incremental"}).encode("utf-8"))

        class _BoundedCursor:
            def __init__(self):
                self.select_limits = []
                self.deleted_ids = []
                self._res = []

            def execute(self, sql, params=None):
                s = " ".join(sql.split())
                if "FROM price_source_snapshots WHERE source IN" in s and "LIMIT %s" in s:
                    lim = int(params[-1])
                    self.select_limits.append(lim)
                    # read_limit を上限として返す
                    self._res = [
                        (f"id_{i}", "7203", "yahoo", "provider_observation", date(2026, 11, 1), date(2026, 11, 10), old, ok_payload)
                        for i in range(min(lim, 10))
                    ]
                elif "FROM price_adjustment_state" in s:
                    self._res = []
                elif "ORDER BY observed_at DESC, id DESC LIMIT %s" in s:
                    self._res = [("latest_1", ok_payload), ("latest_2", ok_payload)]
                elif s.startswith("DELETE FROM price_source_snapshots WHERE id IN"):
                    self.deleted_ids.extend(params)
                    self._res = []

            def fetchall(self):
                return list(self._res)

        cur = _BoundedCursor()
        deleted = prune_routine_snapshots(cur, read_limit=5, max_delete=3)
        self.assertEqual([5], cur.select_limits)
        self.assertEqual(3, deleted)
        self.assertEqual(3, len(cur.deleted_ids))

    def test_ru_budget_projection_and_console_actual_distinction(self):
        ru_ok = maintenance.evaluate_ru_budget(1_080_000, day_of_month=2, days_in_month=31)
        self.assertEqual("ok", ru_ok["status"])
        self.assertTrue(ru_ok["allow_non_essential"])

        ru_warn = maintenance.evaluate_ru_budget(14_000_000, day_of_month=10, days_in_month=31)
        self.assertEqual("warn", ru_warn["status"])

        ru_crit = maintenance.evaluate_ru_budget(16_000_000, day_of_month=10, days_in_month=31)
        self.assertEqual("critical", ru_crit["status"])
        self.assertFalse(ru_crit["allow_non_essential"])

        guard = maintenance.evaluate_free_tier_guard({"status": "ok"}, ru_crit)
        self.assertEqual("critical", guard["level"])
        self.assertFalse(guard["allow_non_essential"])
        self.assertTrue(guard["requires_owner_approval"])

        class _AuditCursor:
            def execute(self, sql, params=None):
                self._sql = sql

            def fetchall(self):
                if "price_sync_state" in self._sql:
                    return []
                return [
                    ("daily_prices", 3000000, 600 * 1024 * 1024, 70 * 1024 * 1024),
                    ("screening_snapshots", 250, 1024 * 1024, 1024 * 1024),
                ]

            def fetchone(self):
                if "price_sync_state" in self._sql:
                    return None
                if "SELECT COUNT(*)" in self._sql:
                    return (250,)
                return (1000 * 1024, 200)

        with patch.dict(os.environ, {"TIDB_CONSOLE_ACTUAL_GIB": "6.44", "TIDB_MONTHLY_RU_USED": "1080000", "TIDB_MONTHLY_RU_DAY": "2"}):
            res = maintenance.check_storage_budget(_AuditCursor())
            self.assertEqual("tidb_console_actual", res["judged_source"])
            self.assertEqual(6.44, res["console_actual_gib"])
            self.assertTrue(res["estimated_physical_is_estimate"])
            self.assertEqual("critical", res["status"])
            self.assertTrue(res["guard"]["requires_owner_approval"])


if __name__ == "__main__":
    unittest.main()
