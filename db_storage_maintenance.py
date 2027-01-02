"""TiDB ストレージ容量・RU 監視、全件検証付き復元可能バックアップ、安全整理ツール。

安全契約:
1. バックアップ保存先は Git 管理外の専用領域とし、既存バックアップを上書きしない。
2. verify_backup() は先頭サンプリングを行わず、全件の SHA-256、Base64/zlib/JSON デコード、
   payload_sha256・content_digest 照合、削除対象 ID 集合との完全一致、
   さらに隔離環境（一時 SQLite DB）への全件復元試験を実行する。
3. 検証済みバックアップが存在しない場合、削除・コンパクション処理は実行できない。
   削除対象は検証済みバックアップに含まれる ID のみに厳格限定する。
4. screening_snapshots の切替中は名前付きロックと更新検知で同時更新を防ぎ、
   切替後の機能検証が完了するまで旧テーブルは archive テーブルとして保持する（自動 DROP しない）。
5. 容量監視は DB 論理サイズ・固定係数推計値・TiDB 管理画面実測値を明確に区別し、
   月間 RU 消費予測と超過防止（非必須処理の自動停止・本人承認要求）を提供する。
"""
from __future__ import annotations

import argparse
import base64
import calendar
from datetime import date, datetime, timedelta, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Any
import zlib

from config import get_conn
from price_store import (
    ROUTINE_SNAPSHOT_DEFAULT_MAX_DELETE,
    ROUTINE_SNAPSHOT_DEFAULT_READ_LIMIT,
    ROUTINE_SNAPSHOT_KEEP_PER_CODE,
    ROUTINE_SNAPSHOT_RETENTION_DAYS,
    classify_price_snapshot_protection,
    prune_routine_snapshots,
)
from screening_snapshot import DEFAULT_KEEP_VERSIONS

FREE_LIMIT_GIB = 5.00
TARGET_GIB = 4.00
WARN_GIB = 4.25
CRITICAL_GIB = 4.50
# DB論理サイズからTiKV物理サイズを概算する参考係数（実測値とは明確に区別する）
PHYSICAL_OVERHEAD_FACTOR = 1.39

FREE_RU_LIMIT = 50_000_000
WARN_RU_PROJECTED = 40_000_000
CRITICAL_RU_PROJECTED = 45_000_000

ARCHIVE_TABLE_PREFIX = "screening_snapshots_archive_"
COMPACT_LOCK_NAME = "screening_snapshots_compact"

_MAJOR_LOB_TABLES = (
    ("screening_snapshots", ("payload", "quality_json")),
    ("price_source_snapshots", ("payload",)),
    ("edinet_text_blocks", ("text", "summary")),
    ("stocks", ("business_description", "business_summary")),
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _ids_sha256(ids: list[str]) -> str:
    normalized = "\n".join(sorted(str(x) for x in ids)).encode("utf-8")
    return hashlib.sha256(normalized).hexdigest()


def _is_inside_git_repo(path: Path) -> bool:
    cur = path.resolve()
    for parent in (cur, *cur.parents):
        if (parent / ".git").exists():
            return True
    return False


def _ensure_safe_new_backup_dir(backup_dir: Path, *, allow_git_repo: bool = False) -> Path:
    backup_dir = Path(backup_dir)
    if not allow_git_repo and _is_inside_git_repo(backup_dir):
        raise ValueError(
            f"バックアップ保存先は Git 管理外の専用領域を指定してください: {backup_dir}"
        )
    if backup_dir.exists() and any(backup_dir.iterdir()):
        raise FileExistsError(
            f"既存バックアップの上書きを防止するため中止しました（空でないディレクトリ）: {backup_dir}"
        )
    backup_dir.mkdir(parents=True, exist_ok=True)
    return backup_dir


def _read_console_actual_gib(cur) -> float | None:
    env_val = os.environ.get("TIDB_CONSOLE_ACTUAL_GIB", "").strip()
    if env_val:
        try:
            return float(env_val)
        except ValueError:
            pass
    try:
        cur.execute("SELECT value FROM price_sync_state WHERE name=%s", ("tidb_console_actual_gib",))
        row = cur.fetchone()
        if row and row[0] is not None:
            return float(row[0])
    except Exception:
        pass
    return None


def _read_monthly_ru_state(cur) -> tuple[int | None, int | None]:
    env_ru = os.environ.get("TIDB_MONTHLY_RU_USED", "").strip()
    env_day = os.environ.get("TIDB_MONTHLY_RU_DAY", "").strip()
    if env_ru:
        try:
            return int(env_ru), (int(env_day) if env_day else None)
        except ValueError:
            pass
    try:
        cur.execute(
            "SELECT name, value FROM price_sync_state WHERE name IN (%s, %s)",
            ("tidb_monthly_ru_used", "tidb_monthly_ru_day"),
        )
        vals = dict(cur.fetchall() or [])
        if vals.get("tidb_monthly_ru_used") is not None:
            return (
                int(vals["tidb_monthly_ru_used"]),
                int(vals["tidb_monthly_ru_day"]) if vals.get("tidb_monthly_ru_day") else None,
            )
    except Exception:
        pass
    return None, None


def evaluate_ru_budget(
    ru_used: int | None,
    *,
    day_of_month: int | None = None,
    days_in_month: int | None = None,
) -> dict[str, Any]:
    """月間 RU 消費量から月末予測を算出し、超過防止ステータスを返す。"""
    now_utc = datetime.now(timezone.utc)
    if day_of_month is None:
        day_of_month = now_utc.day
    if days_in_month is None:
        days_in_month = calendar.monthrange(now_utc.year, now_utc.month)[1]
    if ru_used is None:
        return {
            "status": "unknown",
            "ru_used": None,
            "projected_monthly_ru": None,
            "free_limit_ru": FREE_RU_LIMIT,
            "allow_non_essential": True,
            "note": "TiDB管理画面の月間RU実績が未連携のため予測不可",
        }
    elapsed = max(1, int(day_of_month))
    projected = int(round((int(ru_used) / elapsed) * int(days_in_month)))
    if int(ru_used) >= CRITICAL_RU_PROJECTED or projected >= CRITICAL_RU_PROJECTED:
        status = "critical"
    elif int(ru_used) >= WARN_RU_PROJECTED or projected >= WARN_RU_PROJECTED:
        status = "warn"
    else:
        status = "ok"
    return {
        "status": status,
        "ru_used": int(ru_used),
        "day_of_month": elapsed,
        "days_in_month": int(days_in_month),
        "projected_monthly_ru": projected,
        "free_limit_ru": FREE_RU_LIMIT,
        "warn_threshold_ru": WARN_RU_PROJECTED,
        "critical_threshold_ru": CRITICAL_RU_PROJECTED,
        "allow_non_essential": status != "critical",
    }


def evaluate_free_tier_guard(
    storage: dict[str, Any],
    ru_budget: dict[str, Any],
) -> dict[str, Any]:
    """ストレージと月間RUの双方を統合判定し、非必須処理の停止・本人承認要否を返す。"""
    storage_critical = storage.get("status") == "critical"
    ru_critical = ru_budget.get("status") == "critical"
    storage_warn = storage.get("status") == "warn"
    ru_warn = ru_budget.get("status") == "warn"
    if storage_critical or ru_critical:
        level = "critical"
    elif storage_warn or ru_warn:
        level = "warn"
    else:
        level = "ok"
    return {
        "level": level,
        "allow_non_essential": level != "critical",
        "requires_owner_approval": level == "critical",
        "reasons": [
            r for r, cond in (
                ("storage_critical", storage_critical),
                ("ru_critical", ru_critical),
                ("storage_warn", storage_warn),
                ("ru_warn", ru_warn),
            ) if cond
        ],
    }


def check_storage_budget(cur=None) -> dict[str, Any]:
    """通常テーブル＋主要LOBの論理容量・参考推計・管理画面実測値・RU予測を返す。"""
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
            # サーバー側で OCTET_LENGTH の平均値のみ集計して返すため、外部転送(Egress)は数百バイト未満
            cur.execute(f"SELECT {exprs} FROM (SELECT {col_list} FROM `{tname}` LIMIT 20) s")
            avgs = cur.fetchone() or ()
            est_bytes = int(sum(float(a or 0) for a in avgs) * cnt)
            lob_bytes_by_table[tname] = est_bytes

        logical_bytes = base_bytes + sum(lob_bytes_by_table.values())
        logical_gib = logical_bytes / (1024 ** 3)
        estimated_physical_gib = logical_gib * PHYSICAL_OVERHEAD_FACTOR
        console_actual_gib = _read_console_actual_gib(cur)

        # 管理画面の実測値がある場合はそれを正とし、無い場合のみ参考推計値で判定する
        judged_gib = console_actual_gib if console_actual_gib is not None else estimated_physical_gib
        judged_source = "tidb_console_actual" if console_actual_gib is not None else "estimate_1.39x"

        if judged_gib >= CRITICAL_GIB:
            status = "critical"
        elif judged_gib >= WARN_GIB:
            status = "warn"
        else:
            status = "ok"

        ru_used, ru_day = _read_monthly_ru_state(cur)
        ru_budget = evaluate_ru_budget(ru_used, day_of_month=ru_day)

        storage_summary = {
            "status": status,
            "logical_gib": round(logical_gib, 3),
            "estimated_physical_gib": round(estimated_physical_gib, 3),
            "estimated_physical_is_estimate": True,
            "console_actual_gib": round(console_actual_gib, 3) if console_actual_gib is not None else None,
            "judged_gib": round(judged_gib, 3),
            "judged_source": judged_source,
            "base_tables_mb": round(base_bytes / (1024 ** 2), 2),
            "lob_est_mb": {k: round(v / (1024 ** 2), 2) for k, v in lob_bytes_by_table.items()},
            "thresholds_gib": {
                "target": TARGET_GIB,
                "warn": WARN_GIB,
                "critical": CRITICAL_GIB,
                "free_limit": FREE_LIMIT_GIB,
            },
            "ru_budget": ru_budget,
        }
        storage_summary["guard"] = evaluate_free_tier_guard(storage_summary, ru_budget)
        return storage_summary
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
    read_limit: int = ROUTINE_SNAPSHOT_DEFAULT_READ_LIMIT,
) -> list[str]:
    """読み取り上限付きで、保護判定を通過した古い通常日次 price_source_snapshots ID一覧を返す。"""
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=retention_days)
    cur.execute(
        "SELECT id, code, source, basis, date_from, date_to, observed_at, payload "
        "FROM price_source_snapshots "
        "WHERE source IN ('yahoo','normalization') "
        "  AND basis IN ('provider_observation','raw') "
        "  AND observed_at < %s "
        "ORDER BY observed_at ASC, id ASC "
        "LIMIT %s",
        (cutoff, int(read_limit)),
    )
    candidates = cur.fetchall() or []
    if not candidates:
        return []

    candidate_codes = sorted({str(r[1]) for r in candidates})
    latest_keep_ids: set[str] = set()
    protected_codes: set[str] = set()
    referenced_ids: set[str] = set()

    for i in range(0, len(candidate_codes), 200):
        c_chunk = candidate_codes[i:i + 200]
        ph = ",".join(["%s"] * len(c_chunk))
        try:
            cur.execute(
                f"SELECT code FROM price_adjustment_state WHERE code IN ({ph}) AND status <> 'published'",
                c_chunk,
            )
            protected_codes.update(str(r[0]) for r in (cur.fetchall() or []))
        except Exception:
            protected_codes.update(c_chunk)

        for src, bas in (("yahoo", "provider_observation"), ("normalization", "raw")):
            for c_one in c_chunk:
                cur.execute(
                    "SELECT id, payload FROM price_source_snapshots "
                    "WHERE code=%s AND source=%s AND basis=%s "
                    "ORDER BY observed_at DESC, id DESC LIMIT %s",
                    (c_one, src, bas, int(keep_per_code)),
                )
                for keep_id, keep_payload in cur.fetchall() or []:
                    latest_keep_ids.add(str(keep_id))
                    if src == "normalization" and keep_payload:
                        try:
                            meta = json.loads(zlib.decompress(keep_payload))
                            if isinstance(meta, dict) and meta.get("original_id"):
                                referenced_ids.add(str(meta["original_id"]))
                        except Exception:
                            pass

    obsolete: list[str] = []
    for sid, r_code, r_source, r_basis, d_from, d_to, _obs, payload in candidates:
        sid_str = str(sid)
        if sid_str in latest_keep_ids:
            continue
        is_protected, _ = classify_price_snapshot_protection(
            source=str(r_source),
            basis=str(r_basis),
            date_from=d_from,
            date_to=d_to,
            payload=payload,
            referenced_ids=referenced_ids,
            snapshot_id=sid_str,
            protected_codes=protected_codes,
            code=str(r_code),
        )
        if not is_protected:
            obsolete.append(sid_str)
    return obsolete


def backup_obsolete_snapshots(
    backup_dir: Path,
    *,
    keep_versions: int = DEFAULT_KEEP_VERSIONS,
    retention_days: int = ROUTINE_SNAPSHOT_RETENTION_DAYS,
    keep_per_code: int = ROUTINE_SNAPSHOT_KEEP_PER_CODE,
    price_read_limit: int = ROUTINE_SNAPSHOT_DEFAULT_READ_LIMIT,
    include_screening: bool = True,
    include_price_snapshots: bool = True,
    allow_git_repo: bool = False,
) -> dict[str, Any]:
    """削減対象データを復元可能な gzip JSONL として新規ディレクトリへ退避し、全件復元検証する。"""
    backup_dir = _ensure_safe_new_backup_dir(backup_dir, allow_git_repo=allow_git_repo)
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
            ids_path = backup_dir / "screening_snapshots_obsolete_ids.txt"
            written_ids: list[str] = []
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
                        raw_payload = bytes(r[7])
                        rec = {
                            "snapshot_id": str(r[0]),
                            "snapshot_date": str(r[1]),
                            "content_digest": str(r[2]),
                            "status": str(r[3]),
                            "row_count": int(r[4]),
                            "quality_json": r[5],
                            "financial_formula_version": r[6],
                            "payload_sha256": _sha256_bytes(raw_payload),
                            "payload_b64": base64.b64encode(raw_payload).decode("ascii"),
                            "created_at": str(r[8]) if r[8] is not None else None,
                            "published_at": str(r[9]) if r[9] is not None else None,
                        }
                        gz.write(json.dumps(rec, ensure_ascii=False) + "\n")
                        written_ids.append(str(r[0]))
            ids_path.write_text("\n".join(sorted(written_ids)) + ("\n" if written_ids else ""), encoding="utf-8")
            manifest["files"]["screening_snapshots_obsolete.jsonl.gz"] = {
                "table": "screening_snapshots",
                "id_field": "snapshot_id",
                "rows": len(written_ids),
                "sha256": _sha256_file(out_path),
                "ids_file": ids_path.name,
                "ids_file_sha256": _sha256_file(ids_path),
                "ids_sha256": _ids_sha256(written_ids),
            }

        if include_price_snapshots:
            obsolete_ids = select_obsolete_price_snapshot_ids(
                cur,
                retention_days=retention_days,
                keep_per_code=keep_per_code,
                read_limit=price_read_limit,
            )
            out_path = backup_dir / "price_source_snapshots_obsolete.jsonl.gz"
            ids_path = backup_dir / "price_source_snapshots_obsolete_ids.txt"
            written_ids = []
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
                        raw_payload = bytes(r[8])
                        rec = {
                            "id": str(r[0]),
                            "code": str(r[1]),
                            "source": str(r[2]),
                            "basis": str(r[3]),
                            "date_from": str(r[4]) if r[4] is not None else None,
                            "date_to": str(r[5]) if r[5] is not None else None,
                            "observed_at": str(r[6]) if r[6] is not None else None,
                            "row_count": int(r[7]),
                            "payload_sha256": _sha256_bytes(raw_payload),
                            "payload_b64": base64.b64encode(raw_payload).decode("ascii"),
                        }
                        gz.write(json.dumps(rec, ensure_ascii=False) + "\n")
                        written_ids.append(str(r[0]))
            ids_path.write_text("\n".join(sorted(written_ids)) + ("\n" if written_ids else ""), encoding="utf-8")
            manifest["files"]["price_source_snapshots_obsolete.jsonl.gz"] = {
                "table": "price_source_snapshots",
                "id_field": "id",
                "rows": len(written_ids),
                "sha256": _sha256_file(out_path),
                "ids_file": ids_path.name,
                "ids_file_sha256": _sha256_file(ids_path),
                "ids_sha256": _ids_sha256(written_ids),
            }
    finally:
        cur.close()
        conn.close()

    manifest_path = backup_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    verify_result = verify_backup(backup_dir)
    return {"manifest": manifest, "verified": verify_result}


def verify_backup(backup_dir: Path) -> dict[str, Any]:
    """全件デコード・内容ハッシュ照合・ID完全一致・隔離SQLite環境への全件復元試験を実行する。"""
    backup_dir = Path(backup_dir)
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"manifest.json が見つかりません: {backup_dir}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    results: dict[str, Any] = {}

    with tempfile.TemporaryDirectory() as iso_tmp:
        iso_db = sqlite3.connect(str(Path(iso_tmp) / "isolated_restore.sqlite"))
        try:
            iso_db.execute("""
                CREATE TABLE screening_snapshots (
                    snapshot_id TEXT PRIMARY KEY,
                    snapshot_date TEXT NOT NULL,
                    content_digest TEXT NOT NULL,
                    payload BLOB NOT NULL,
                    payload_sha256 TEXT NOT NULL
                )
            """)
            iso_db.execute("""
                CREATE TABLE price_source_snapshots (
                    id TEXT PRIMARY KEY,
                    code TEXT NOT NULL,
                    source TEXT NOT NULL,
                    basis TEXT NOT NULL,
                    payload BLOB NOT NULL,
                    payload_sha256 TEXT NOT NULL
                )
            """)

            for fname, meta in manifest["files"].items():
                path = backup_dir / fname
                if not path.exists():
                    raise FileNotFoundError(f"バックアップファイルが欠落しています: {path}")
                actual_sha = _sha256_file(path)
                if actual_sha != meta["sha256"]:
                    raise ValueError(f"{fname}: ファイルSHA-256不一致")

                ids_path = backup_dir / meta["ids_file"]
                if not ids_path.exists():
                    raise FileNotFoundError(f"ID一覧ファイルが欠落しています: {ids_path}")
                if _sha256_file(ids_path) != meta["ids_file_sha256"]:
                    raise ValueError(f"{fname}: ID一覧ファイルのSHA-256不一致")
                expected_ids = [
                    line.strip()
                    for line in ids_path.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                if _ids_sha256(expected_ids) != meta["ids_sha256"]:
                    raise ValueError(f"{fname}: ids_sha256不一致")
                if len(expected_ids) != len(set(expected_ids)):
                    raise ValueError(f"{fname}: ID一覧に重複があります")

                table = meta["table"]
                id_field = meta["id_field"]
                seen_ids: list[str] = []
                expected_hashes: dict[str, str] = {}

                with gzip.open(path, "rt", encoding="utf-8") as gz:
                    for line_no, line in enumerate(gz, start=1):
                        rec = json.loads(line)
                        rid = str(rec[id_field])
                        raw = base64.b64decode(rec["payload_b64"])
                        actual_payload_sha = _sha256_bytes(raw)
                        if actual_payload_sha != rec.get("payload_sha256"):
                            raise ValueError(f"{fname}:{line_no}: payload_sha256不一致 (id={rid})")

                        # 全件 zlib 解凍＋JSON パース検証（サンプリング禁止）
                        decompressed = zlib.decompress(raw)
                        parsed = json.loads(decompressed)
                        if table == "screening_snapshots":
                            if _sha256_bytes(decompressed) != rec.get("content_digest"):
                                raise ValueError(f"{fname}:{line_no}: content_digest不一致 (id={rid})")
                            if not isinstance(parsed, list):
                                raise ValueError(f"{fname}:{line_no}: screening payloadが配列ではありません")
                            iso_db.execute(
                                "INSERT INTO screening_snapshots "
                                "(snapshot_id, snapshot_date, content_digest, payload, payload_sha256) "
                                "VALUES (?, ?, ?, ?, ?)",
                                (rid, str(rec["snapshot_date"]), str(rec["content_digest"]), raw, actual_payload_sha),
                            )
                        elif table == "price_source_snapshots":
                            if not isinstance(parsed, dict) or "rows" not in parsed:
                                raise ValueError(f"{fname}:{line_no}: price payload形式不正 (id={rid})")
                            iso_db.execute(
                                "INSERT INTO price_source_snapshots "
                                "(id, code, source, basis, payload, payload_sha256) "
                                "VALUES (?, ?, ?, ?, ?, ?)",
                                (rid, str(rec["code"]), str(rec["source"]), str(rec["basis"]), raw, actual_payload_sha),
                            )
                        else:
                            raise ValueError(f"未対応テーブル: {table}")

                        seen_ids.append(rid)
                        expected_hashes[rid] = actual_payload_sha

                iso_db.commit()

                if len(seen_ids) != int(meta["rows"]):
                    raise ValueError(f"{fname}: 件数不一致 ({len(seen_ids)} != {meta['rows']})")
                if len(seen_ids) != len(set(seen_ids)):
                    raise ValueError(f"{fname}: バックアップ内に重複IDがあります")
                if sorted(seen_ids) != sorted(expected_ids):
                    raise ValueError(f"{fname}: 抽出ID集合がID一覧と一致しません")

                # 隔離環境から全件読み戻して復元完全一致を確認
                pk_col = "snapshot_id" if table == "screening_snapshots" else "id"
                restored_rows = iso_db.execute(
                    f"SELECT {pk_col}, payload, payload_sha256 FROM {table}"
                ).fetchall()
                if len(restored_rows) != len(seen_ids):
                    raise ValueError(f"{fname}: 隔離復元件数不一致")
                for rid, r_payload, r_sha in restored_rows:
                    if _sha256_bytes(bytes(r_payload)) != r_sha or expected_hashes.get(rid) != r_sha:
                        raise ValueError(f"{fname}: 隔離復元データのハッシュ不一致 (id={rid})")

                results[fname] = {
                    "table": table,
                    "rows": len(seen_ids),
                    "all_rows_zlib_verified": True,
                    "isolated_restore_verified": True,
                    "ids_sha256": meta["ids_sha256"],
                    "sha256_ok": True,
                }
        finally:
            iso_db.close()

    receipt = {
        "verified": True,
        "verified_at_utc": datetime.now(timezone.utc).isoformat(),
        "results": results,
    }
    (backup_dir / "verified_receipt.json").write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return results


def load_verified_backup_ids(backup_dir: Path, table: str) -> set[str]:
    """検証済みバックアップから指定テーブルのID集合を読み込む。未検証なら必ず例外。"""
    backup_dir = Path(backup_dir)
    verify_backup(backup_dir)
    manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
    for _fname, meta in manifest["files"].items():
        if meta.get("table") == table:
            ids_path = backup_dir / meta["ids_file"]
            return {
                line.strip()
                for line in ids_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            }
    raise ValueError(f"検証済みバックアップにテーブル {table} の記録がありません: {backup_dir}")


def compact_screening_snapshots(
    *,
    keep_versions: int = DEFAULT_KEEP_VERSIONS,
    dry_run: bool = True,
    verified_backup_dir: Path | None = None,
    copy_batch_size: int = 20,
    archive_table_name: str | None = None,
) -> dict[str, Any]:
    """screening_snapshots を安全に最新 keep_versions 世代へ切替える。

    - dry_run=False には検証済みバックアップ(verified_backup_dir)が必須。
    - 削除対象(新表に含めないID)が検証済みバックアップに全件含まれない場合は中断する。
    - 切替中は名前付きロックを取得し、追加更新が割り込んだ場合は切替を中止する。
    - 旧テーブルは screening_snapshots_archive_<timestamp> として保持し、自動 DROP しない。
    """
    backed_up_ids: set[str] | None = None
    if not dry_run:
        if verified_backup_dir is None:
            raise ValueError("削除を伴うコンパクションには検証済みバックアップ(--verified-backup-dir)が必須です")
        backed_up_ids = load_verified_backup_ids(verified_backup_dir, "screening_snapshots")

    conn = get_conn()
    cur = conn.cursor()
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    tmp_table = f"screening_snapshots_compact_tmp_{ts}"
    archive_table = archive_table_name or f"{ARCHIVE_TABLE_PREFIX}{ts}"
    if not archive_table.startswith(ARCHIVE_TABLE_PREFIX):
        raise ValueError(f"archive_table_name must start with {ARCHIVE_TABLE_PREFIX}")
    lock_acquired = False

    try:
        if not dry_run:
            cur.execute("SELECT GET_LOCK(%s, 10)", (COMPACT_LOCK_NAME,))
            got = cur.fetchone()
            if not got or int(got[0] or 0) != 1:
                raise RuntimeError("他プロセスがコンパクションまたは更新を実行中のためロック取得に失敗しました")
            lock_acquired = True

            # 既存アーカイブテーブルの無条件DROPは禁止（存在すればエラー停止）
            cur.execute(
                "SELECT COUNT(*) FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s",
                (archive_table,),
            )
            if int(cur.fetchone()[0] or 0) > 0:
                raise FileExistsError(f"アーカイブテーブル {archive_table} が既に存在するため中止します")

        cur.execute("SELECT COUNT(*), MAX(published_at) FROM screening_snapshots")
        before_count, before_max_pub = cur.fetchone()

        keep_ids, drop_ids, kept_by_date = select_screening_retention_ids(
            cur, keep_versions=keep_versions
        )
        summary: dict[str, Any] = {
            "dry_run": dry_run,
            "keep_versions": keep_versions,
            "distinct_dates": len(kept_by_date),
            "keep_rows": len(keep_ids),
            "drop_rows": len(drop_ids),
            "archive_table": archive_table if not dry_run else None,
        }
        if dry_run or not drop_ids:
            return summary

        # バックアップ後に追加された行や未バックアップ行の誤削除を物理的に禁止する
        assert backed_up_ids is not None
        unbacked = sorted(set(drop_ids) - backed_up_ids)
        if unbacked:
            raise RuntimeError(
                f"検証済みバックアップに含まれない削除対象IDが {len(unbacked)} 件あるため中止します"
            )

        expected_latest = {d: ids[0] for d, ids in kept_by_date.items()}

        cur.execute(f"CREATE TABLE `{tmp_table}` LIKE screening_snapshots")
        conn.commit()

        try:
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

            cur.execute(f"SELECT COUNT(*) FROM `{tmp_table}`")
            copied_count = int(cur.fetchone()[0] or 0)
            if copied_count != len(keep_ids):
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
                raise RuntimeError("新テーブルの各日付最新snapshot_idが元テーブルと一致しません")

            # RENAME 直前に同時更新（追加行・更新）が入っていないか再確認
            cur.execute("SELECT COUNT(*), MAX(published_at) FROM screening_snapshots")
            now_count, now_max_pub = cur.fetchone()
            if now_count != before_count or now_max_pub != before_max_pub:
                raise RuntimeError(
                    "コピー中に screening_snapshots への同時更新を検知したため切替を中止しました"
                )

            # 原子的切替（旧テーブルは機能検証完了まで archive_table として保持し、自動 DROP しない）
            cur.execute(
                f"RENAME TABLE screening_snapshots TO `{archive_table}`, "
                f"`{tmp_table}` TO screening_snapshots"
            )
            conn.commit()
        except Exception:
            try:
                cur.execute(f"DROP TABLE IF EXISTS `{tmp_table}`")
                conn.commit()
            except Exception:
                pass
            raise

        summary["compacted"] = True
        summary["old_table_retained_as"] = archive_table
        return summary
    finally:
        if lock_acquired:
            try:
                cur.execute("SELECT RELEASE_LOCK(%s)", (COMPACT_LOCK_NAME,))
            except Exception:
                pass
        cur.close()
        conn.close()


def drop_verified_archive_table(
    table_name: str,
    *,
    confirm_verified: bool = False,
) -> dict[str, Any]:
    """切替後の機能検証完了後に、明示確認付きでアーカイブテーブルのみを削除する。"""
    if not confirm_verified:
        raise ValueError("--confirm-verified を指定せずにアーカイブテーブルを削除できません")
    if not table_name.startswith(ARCHIVE_TABLE_PREFIX) or not table_name.replace("_", "").isalnum():
        raise ValueError(f"削除対象は {ARCHIVE_TABLE_PREFIX}* に限定されています: {table_name}")
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(f"DROP TABLE `{table_name}`")
        conn.commit()
        return {"dropped_archive_table": table_name}
    finally:
        cur.close()
        conn.close()


def prune_obsolete_price_snapshots(
    *,
    retention_days: int = ROUTINE_SNAPSHOT_RETENTION_DAYS,
    keep_per_code: int = ROUTINE_SNAPSHOT_KEEP_PER_CODE,
    read_limit: int = ROUTINE_SNAPSHOT_DEFAULT_READ_LIMIT,
    max_delete: int = ROUTINE_SNAPSHOT_DEFAULT_MAX_DELETE,
    dry_run: bool = True,
    verified_backup_dir: Path | None = None,
    batch_size: int = 500,
) -> dict[str, Any]:
    """検証済みバックアップIDかつ保護対象外の古い通常日次 price_source_snapshots を上限付きで削除する。"""
    backed_up_ids: set[str] | None = None
    if not dry_run:
        if verified_backup_dir is None:
            raise ValueError("削除実行には検証済みバックアップ(--verified-backup-dir)が必須です")
        backed_up_ids = load_verified_backup_ids(verified_backup_dir, "price_source_snapshots")

    conn = get_conn()
    cur = conn.cursor()
    try:
        if dry_run:
            obsolete_ids = select_obsolete_price_snapshot_ids(
                cur,
                retention_days=retention_days,
                keep_per_code=keep_per_code,
                read_limit=read_limit,
            )
            return {
                "dry_run": True,
                "retention_days": retention_days,
                "keep_per_code": keep_per_code,
                "read_limit": read_limit,
                "max_delete": max_delete,
                "target_rows_in_window": len(obsolete_ids),
                "deleted_rows": 0,
            }

        deleted = prune_routine_snapshots(
            cur,
            retention_days=retention_days,
            keep_per_code=keep_per_code,
            read_limit=read_limit,
            max_delete=max_delete,
            batch_size=batch_size,
            allowed_ids=backed_up_ids,
        )
        conn.commit()
        return {
            "dry_run": False,
            "retention_days": retention_days,
            "keep_per_code": keep_per_code,
            "read_limit": read_limit,
            "max_delete": max_delete,
            "deleted_rows": deleted,
        }
    finally:
        cur.close()
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="TiDB ストレージ・RU 監視・全件検証バックアップ・安全整理ツール")
    parser.add_argument("--audit", action="store_true", help="現在の容量・推計/実測・RU予測を表示")
    parser.add_argument("--check-guard", action="store_true", help="無料枠ガードを判定しGITHUB_OUTPUTへ出力")
    parser.add_argument("--backup-dir", type=Path, help="削除対象スナップショットを新規ディレクトリへ退避＆全件検証")
    parser.add_argument("--screening-only", action="store_true", help="バックアップ対象をscreening_snapshotsのみに限定")
    parser.add_argument("--verify-backup", type=Path, help="既存バックアップの全件復元検証を実行")
    parser.add_argument("--verified-backup-dir", type=Path, help="削除実行時に必須となる検証済みバックアップディレクトリ")
    parser.add_argument("--compact-screening", action="store_true", help="screening_snapshotsを最新2世代へ安全切替（旧表保持）")
    parser.add_argument("--drop-archive-table", type=str, help="検証済みアーカイブテーブルを明示削除")
    parser.add_argument("--confirm-verified", action="store_true", help="切替後の機能検証完了を明示確認")
    parser.add_argument("--prune-price-snapshots", action="store_true", help="検証済みIDの古い通常日次price_source_snapshotsを削除")
    parser.add_argument("--keep-versions", type=int, default=DEFAULT_KEEP_VERSIONS)
    parser.add_argument("--retention-days", type=int, default=ROUTINE_SNAPSHOT_RETENTION_DAYS)
    parser.add_argument("--keep-per-code", type=int, default=ROUTINE_SNAPSHOT_KEEP_PER_CODE)
    parser.add_argument("--read-limit", type=int, default=ROUTINE_SNAPSHOT_DEFAULT_READ_LIMIT)
    parser.add_argument("--max-delete", type=int, default=ROUTINE_SNAPSHOT_DEFAULT_MAX_DELETE)
    parser.add_argument("--dry-run", action="store_true", help="削除せず対象件数のみ表示")
    args = parser.parse_args()

    out: dict[str, Any] = {}
    if args.audit or args.check_guard or not any((
        args.backup_dir,
        args.verify_backup,
        args.compact_screening,
        args.drop_archive_table,
        args.prune_price_snapshots,
    )):
        audit_res = check_storage_budget()
        out["audit"] = audit_res
        if args.check_guard:
            guard = audit_res.get("guard", {})
            allow_non_essential = bool(guard.get("allow_non_essential", True))
            gh_out = os.environ.get("GITHUB_OUTPUT", "").strip()
            if gh_out:
                with open(gh_out, "a", encoding="utf-8") as fh:
                    fh.write(f"allow_non_essential={'true' if allow_non_essential else 'false'}\n")
                    fh.write(f"guard_level={guard.get('level', 'ok')}\n")
                    fh.write(f"requires_owner_approval={'true' if guard.get('requires_owner_approval') else 'false'}\n")
    if args.backup_dir:
        out["backup"] = backup_obsolete_snapshots(
            args.backup_dir,
            keep_versions=args.keep_versions,
            retention_days=args.retention_days,
            keep_per_code=args.keep_per_code,
            price_read_limit=args.read_limit,
            include_price_snapshots=not args.screening_only,
        )
    if args.verify_backup:
        out["verify_backup"] = verify_backup(args.verify_backup)
    if args.compact_screening:
        out["compact_screening"] = compact_screening_snapshots(
            keep_versions=args.keep_versions,
            dry_run=args.dry_run,
            verified_backup_dir=args.verified_backup_dir,
        )
    if args.drop_archive_table:
        out["drop_archive_table"] = drop_verified_archive_table(
            args.drop_archive_table,
            confirm_verified=args.confirm_verified,
        )
    if args.prune_price_snapshots:
        out["prune_price_snapshots"] = prune_obsolete_price_snapshots(
            retention_days=args.retention_days,
            keep_per_code=args.keep_per_code,
            read_limit=args.read_limit,
            max_delete=args.max_delete,
            dry_run=args.dry_run,
            verified_backup_dir=args.verified_backup_dir,
        )
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
