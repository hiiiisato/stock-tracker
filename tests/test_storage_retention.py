import base64
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import gzip
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import zlib

from compute_stats_history import HISTORY_COLS, _history_row_changed
import db_storage_maintenance as maintenance
from financial_metric_engine import FINANCIAL_FORMULA_VERSION
from price_store import prune_routine_snapshots
from screening_snapshot import (
    DEFAULT_KEEP_VERSIONS,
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
    """screening_snapshots の世代管理と冪等性を検証するインメモリカーソル。"""

    def __init__(self, rows=None):
        # rows: list of dict(snapshot_id, snapshot_date, content_digest, status,
        #                    row_count, quality_json, financial_formula_version,
        #                    payload, created_at, published_at)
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


class _InMemoryPriceSnapshotCursor:
    def __init__(self, rows):
        # rows: list of dict(id, code, source, basis, observed_at, row_count)
        self.rows = list(rows)
        self._last_result = []

    def execute(self, sql, params=None):
        params = params or ()
        s = " ".join(sql.split())
        if s.startswith("SELECT id, code, source, basis, observed_at FROM price_source_snapshots"):
            max_rows = params[0]
            code_filter = params[1] if len(params) > 1 else None
            filtered = [
                r for r in self.rows
                if r["source"] in ("yahoo", "normalization")
                and r["basis"] in ("provider_observation", "raw")
                and r["row_count"] <= max_rows
                and (code_filter is None or r["code"] == code_filter)
            ]
            filtered.sort(
                key=lambda r: (r["code"], r["source"], r["basis"], r["observed_at"], r["id"]),
                reverse=False,
            )
            # Order within (code, source, basis) by observed_at DESC, id DESC
            filtered.sort(
                key=lambda r: (
                    r["code"],
                    r["source"],
                    r["basis"],
                    -r["observed_at"].timestamp(),
                    r["id"],
                )
            )
            self._last_result = [
                (r["id"], r["code"], r["source"], r["basis"], r["observed_at"])
                for r in filtered
            ]
        elif s.startswith("DELETE FROM price_source_snapshots WHERE id IN"):
            drop_set = set(params)
            self.rows = [r for r in self.rows if r["id"] not in drop_set]
            self._last_result = []
        else:
            raise AssertionError(f"Unexpected SQL: {s}")

    def fetchall(self):
        return list(self._last_result)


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

    def test_publish_skips_identical_content_and_keeps_two_versions(self):
        cur = _InMemoryScreeningCursor()
        d = date(2026, 12, 30)

        sid1 = publish_snapshot(cur, d, [self._stock(3000)])
        self.assertEqual(1, cur.inserts)
        self.assertEqual(1, len(cur.rows))

        # 同一内容の再保存はスキップされる
        sid1_again = publish_snapshot(cur, d, [self._stock(3000)])
        self.assertEqual(sid1, sid1_again)
        self.assertEqual(1, cur.inserts)
        self.assertEqual(1, len(cur.rows))

        # 2世代目（直前復旧用＋最新で計2件保持）
        sid2 = publish_snapshot(cur, d, [self._stock(3100)])
        self.assertEqual(2, cur.inserts)
        self.assertEqual({sid1, sid2}, {r["snapshot_id"] for r in cur.rows})

        # 3世代目を公開すると最古(sid1)が削除され、最新(sid3)と直前(sid2)の2世代が残る
        sid3 = publish_snapshot(cur, d, [self._stock(3200)])
        self.assertEqual(3, cur.inserts)
        self.assertEqual(1, cur.deletes)
        self.assertEqual({sid2, sid3}, {r["snapshot_id"] for r in cur.rows})
        self.assertEqual(DEFAULT_KEEP_VERSIONS, len(cur.rows))

    def test_prune_snapshot_versions_limits_each_date_independently(self):
        base = datetime(2026, 12, 1, 10, 0, 0)
        rows = []
        for day_offset in (1, 2):
            d = date(2026, 12, day_offset)
            for ver in range(4):
                rows.append({
                    "snapshot_id": f"d{day_offset}_v{ver}",
                    "snapshot_date": d,
                    "content_digest": f"dig_{ver}",
                    "status": "ready",
                    "row_count": 100,
                    "quality_json": "{}",
                    "financial_formula_version": FINANCIAL_FORMULA_VERSION,
                    "payload": b"x",
                    "created_at": base + timedelta(hours=ver),
                    "published_at": base + timedelta(hours=ver),
                })
        cur = _InMemoryScreeningCursor(rows)
        deleted = prune_snapshot_versions(cur, keep_versions=2)
        self.assertEqual(4, deleted)
        remaining = {r["snapshot_id"] for r in cur.rows}
        self.assertEqual({"d1_v3", "d1_v2", "d2_v3", "d2_v2"}, remaining)

    def test_history_row_changed_handles_decimal_and_float_equivalence(self):
        old_row = ("7203", date(2026, 12, 30), Decimal("3312.0000"), Decimal("10.1234"), 1, None)
        same_row = ("7203", date(2026, 12, 30), 3312.0, 10.1234, True, None)
        diff_row = ("7203", date(2026, 12, 30), 3315.0, 10.1234, True, None)
        self.assertFalse(_history_row_changed(old_row, same_row))
        self.assertTrue(_history_row_changed(old_row, diff_row))

    def test_prune_routine_snapshots_protects_legacy_official_splits_full_and_recent(self):
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        old = now - timedelta(days=40)
        recent = now - timedelta(days=3)
        rows = [
            # 保護対象: legacy / official_document / jquants / split_adjusted / 全履歴(row_count>30)
            {"id": "legacy_1", "code": "7203", "source": "legacy", "basis": "unknown", "observed_at": old, "row_count": 500},
            {"id": "doc_1", "code": "", "source": "official_document", "basis": "document", "observed_at": old, "row_count": 0},
            {"id": "jq_1", "code": "7203", "source": "jquants", "basis": "raw_and_adjusted", "observed_at": old, "row_count": 100},
            {"id": "split_1", "code": "7203", "source": "normalization", "basis": "split_adjusted", "observed_at": old, "row_count": 10},
            {"id": "full_1", "code": "7203", "source": "yahoo", "basis": "provider_observation", "observed_at": old, "row_count": 250},
            # 通常日次 yahoo: 最新2件＋直近14日以内は保護、古い3件目以降のみ削除
            {"id": "y_recent", "code": "7203", "source": "yahoo", "basis": "provider_observation", "observed_at": recent, "row_count": 10},
            {"id": "y_keep2", "code": "7203", "source": "yahoo", "basis": "provider_observation", "observed_at": old + timedelta(days=3), "row_count": 10},
            {"id": "y_drop1", "code": "7203", "source": "yahoo", "basis": "provider_observation", "observed_at": old + timedelta(days=1), "row_count": 10},
            {"id": "y_drop2", "code": "7203", "source": "yahoo", "basis": "provider_observation", "observed_at": old, "row_count": 10},
        ]
        cur = _InMemoryPriceSnapshotCursor(rows)
        deleted = prune_routine_snapshots(cur, retention_days=14, keep_per_code=2)
        self.assertEqual(2, deleted)
        remaining_ids = {r["id"] for r in cur.rows}
        self.assertEqual(
            {"legacy_1", "doc_1", "jq_1", "split_1", "full_1", "y_recent", "y_keep2"},
            remaining_ids,
        )

    def test_verify_backup_validates_sha256_and_zlib_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            bdir = Path(tmp)
            fpath = bdir / "screening_snapshots_obsolete.jsonl.gz"
            compressed = zlib.compress(json.dumps([{"code": "7203"}]).encode("utf-8"))
            rec = {
                "snapshot_id": "abc",
                "payload_b64": base64.b64encode(compressed).decode("ascii"),
            }
            with gzip.open(fpath, "wt", encoding="utf-8") as gz:
                gz.write(json.dumps(rec) + "\n")
            sha = hashlib.sha256(fpath.read_bytes()).hexdigest()
            (bdir / "manifest.json").write_text(
                json.dumps({"files": {fpath.name: {"rows": 1, "sha256": sha}}}),
                encoding="utf-8",
            )
            res = maintenance.verify_backup(bdir)
            self.assertTrue(res[fpath.name]["sha256_ok"])
            self.assertEqual(1, res[fpath.name]["zlib_verified"])

            # 改ざん検知
            (bdir / "manifest.json").write_text(
                json.dumps({"files": {fpath.name: {"rows": 1, "sha256": "0" * 64}}}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                maintenance.verify_backup(bdir)

    def test_check_storage_budget_thresholds(self):
        class _AuditCursor:
            def __init__(self, lob_avg_bytes):
                self.lob_avg_bytes = lob_avg_bytes
                self.step = 0

            def execute(self, sql, params=None):
                self._sql = sql

            def fetchall(self):
                return [
                    ("daily_prices", 3000000, 600 * 1024 * 1024, 70 * 1024 * 1024),
                    ("screening_snapshots", 250, 1024 * 1024, 1024 * 1024),
                ]

            def fetchone(self):
                if "SELECT COUNT(*)" in self._sql:
                    return (250,)
                return (self.lob_avg_bytes, 200)

        ok_res = maintenance.check_storage_budget(_AuditCursor(1000 * 1024))
        self.assertEqual("ok", ok_res["status"])
        crit_res = maintenance.check_storage_budget(_AuditCursor(15 * 1024 * 1024))
        self.assertEqual("critical", crit_res["status"])


if __name__ == "__main__":
    unittest.main()
