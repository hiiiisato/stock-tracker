"""スクリーニング用の完成済みスナップショットを生成・参照する。

現在画面とバックテストは、このモジュールで同じ行形式へ変換したデータだけを使う。
バッチは全銘柄を計算し終えてから ``ready`` にするため、途中結果は公開されない。
"""

from __future__ import annotations

import hashlib
import json
import zlib
from datetime import date, timedelta
from typing import Any, Iterable, Sequence

from config import PRICE_READ_BATCH_CODES, PRICE_REPAIR_DAYS, get_conn
from financial_metric_engine import FINANCIAL_FORMULA_VERSION


HIGH_DIVIDEND_VALUE_CONDITIONS = (
    ("div_yield", ">=", 3),
    ("pbr", "<=", 1.5),
    ("roe", ">=", 10),
    ("cf_positive", "=", 1),
    ("turnover_20d", ">=", 1),
)

# 全プリセットが参照できる、週次スナップショット由来の共通項目。
SCREENING_CORE_FIELDS = {
    "code", "name", "market", "per", "pbr", "roe", "roa", "div_yield",
    "market_cap", "op_margin", "payout_ratio", "debt_to_equity", "beta",
    "close", "change_pct", "chg5d", "chg25d", "chg75d", "ma25", "ma50",
    "ma75", "ma200", "dev_ma25", "dev_ma50", "dev_ma75", "dev_ma200",
    "dev_high52w", "dev_low52w", "vol20_ratio", "vol_ratio_6_25",
    "volatility_60d", "rsi14", "macd", "macd_signal", "macd_gc",
    "turnover_day", "turnover_20d", "break_20d", "break_65d",
    "rev_growth", "op_growth", "eps_growth", "roic", "cf_positive",
    "gc_5_25", "gc_75_200", "bb_upper", "bb_lower", "stoch_k", "stoch_d",
    "ytd_high", "ytd_low", "break_ytd_high", "dev_ytd_high", "dev_ytd_low",
    "nikkei_rel_1m", "equity_ratio", "ord_margin", "ord_growth", "psr",
    "pcfr", "fscore", "vs_ma25", "vs_ma75", "ma25_vs_ma75",
    "earnings_yield", "peg", "fin_leverage",
}

_CURRENT_EXTRA_FIELDS = (
    "theo_ratio", "upside_3y_pct", "theo_pass_all",
    "buyback_recent", "rev_cagr_5y", "profit_cagr_5y", "consec_rev_growth",
    "consec_profit_growth", "consec_div_growth", "roe_5y_avg", "roa_5y_avg",
    "opm_5y_avg", "is_record_profit", "roe_delta_3y", "roe_driver_3y",
    "eps", "bps", "dps",
)


def ensure_schema() -> None:
    """バッチからだけ呼ぶ。Webリクエスト中にはDDLを実行しない。"""
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS screening_snapshots (
            snapshot_id CHAR(64) PRIMARY KEY,
            snapshot_date DATE NOT NULL,
            content_digest CHAR(64) NOT NULL,
            status VARCHAR(16) NOT NULL,
            row_count INT NOT NULL,
            quality_json TEXT,
            financial_formula_version VARCHAR(32) NULL,
            payload LONGBLOB NOT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            published_at DATETIME NULL,
            KEY idx_screening_ready (status, snapshot_date, published_at)
        )
    """)
    cur.execute("SHOW COLUMNS FROM screening_snapshots")
    if "financial_formula_version" not in {row[0] for row in cur.fetchall()}:
        cur.execute(
            "ALTER TABLE screening_snapshots "
            "ADD COLUMN financial_formula_version VARCHAR(32) NULL"
        )
    conn.commit()
    cur.close()
    conn.close()


def _float(value: Any) -> float | None:
    return float(value) if value is not None else None


def _int_or_none(value: Any) -> int | None:
    return int(value) if value is not None else None


def _stock_metadata(cur, include_current_supplement: bool) -> dict[str, dict[str, Any]]:
    if not include_current_supplement:
        cur.execute("SELECT code, name, is_active FROM stocks")
        return {
            code: {"name": name or "", "_is_active": bool(active)}
            for code, name, active in cur.fetchall()
        }

    cur.execute("""
        SELECT s.code, s.name, s.is_active,
               tv.theo_ratio, tv.upside_3y_pct, tv.pass_all,
               (bb.code IS NOT NULL) AS buyback_recent,
               fm.rev_cagr_5y, fm.profit_cagr_5y,
               fm.consec_rev_growth, fm.consec_profit_growth, fm.consec_div_growth,
               fm.roe_5y_avg, fm.roa_5y_avg, fm.opm_5y_avg,
               fm.is_record_profit, fm.roe_delta_3y, fm.roe_driver_3y,
               CASE WHEN v.code IS NOT NULL THEN v.eps_latest_annual ELSE f.eps_ttm END,
               CASE WHEN v.code IS NOT NULL THEN v.bps_latest ELSE f.bps END,
               CASE WHEN v.code IS NOT NULL THEN v.dps_company_forecast ELSE f.annual_dps END
        FROM stocks s
        LEFT JOIN fundamental_metrics fm ON s.code=fm.code
        LEFT JOIN stock_fundamentals f ON s.code=f.code
        LEFT JOIN price_adjustment_state vas ON vas.code=s.code
        LEFT JOIN valuation_metrics_current v ON v.code=s.code
          AND vas.status IN ('published','audit_due')
          AND vas.published_version=v.price_version
          AND vas.action_digest=v.action_digest
          AND vas.target_basis_date=v.target_basis_date
        LEFT JOIN theoretical_values tv ON s.code=tv.code
        LEFT JOIN (
            SELECT DISTINCT code FROM disclosures
            WHERE category='buyback'
              AND (title LIKE '%取得に係る事項の決定%' OR title LIKE '%買付%')
              AND title NOT LIKE '%状況%' AND title NOT LIKE '%終了%'
              AND disclosed_at >= DATE_SUB(CURDATE(), INTERVAL 30 DAY)
        ) bb ON bb.code=s.code
    """)
    result: dict[str, dict[str, Any]] = {}
    for r in cur.fetchall():
        result[r[0]] = {
            "name": r[1] or "",
            "_is_active": bool(r[2]),
            "theo_ratio": _float(r[3]),
            "upside_3y_pct": _float(r[4]),
            "theo_pass_all": _int_or_none(r[5]),
            "buyback_recent": _int_or_none(r[6]),
            "rev_cagr_5y": _float(r[7]),
            "profit_cagr_5y": _float(r[8]),
            "consec_rev_growth": _int_or_none(r[9]),
            "consec_profit_growth": _int_or_none(r[10]),
            "consec_div_growth": _int_or_none(r[11]),
            "roe_5y_avg": _float(r[12]),
            "roa_5y_avg": _float(r[13]),
            "opm_5y_avg": _float(r[14]),
            "is_record_profit": _int_or_none(r[15]),
            "roe_delta_3y": _float(r[16]),
            "roe_driver_3y": _int_or_none(r[17]),
            "eps": _float(r[18]),
            "bps": _float(r[19]),
            "dps": _float(r[20]),
        }
    return result


def _latest_price_changes(cur, codes: set[str]) -> dict[str, float | None]:
    """公開価格の最終行を短い日付範囲から読み、長期無取引銘柄だけ遡る。"""
    if not codes:
        return {}

    # 日付の上限だけを元表のインデックスで求め、公開価格を両端のある日付範囲で読む。
    cur.execute("SELECT date FROM daily_prices ORDER BY date DESC LIMIT 1")
    row = cur.fetchone()
    if row is None:
        return {}
    latest_date = row[0]
    start = latest_date - timedelta(days=PRICE_REPAIR_DAYS - 1)
    cur.execute("SELECT code,date,change_pct FROM price_history WHERE date BETWEEN %s AND %s",
                (start, latest_date))
    latest: dict[str, tuple[date, Any]] = {}
    for code, day, change in cur.fetchall():
        if code in codes and (code not in latest or day > latest[code][0]):
            latest[code] = (day, change)
    changes = {code: _float(change) for code, (_, change) in latest.items()}

    # 当日の変動率がNULLでも、その日の価格自体があれば古い値で補完しない。
    missing = sorted(codes - changes.keys())
    for offset in range(0, len(missing), PRICE_READ_BATCH_CODES):
        batch = missing[offset:offset + PRICE_READ_BATCH_CODES]
        placeholders = ",".join(["%s"] * len(batch))
        cur.execute(f"""SELECT code,change_pct FROM (
                           SELECT code,change_pct,
                                  ROW_NUMBER() OVER (PARTITION BY code ORDER BY date DESC) AS rn
                           FROM price_history WHERE code IN ({placeholders})
                       ) ranked WHERE rn=1""", batch)
        changes.update((code, _float(change)) for code, change in cur.fetchall())
    return changes


def serialize_history_rows(
    cur,
    rows: Iterable[Sequence[Any]],
    columns: Sequence[str],
    *,
    include_current_supplement: bool = False,
) -> list[dict[str, Any]]:
    """price_stats_historyの行を現在画面・バックテスト共通形式へ変換する。"""
    idx = {column: i for i, column in enumerate(columns)}
    metadata = _stock_metadata(cur, include_current_supplement)
    changes = {}
    if include_current_supplement:
        rows = tuple(rows)
        changes = _latest_price_changes(cur, {str(row[idx["code"]]) for row in rows} & metadata.keys())
    results: list[dict[str, Any]] = []

    for row in rows:
        def value(column: str) -> Any:
            return row[idx[column]]

        code = str(value("code"))
        extra = metadata.get(code, {})
        close = _float(value("close"))
        ma25 = _float(value("ma25"))
        ma50 = _float(value("ma50"))
        ma75 = _float(value("ma75"))
        per = _float(value("per"))
        eps_growth = _float(value("eps_growth"))
        equity_ratio = _float(value("equity_ratio"))

        stock = {
            "code": code,
            "name": extra.get("name", ""),
            "market": value("market") or "",
            "per": per,
            "pbr": _float(value("pbr")),
            "roe": _float(value("roe")),
            "div_yield": _float(value("div_yield")),
            "market_cap": int(value("market_cap")) if value("market_cap") is not None else None,
            "op_margin": _float(value("op_margin")),
            "net_margin": _float(value("net_margin")),
            "payout_ratio": _float(value("payout_ratio")),
            "roa": _float(value("roa")),
            "debt_to_equity": _float(value("debt_to_equity")),
            "beta": _float(value("beta")),
            "close": close,
            "change_pct": changes.get(code),
            "chg5d": _float(value("chg5d")),
            "chg25d": _float(value("chg25d")),
            "chg75d": _float(value("chg75d")),
            "ma25": ma25,
            "ma75": ma75,
            "ma200": _float(value("ma200")),
            "dev_ma25": _float(value("dev_ma25")),
            "dev_ma75": _float(value("dev_ma75")),
            "dev_high52w": _float(value("dev_high52w")),
            "vol20_ratio": _float(value("vol20_ratio")),
            "rsi14": _float(value("rsi14")),
            "macd": _float(value("macd")),
            "macd_signal": _float(value("macd_signal")),
            "macd_gc": _int_or_none(value("macd_gc")),
            "turnover_day": _float(value("turnover_day")),
            "turnover_20d": _float(value("turnover_20d")),
            "break_20d": _int_or_none(value("break_20d")),
            "break_65d": _int_or_none(value("break_65d")),
            "rev_growth": _float(value("rev_growth")),
            "op_growth": _float(value("op_growth")),
            "eps_growth": eps_growth,
            "roic": _float(value("roic")),
            "cf_positive": _int_or_none(value("cf_positive")),
            "dev_ma200": _float(value("dev_ma200")),
            "dev_low52w": _float(value("dev_low52w")),
            "vol_ratio_6_25": _float(value("vol_ratio_6_25")),
            "volatility_60d": _float(value("volatility_60d")),
            "gc_5_25": _int_or_none(value("gc_5_25")),
            "gc_75_200": _int_or_none(value("gc_75_200")),
            "bb_upper": _int_or_none(value("bb_upper")),
            "bb_lower": _int_or_none(value("bb_lower")),
            "stoch_k": _float(value("stoch_k")),
            "stoch_d": _float(value("stoch_d")),
            "ytd_high": _float(value("ytd_high")),
            "ytd_low": _float(value("ytd_low")),
            "break_ytd_high": _int_or_none(value("break_ytd_high")),
            "dev_ytd_high": _float(value("dev_ytd_high")),
            "dev_ytd_low": _float(value("dev_ytd_low")),
            "nikkei_rel_1m": _float(value("nikkei_rel_1m")),
            "equity_ratio": equity_ratio,
            "ord_margin": _float(value("ord_margin")),
            "ord_growth": _float(value("ord_growth")),
            "psr": _float(value("psr")),
            "pcfr": _float(value("pcfr")),
            "fscore": _int_or_none(value("fscore")),
            "vs_ma25": close - ma25 if close is not None and ma25 is not None else None,
            "vs_ma75": close - ma75 if close is not None and ma75 is not None else None,
            "ma25_vs_ma75": ma25 - ma75 if ma25 is not None and ma75 is not None else None,
            "earnings_yield": round(100.0 / per, 2) if per and per > 0 else None,
            "peg": round(per / eps_growth, 2) if per and per > 0 and eps_growth and eps_growth > 0 else None,
            "fin_leverage": round(100.0 / equity_ratio, 2) if equity_ratio and equity_ratio > 0 else None,
            "dev_ma50": round((close - ma50) / ma50 * 100, 2) if close and ma50 else None,
            "_is_active": bool(extra.get("_is_active", False)),
        }
        for field in _CURRENT_EXTRA_FIELDS:
            stock[field] = extra.get(field)
        results.append(stock)
    return results


def _quality(stocks: Sequence[dict[str, Any]]) -> dict[str, Any]:
    count = len(stocks)
    return {
        "row_count": count,
        "close_count": sum(s.get("close") is not None for s in stocks),
        "pbr_count": sum(s.get("pbr") is not None for s in stocks),
        "roe_count": sum(s.get("roe") is not None for s in stocks),
        "dividend_count": sum(s.get("div_yield") is not None for s in stocks),
        "cashflow_count": sum(s.get("cf_positive") is not None for s in stocks),
        "high_dividend_value_count": sum(matches_conditions(s) for s in stocks),
        "financial_formula_version": FINANCIAL_FORMULA_VERSION,
    }


import base64
from datetime import datetime, timezone
import gzip
import os
from pathlib import Path

DEFAULT_KEEP_VERSIONS = 2


def is_auto_prune_enabled() -> bool:
    """バックアップ取得・完全検証と本番整理が完了するまで既定で自動削除を無効化する。"""
    return os.environ.get("SCREENING_AUTO_PRUNE_ENABLED", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def get_prune_archive_dir() -> Path | None:
    raw = os.environ.get("SCREENING_PRUNE_ARCHIVE_DIR", "").strip()
    return Path(raw) if raw else None


def _backup_and_verify_screening_ids(cur, target_ids: list[str], archive_dir: Path) -> Path:
    """削除対象 screening_snapshots を gzip JSONL へ書き出し、全件デコード＆ハッシュ検証する。

    失敗時は例外を送出し、呼び出し元が DELETE を実行しないことを保証する。
    """
    archive_dir = Path(archive_dir)
    archive_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    out_path = archive_dir / f"screening_auto_prune_{ts}.jsonl.gz"
    sha_path = archive_dir / f"screening_auto_prune_{ts}.sha256"
    if out_path.exists() or sha_path.exists():
        raise FileExistsError(f"既存の退避ファイルを上書きできません: {out_path}")

    written_ids: list[str] = []
    with gzip.open(out_path, "wt", encoding="utf-8") as gz:
        for i in range(0, len(target_ids), 20):
            chunk = target_ids[i:i + 20]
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
                    "payload_sha256": hashlib.sha256(raw_payload).hexdigest(),
                    "payload_b64": base64.b64encode(raw_payload).decode("ascii"),
                    "created_at": str(r[8]) if r[8] is not None else None,
                    "published_at": str(r[9]) if r[9] is not None else None,
                }
                gz.write(json.dumps(rec, ensure_ascii=False) + "\n")
                written_ids.append(str(r[0]))

    if sorted(written_ids) != sorted(target_ids):
        out_path.unlink(missing_ok=True)
        raise RuntimeError(
            f"バックアップ件数が削除対象IDと一致しません: written={len(written_ids)} expected={len(target_ids)}"
        )

    # 全件デコード・ハッシュ・content_digest 検証（サンプリング禁止）
    verified_ids: list[str] = []
    with gzip.open(out_path, "rt", encoding="utf-8") as gz:
        for line in gz:
            rec = json.loads(line)
            raw = base64.b64decode(rec["payload_b64"])
            if hashlib.sha256(raw).hexdigest() != rec["payload_sha256"]:
                raise ValueError(f"payload_sha256 不一致: {rec['snapshot_id']}")
            decompressed = zlib.decompress(raw)
            if hashlib.sha256(decompressed).hexdigest() != rec["content_digest"]:
                raise ValueError(f"content_digest 不一致: {rec['snapshot_id']}")
            parsed = json.loads(decompressed)
            if not isinstance(parsed, list):
                raise ValueError(f"screening payload 形式不正: {rec['snapshot_id']}")
            verified_ids.append(str(rec["snapshot_id"]))

    if sorted(verified_ids) != sorted(target_ids):
        raise ValueError("検証済みID集合が削除対象ID集合と一致しません")

    file_sha = hashlib.sha256(out_path.read_bytes()).hexdigest()
    sha_path.write_text(f"{file_sha}  {out_path.name}\n", encoding="utf-8")
    return out_path


def prune_snapshot_versions(
    cur,
    snapshot_date: date | None = None,
    *,
    keep_versions: int = DEFAULT_KEEP_VERSIONS,
    exclude_id: str | None = None,
    archive_dir: Path | None = None,
    require_backup: bool = False,
) -> int:
    """各snapshot_dateのready版を最新keep_versions世代に制限し、古い世代を削除する。

    require_backup=True の場合、削除対象を archive_dir へ退避・全件検証できた場合のみ
    DELETE を実行する。退避先未設定またはバックアップ・検証失敗時は削除しない。
    """
    if keep_versions < 0:
        raise ValueError("keep_versions must be >= 0")
    if not hasattr(cur, "fetchall"):
        return 0
    if snapshot_date is not None:
        cur.execute("""
            SELECT snapshot_id, snapshot_date
            FROM screening_snapshots
            WHERE status='ready' AND snapshot_date=%s
            ORDER BY published_at DESC, created_at DESC, snapshot_id DESC
        """, (snapshot_date,))
    else:
        cur.execute("""
            SELECT snapshot_id, snapshot_date
            FROM screening_snapshots
            WHERE status='ready'
            ORDER BY snapshot_date ASC, published_at DESC, created_at DESC, snapshot_id DESC
        """)
    rows = cur.fetchall() or []
    to_delete: list[str] = []
    seen_per_date: dict[date, int] = {}
    for sid, sdate in rows:
        if exclude_id is not None and sid == exclude_id:
            continue
        count = seen_per_date.get(sdate, 0)
        if count < keep_versions:
            seen_per_date[sdate] = count + 1
        else:
            to_delete.append(sid)
    if not to_delete:
        return 0

    if require_backup:
        resolved_dir = archive_dir if archive_dir is not None else get_prune_archive_dir()
        if resolved_dir is None:
            print("[screening_snapshot] SCREENING_PRUNE_ARCHIVE_DIR 未設定のため自動削除をスキップします")
            return 0
        try:
            _backup_and_verify_screening_ids(cur, to_delete, resolved_dir)
        except Exception as exc:
            print(f"[screening_snapshot] バックアップ/検証失敗のため自動削除を中止します: {exc}")
            return 0

    deleted = 0
    for i in range(0, len(to_delete), 200):
        chunk = to_delete[i:i + 200]
        placeholders = ",".join(["%s"] * len(chunk))
        cur.execute(
            f"DELETE FROM screening_snapshots WHERE snapshot_id IN ({placeholders})",
            chunk,
        )
        deleted += len(chunk)
    return deleted


def publish_snapshot(
    cur,
    snapshot_date: date,
    stocks: Sequence[dict[str, Any]],
    *,
    keep_versions: int = DEFAULT_KEEP_VERSIONS,
    auto_prune: bool | None = None,
    archive_dir: Path | None = None,
) -> str:
    """完成済みpayloadを1行で保存し、途中状態を公開しない。

    同一内容の再保存を禁止する。旧世代の自動削除は SCREENING_AUTO_PRUNE_ENABLED=1
    （または auto_prune=True）かつバックアップ・全件検証に成功した場合のみ実行する。
    """
    if auto_prune is None:
        auto_prune = is_auto_prune_enabled()
    if not stocks:
        raise ValueError("空のスクリーニングスナップショットは公開しない")
    codes = [str(stock.get("code") or "") for stock in stocks]
    if "" in codes or len(codes) != len(set(codes)):
        raise ValueError("スクリーニングスナップショットのコードが不正")

    quality = _quality(stocks)
    if quality["close_count"] < len(stocks) * 0.9:
        raise ValueError("株価の欠損が10%を超えたため公開中止")

    cur.execute("""
        SELECT snapshot_date, row_count, quality_json FROM screening_snapshots
        WHERE status='ready'
        ORDER BY snapshot_date DESC, published_at DESC LIMIT 1
    """)
    previous = cur.fetchone()
    if previous and snapshot_date >= previous[0] and len(stocks) < previous[1] * 0.8:
        raise ValueError("前回の正常版よりコード数が20%以上減ったため公開中止")
    if previous and snapshot_date >= previous[0] and previous[2]:
        previous_quality = json.loads(previous[2])
        for field in ("pbr_count", "roe_count", "dividend_count", "cashflow_count"):
            old_count = int(previous_quality.get(field) or 0)
            if old_count >= 100 and quality[field] < old_count * 0.8:
                raise ValueError(f"{field}の有効データが20%以上減ったため公開中止")

    ordered_stocks = sorted(stocks, key=lambda item: str(item["code"]))
    payload_json = json.dumps(
        ordered_stocks, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    content_digest = hashlib.sha256(payload_json).hexdigest()
    snapshot_id = hashlib.sha256(
        f"{snapshot_date}:{FINANCIAL_FORMULA_VERSION}:{content_digest}".encode()
    ).hexdigest()

    # 同一日付の最新ready版と完全に同じ内容であれば再保存せず既存版を維持する。
    cur.execute("""
        SELECT snapshot_id, content_digest, financial_formula_version
        FROM screening_snapshots
        WHERE status='ready' AND snapshot_date=%s
        ORDER BY published_at DESC, created_at DESC, snapshot_id DESC
        LIMIT 1
    """, (snapshot_date,))
    latest_same_date = cur.fetchone()
    if (
        latest_same_date
        and latest_same_date[0] == snapshot_id
        and latest_same_date[1] == content_digest
        and latest_same_date[2] == FINANCIAL_FORMULA_VERSION
    ):
        if auto_prune:
            prune_snapshot_versions(
                cur,
                snapshot_date,
                keep_versions=keep_versions,
                archive_dir=archive_dir,
                require_backup=True,
            )
        return snapshot_id

    quality_json = json.dumps(quality, ensure_ascii=False, sort_keys=True)
    compressed_payload = zlib.compress(payload_json, level=9)

    if auto_prune:
        if keep_versions < 1:
            raise ValueError("keep_versions must be >= 1")
        prune_snapshot_versions(
            cur,
            snapshot_date,
            keep_versions=keep_versions - 1,
            exclude_id=snapshot_id,
            archive_dir=archive_dir,
            require_backup=True,
        )

    cur.execute("""
        INSERT INTO screening_snapshots
            (snapshot_id, snapshot_date, content_digest, status, row_count,
             quality_json, financial_formula_version, payload, published_at)
        VALUES (%s, %s, %s, 'ready', %s, %s, %s, %s, CURRENT_TIMESTAMP)
        ON DUPLICATE KEY UPDATE status='ready', row_count=VALUES(row_count),
                                quality_json=VALUES(quality_json), payload=VALUES(payload),
                                financial_formula_version=VALUES(financial_formula_version),
                                published_at=CURRENT_TIMESTAMP
    """, (snapshot_id, snapshot_date, content_digest, len(stocks), quality_json,
          FINANCIAL_FORMULA_VERSION, compressed_payload))
    return snapshot_id


def _is_missing_table(error: Exception) -> bool:
    return bool(getattr(error, "args", ())) and error.args[0] == 1146


def _ready_runs(cur) -> list[tuple[str, date]]:
    try:
        cur.execute("""
            SELECT snapshot_id, snapshot_date
            FROM screening_snapshots
            WHERE status='ready'
            ORDER BY snapshot_date, published_at
        """)
        return [(r[0], r[1]) for r in cur.fetchall()]
    except Exception as error:
        if _is_missing_table(error):
            return []
        raise


def available_snapshot_dates(cur) -> list[date]:
    ready = _ready_runs(cur)
    ready_dates = {r[1] for r in ready}
    try:
        query = "SELECT DISTINCT snapshot_date FROM price_stats_history_current"
        if ready_dates:
            cur.execute(query + " WHERE snapshot_date < %s ORDER BY snapshot_date", (min(ready_dates),))
        else:
            cur.execute(query + " ORDER BY snapshot_date")
        history_dates = {r[0] for r in cur.fetchall()}
    except Exception as error:
        if _is_missing_table(error):
            history_dates = set()
        else:
            raise
    if not ready_dates:
        return sorted(history_dates)
    # 導入前の履歴は互換読取。導入後にreadyになっていない新しい日は公開しない。
    first_ready = min(ready_dates)
    return sorted(ready_dates | {d for d in history_dates if d < first_ready})


def _load_ready(cur, snapshot_date: date) -> tuple[str, list[dict[str, Any]]] | None:
    try:
        cur.execute("""
            SELECT snapshot_id, payload FROM screening_snapshots
            WHERE status='ready' AND snapshot_date=%s
            ORDER BY published_at DESC LIMIT 1
        """, (snapshot_date,))
        row = cur.fetchone()
        if not row:
            return None
        snapshot_id, payload = row
        return snapshot_id, json.loads(zlib.decompress(payload))
    except Exception as error:
        if _is_missing_table(error):
            return None
        raise


def _load_history(cur, snapshot_date: date, include_current_supplement: bool) -> list[dict[str, Any]]:
    from compute_stats_history import HISTORY_COLS

    column_sql = ", ".join("h.`" + column + "`" for column in HISTORY_COLS)
    cur.execute(f"""
        SELECT {column_sql}
        FROM price_stats_history_current h
        WHERE h.snapshot_date=%s
    """, (snapshot_date,))
    return serialize_history_rows(
        cur,
        cur.fetchall(),
        HISTORY_COLS,
        include_current_supplement=include_current_supplement,
    )


def load_snapshot(
    cur,
    requested_date: date | None = None,
    *,
    current: bool = False,
) -> tuple[date | None, list[dict[str, Any]], str | None]:
    # Once ready dates exist, compatibility history is strictly older. Use
    # idx_screening_ready for the current page without enumerating history.
    dates = []
    if current or requested_date is None:
        try:
            cur.execute("SELECT snapshot_date FROM screening_snapshots "
                        "WHERE status='ready' ORDER BY snapshot_date DESC LIMIT 1")
            row = cur.fetchone()
            if row:
                dates = [row[0]]
        except Exception as error:
            if not _is_missing_table(error):
                raise
    if not dates:
        dates = available_snapshot_dates(cur)
    if not dates:
        return None, [], None
    if current or requested_date is None:
        snapshot_date = dates[-1]
    else:
        snapshot_date = min(dates, key=lambda d: (abs((d - requested_date).days), -d.toordinal()))

    ready = _load_ready(cur, snapshot_date)
    if ready:
        snapshot_id, stocks = ready
    else:
        snapshot_id = None
        stocks = _load_history(cur, snapshot_date, include_current_supplement=current)

    if current:
        stocks = [stock for stock in stocks if stock.get("_is_active")]
    for stock in stocks:
        stock.pop("_is_active", None)
    stocks.sort(key=lambda stock: (stock.get("market_cap") is not None, stock.get("market_cap") or 0), reverse=True)
    return snapshot_date, stocks, snapshot_id


def matches_conditions(stock: dict[str, Any], conditions=HIGH_DIVIDEND_VALUE_CONDITIONS) -> bool:
    """UIと同じNULL除外ルールで条件を判定する。検証・運用チェック用。"""
    for field, operator, expected in conditions:
        actual = stock.get(field)
        if actual is None:
            return False
        if operator == ">=" and not actual >= expected:
            return False
        if operator == "<=" and not actual <= expected:
            return False
        if operator == "=" and not actual == expected:
            return False
    return True
