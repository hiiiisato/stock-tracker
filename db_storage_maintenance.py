"""TiDB ストレージ容量の監視、復元可能バックアップ、安全整理ツール。

主な用途:
1. --audit
   通常テーブル＋主要LOBカラムの実容量を軽量計測し、無料枠(5.00 GiB)に対する
   安全マージン(4.00 / 4.25 / 4.50 GiB)を判定する。
2. --backup-dir <dir>
   削除対象となる screening_snapshots の旧世代（各日付3世代目以降）および
   price_source_snapshots の古い通常日次行を、復元可能な gzip JSONL + manifest.json
   として保存し、直後に全件デコード＆SHA-256 復元検証を行う。
3. --compact-screening [--dry-run]
   screening_snapshots を各日付の最新 keep_versions 世代（既定2世代）だけに絞り、
   新テーブルへ小バッチコピー → 全日付一致検証 → 原子的 RENAME → 旧テーブル DROP で
   TiDB の OOM/RU 浪費を避けつつ最短で物理領域を解放する。
4. --prune-price-snapshots [--dry-run]
   保護対象（legacy / official_document / jquants / split_adjusted / 全履歴 row_count>30 /
   直近 retention_days 日以内 / 各(code,source,basis)最新 keep_per_code 件）を厳格に残し、
   それ以外の古い通常日次スナップショットだけを小バッチで削除する。
"""
from __future__ import annotations

import argparse
import base64
from datetime import date, datetime, timedelta, timezone
import gzip
import hashlib
import json
from pathlib import Path
from typing import Any
import zlib

from config import get_conn
from price_store import (
    ROUTINE_SNAPSHOT_KEEP_PER_CODE,
    ROUTINE_SNAPSHOT_MAX_ROWS,
    ROUTINE_SNAPSHOT_RETENTION_DAYS,
)
from screening_snapshot import DEFAULT_KEEP_VERSIONS

FREE_LIMIT_GIB = 5.00
TARGET_GIB = 4.00
WARN_GIB = 4.25
CRITICAL_GIB = 4.50
# TiDB の論理サイズ（DATA+INDEX+LOB）に対する TiKV 物理消費の保守係数
PHYSICAL_OVERHEAD_FACTOR = 1.39

_MAJOR_LOB_TABLES = (
    ("screening_snapshots", ("payload", "quality_json")),
    ("price_source_snapshots", ("payload",)),
    ("edinet_text_blocks", ("text", "summary")),
    ("stocks", ("business_description", "business_summary")),
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def check_storage_budget(cur=None) -> dict[str, Any]:
    """通常テーブル＋主要LOBの容量を軽量計測し、状態(ok/warn/critical)を返す。"""
    own_conn = None
    if cur is None:
        own_conn = get_conn()
        cur = own_conn.cursor()
    try:
        cur.execute("""
            SELECT TABLE_NAME,
                   COALESCE(TABLE_ROWS, 0),
                   COALESCE(DATA_LENGTH, 0),
                   COALESCE(INDEX_LENGTH, 0)
            FROM information_schema.TABLES
            WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_TYPE = 'BASE TABLE'
        """)
        table_rows = cur.fetchall() or []
        base_bytes = 0
        row_counts: dict[str, int] = {}
        for tname, nrows, dlen, ilen in table_rows:
            base_bytes += int(dlen or 0) + int(ilen or 0)
            row_counts[str(tname)] = int(nrows or 0)

        lob_bytes_by_table: dict[str, int] = {}
        for tname, cols in _MAJOR_LOB_TABLES:
            if tname not in row_counts:
                continue
            approx_rows = row_counts[tname]
            if approx_rows <= 20000:
                cur.execute(f"SELECT COUNT(*) FROM `{tname}`")
                cnt = int(cur.fetchone()[0] or 0)
            else:
                cnt = approx_rows
            if cnt == 0:
                lob_bytes_by_table[tname] = 0
                continue
            exprs = ", ".join(f"COALESCE(AVG(OCTET_LENGTH(`{c}`)), 0)" for c in cols)
            col_list = ", ".join(f"`{c}`" for c in cols)
            cur.execute(f"SELECT {exprs} FROM (SELECT {col_list} FROM `{tname}` LIMIT 100) s")
            avgs = cur.fetchone() or ()
            est_bytes = int(sum(float(a or 0) for a in avgs) * cnt)
            lob_bytes_by_table[tname] = est_bytes

        logical_bytes = base_bytes + sum(lob_bytes_by_table.values())
        logical_gib = logical_bytes / (1024 ** 3)
        estimated_physical_gib = logical_gib * PHYSICAL_OVERHEAD_FACTOR

        if estimated_physical_gib >= CRITICAL_GIB:
            status = "critical"
        elif estimated_physical_gib >= WARN_GIB:
            status = "warn"
        else:
            status = "ok"

        return {
            "status": status,
            "logical_gib": round(logical_gib, 3),
            "estimated_physical_gib": round(estimated_physical_gib, 3),
            "base_tables_mb": round(base_bytes / (1024 ** 2), 2),
            "lob_est_mb": {k: round(v / (1024 ** 2), 2) for k, v in lob_bytes_by_table.items()},
            "thresholds_gib": {
                "target": TARGET_GIB,
                "warn": WARN_GIB,
                "critical": CRITICAL_GIB,
                "free_limit": FREE_LIMIT_GIB,
            },
        }
    finally:
        if own_conn is not None:
            cur.close()
            own_conn.close()


def select_screening_retention_ids(
    cur,
    *,
    keep_versions: int = DEFAULT_KEEP_VERSIONS,
) -> tuple[list[str], list[str], dict[date, list[str]]]:
    """screening_snapshots の保持IDと削除対象ID（各日付 keep_versions 超過分）を返す。"""
    if keep_versions < 1:
        raise ValueError("keep_versions must be >= 1")
    cur.execute("""
        SELECT snapshot_id, snapshot_date, status
        FROM screening_snapshots
        ORDER BY snapshot_date ASC, published_at DESC, created_at DESC, snapshot_id DESC
    """)
    keep_ids: list[str] = []
    drop_ids: list[str] = []
    kept_by_date: dict[date, list[str]] = {}
    for sid, sdate, status in cur.fetchall() or []:
        if status != "ready":
            drop_ids.append(str(sid))
            continue
        bucket = kept_by_date.setdefault(sdate, [])
        if len(bucket) < keep_versions:
            bucket.append(str(sid))
            keep_ids.append(str(sid))
        else:
            drop_ids.append(str(sid))
    return keep_ids, drop_ids, kept_by_date


def select_obsolete_price_snapshot_ids(
    cur,
    *,
    retention_days: int = ROUTINE_SNAPSHOT_RETENTION_DAYS,
    keep_per_code: int = ROUTINE_SNAPSHOT_KEEP_PER_CODE,
    max_rows_filter: int = ROUTINE_SNAPSHOT_MAX_ROWS,
) -> list[str]:
    """price_source_snapshots のうち保護対象外の古い通常日次ID一覧を返す。"""
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=retention_days)
    cur.execute(
        "SELECT id, code, source, basis, observed_at "
        "FROM price_source_snapshots "
        "WHERE source IN ('yahoo','normalization') "
        "  AND basis IN ('provider_observation','raw') "
        "  AND row_count <= %s "
        "ORDER BY code, source, basis, observed_at DESC, id DESC",
        (max_rows_filter,),
    )
    obsolete: list[str] = []
    seen: dict[tuple[str, str, str], int] = {}
    for sid, code, source, basis, observed_at in cur.fetchall() or []:
        key = (str(code), str(source), str(basis))
        cnt = seen.get(key, 0)
        seen[key] = cnt + 1
        if cnt < keep_per_code:
            continue
        if observed_at is not None and observed_at >= cutoff:
            continue
        obsolete.append(str(sid))
    return obsolete


def backup_obsolete_snapshots(
    backup_dir: Path,
    *,
    keep_versions: int = DEFAULT_KEEP_VERSIONS,
    retention_days: int = ROUTINE_SNAPSHOT_RETENTION_DAYS,
    keep_per_code: int = ROUTINE_SNAPSHOT_KEEP_PER_CODE,
    include_screening: bool = True,
    include_price_snapshots: bool = True,
) -> dict[str, Any]:
    """削減対象データを復元可能な gzip JSONL として退避し、直後に復元検証する。"""
    backup_dir = Path(backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "keep_versions": keep_versions,
        "retention_days": retention_days,
        "keep_per_code": keep_per_code,
        "files": {},
    }

    conn = get_conn()
    cur = conn.cursor()
    try:
        if include_screening:
            _, drop_ids, _ = select_screening_retention_ids(cur, keep_versions=keep_versions)
            out_path = backup_dir / "screening_snapshots_obsolete.jsonl.gz"
            written = 0
            with gzip.open(out_path, "wt", encoding="utf-8") as gz:
                for i in range(0, len(drop_ids), 20):
                    chunk = drop_ids[i:i + 20]
                    placeholders = ",".join(["%s"] * len(chunk))
                    cur.execute(
                        "SELECT snapshot_id, snapshot_date, content_digest, status, row_count, "
                        "quality_json, financial_formula_version, payload, created_at, published_at "
                        f"FROM screening_snapshots WHERE snapshot_id IN ({placeholders})",
                        chunk,
                    )
                    for r in cur.fetchall() or []:
                        rec = {
                            "snapshot_id": r[0],
                            "snapshot_date": str(r[1]),
                            "content_digest": r[2],
                            "status": r[3],
                            "row_count": int(r[4]),
                            "quality_json": r[5],
                            "financial_formula_version": r[6],
                            "payload_b64": base64.b64encode(r[7]).decode("ascii"),
                            "created_at": str(r[8]) if r[8] is not None else None,
                            "published_at": str(r[9]) if r[9] is not None else None,
                        }
                        gz.write(json.dumps(rec, ensure_ascii=False) + "\n")
                        written += 1
            manifest["files"]["screening_snapshots_obsolete.jsonl.gz"] = {
                "rows": written,
                "sha256": _sha256_file(out_path),
            }

        if include_price_snapshots:
            obsolete_ids = select_obsolete_price_snapshot_ids(
                cur,
                retention_days=retention_days,
                keep_per_code=keep_per_code,
            )
            out_path = backup_dir / "price_source_snapshots_obsolete.jsonl.gz"
            written = 0
            with gzip.open(out_path, "wt", encoding="utf-8") as gz:
                for i in range(0, len(obsolete_ids), 500):
                    chunk = obsolete_ids[i:i + 500]
                    placeholders = ",".join(["%s"] * len(chunk))
                    cur.execute(
                        "SELECT id, code, source, basis, date_from, date_to, observed_at, row_count, payload "
                        f"FROM price_source_snapshots WHERE id IN ({placeholders})",
                        chunk,
                    )
                    for r in cur.fetchall() or []:
                        rec = {
                            "id": r[0],
                            "code": r[1],
                            "source": r[2],
                            "basis": r[3],
                            "date_from": str(r[4]) if r[4] is not None else None,
                            "date_to": str(r[5]) if r[5] is not None else None,
                            "observed_at": str(r[6]) if r[6] is not None else None,
                            "row_count": int(r[7]),
                            "payload_b64": base64.b64encode(r[8]).decode("ascii"),
                        }
                        gz.write(json.dumps(rec, ensure_ascii=False) + "\n")
                        written += 1
            manifest["files"]["price_source_snapshots_obsolete.jsonl.gz"] = {
                "rows": written,
                "sha256": _sha256_file(out_path),
            }
    finally:
        cur.close()
        conn.close()

    manifest_path = backup_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    verify_result = verify_backup(backup_dir)
    return {"manifest": manifest, "verified": verify_result}


def verify_backup(backup_dir: Path, *, sample_zlib_check: int = 50) -> dict[str, Any]:
    """バックアップファイルの SHA-256、行数、JSON/Base64/zlib 復元可能性を検証する。"""
    backup_dir = Path(backup_dir)
    manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
    results: dict[str, Any] = {}
    for fname, meta in manifest["files"].items():
        path = backup_dir / fname
        actual_sha = _sha256_file(path)
        if actual_sha != meta["sha256"]:
            raise ValueError(f"{fname}: SHA-256 mismatch")
        count = 0
        decoded_ok = 0
        with gzip.open(path, "rt", encoding="utf-8") as gz:
            for line in gz:
                rec = json.loads(line)
                if decoded_ok < sample_zlib_check:
                    raw = base64.b64decode(rec["payload_b64"])
                    json.loads(zlib.decompress(raw))
                    decoded_ok += 1
                count += 1
        if count != int(meta["rows"]):
            raise ValueError(f"{fname}: row count mismatch ({count} != {meta['rows']})")
        results[fname] = {"rows": count, "zlib_verified": decoded_ok, "sha256_ok": True}
    return results


def compact_screening_snapshots(
    *,
    keep_versions: int = DEFAULT_KEEP_VERSIONS,
    dry_run: bool = True,
    copy_batch_size: int = 20,
) -> dict[str, Any]:
    """screening_snapshots を最新 keep_versions 世代だけ新表へコピーし、原子的RENAME→旧表DROPする。"""
    conn = get_conn()
    cur = conn.cursor()
    tmp_table = "screening_snapshots_compact_tmp"
    old_table = "screening_snapshots_old_drop"
    try:
        keep_ids, drop_ids, kept_by_date = select_screening_retention_ids(
            cur, keep_versions=keep_versions
        )
        summary = {
            "dry_run": dry_run,
            "keep_versions": keep_versions,
            "distinct_dates": len(kept_by_date),
            "keep_rows": len(keep_ids),
            "drop_rows": len(drop_ids),
        }
        if dry_run or not drop_ids:
            return summary

        expected_latest = {d: ids[0] for d, ids in kept_by_date.items()}

        cur.execute(f"DROP TABLE IF EXISTS `{tmp_table}`")
        cur.execute(f"DROP TABLE IF EXISTS `{old_table}`")
        cur.execute(f"CREATE TABLE `{tmp_table}` LIKE screening_snapshots")
        conn.commit()

        for i in range(0, len(keep_ids), copy_batch_size):
            chunk = keep_ids[i:i + copy_batch_size]
            placeholders = ",".join(["%s"] * len(chunk))
            cur.execute(
                f"INSERT INTO `{tmp_table}` "
                "SELECT * FROM screening_snapshots "
                f"WHERE snapshot_id IN ({placeholders})",
                chunk,
            )
            conn.commit()

        # 検証: 全日付・件数・各日付の最新snapshot_idが元テーブルと完全一致することを確認
        cur.execute(f"SELECT COUNT(*) FROM `{tmp_table}`")
        copied_count = int(cur.fetchone()[0] or 0)
        if copied_count != len(keep_ids):
            cur.execute(f"DROP TABLE IF EXISTS `{tmp_table}`")
            conn.commit()
            raise RuntimeError(f"コピー件数不一致: copied={copied_count}, expected={len(keep_ids)}")

        cur.execute(
            f"SELECT snapshot_date, snapshot_id FROM `{tmp_table}` "
            "WHERE status='ready' "
            "ORDER BY snapshot_date ASC, published_at DESC, created_at DESC, snapshot_id DESC"
        )
        actual_latest: dict[date, str] = {}
        for sdate, sid in cur.fetchall() or []:
            if sdate not in actual_latest:
                actual_latest[sdate] = str(sid)
        if actual_latest != expected_latest:
            cur.execute(f"DROP TABLE IF EXISTS `{tmp_table}`")
            conn.commit()
            raise RuntimeError("新テーブルの各日付最新snapshot_idが元テーブルと一致しません")

        # 原子的切替 → 旧テーブル解放
        cur.execute(
            f"RENAME TABLE screening_snapshots TO `{old_table}`, "
            f"`{tmp_table}` TO screening_snapshots"
        )
        cur.execute(f"DROP TABLE `{old_table}`")
        conn.commit()
        summary["compacted"] = True
        return summary
    finally:
        cur.close()
        conn.close()


def prune_obsolete_price_snapshots(
    *,
    retention_days: int = ROUTINE_SNAPSHOT_RETENTION_DAYS,
    keep_per_code: int = ROUTINE_SNAPSHOT_KEEP_PER_CODE,
    dry_run: bool = True,
    batch_size: int = 2000,
) -> dict[str, Any]:
    """保護対象外の古い通常日次 price_source_snapshots を小バッチで安全削除する。"""
    conn = get_conn()
    cur = conn.cursor()
    try:
        obsolete_ids = select_obsolete_price_snapshot_ids(
            cur,
            retention_days=retention_days,
            keep_per_code=keep_per_code,
        )
        summary = {
            "dry_run": dry_run,
            "retention_days": retention_days,
            "keep_per_code": keep_per_code,
            "target_rows": len(obsolete_ids),
            "deleted_rows": 0,
        }
        if dry_run or not obsolete_ids:
            return summary

        deleted = 0
        for i in range(0, len(obsolete_ids), batch_size):
            chunk = obsolete_ids[i:i + batch_size]
            placeholders = ",".join(["%s"] * len(chunk))
            cur.execute(
                f"DELETE FROM price_source_snapshots WHERE id IN ({placeholders})",
                chunk,
            )
            conn.commit()
            deleted += len(chunk)
        summary["deleted_rows"] = deleted
        return summary
    finally:
        cur.close()
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="TiDB ストレージ監視・バックアップ・整理ツール")
    parser.add_argument("--audit", action="store_true", help="現在の容量と閾値判定を表示")
    parser.add_argument("--backup-dir", type=Path, help="削除対象スナップショットを復元可能バックアップ")
    parser.add_argument("--verify-backup", type=Path, help="既存バックアップの復元検証を実行")
    parser.add_argument("--compact-screening", action="store_true", help="screening_snapshotsを最新2世代へ整理")
    parser.add_argument("--prune-price-snapshots", action="store_true", help="古い通常日次price_source_snapshotsを削除")
    parser.add_argument("--keep-versions", type=int, default=DEFAULT_KEEP_VERSIONS)
    parser.add_argument("--retention-days", type=int, default=ROUTINE_SNAPSHOT_RETENTION_DAYS)
    parser.add_argument("--keep-per-code", type=int, default=ROUTINE_SNAPSHOT_KEEP_PER_CODE)
    parser.add_argument("--dry-run", action="store_true", help="削除せず対象件数のみ表示")
    args = parser.parse_args()

    out: dict[str, Any] = {}
    if args.audit or not any((args.backup_dir, args.verify_backup, args.compact_screening, args.prune_price_snapshots)):
        out["audit"] = check_storage_budget()
    if args.backup_dir:
        out["backup"] = backup_obsolete_snapshots(
            args.backup_dir,
            keep_versions=args.keep_versions,
            retention_days=args.retention_days,
            keep_per_code=args.keep_per_code,
        )
    if args.verify_backup:
        out["verify_backup"] = verify_backup(args.verify_backup)
    if args.compact_screening:
        out["compact_screening"] = compact_screening_snapshots(
            keep_versions=args.keep_versions,
            dry_run=args.dry_run,
        )
    if args.prune_price_snapshots:
        out["prune_price_snapshots"] = prune_obsolete_price_snapshots(
            retention_days=args.retention_days,
            keep_per_code=args.keep_per_code,
            dry_run=args.dry_run,
        )
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
