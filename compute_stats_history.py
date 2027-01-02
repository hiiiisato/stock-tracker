"""
スクリーニング指標の「週次スナップショット」を過去に遡って計算し、
price_stats_history テーブルに保存する（バックテスト用）。

- 価格由来指標: compute_price_stats.compute_stock_stats() を共有（日次バッチと完全一致）。
- ファンダ指標: Point-In-Time（PIT）補正。決算は「期末 + LAG_DAYS 日」を公開日とみなし、
  その日以降にのみ使う（先読みバイアスを排除）。
- スナップショット日: 各週の最終取引日。MA200等が揃う SNAPSHOT_START 以降を生成。

実行:
  python compute_stats_history.py --backfill        # 全期間バックフィル（初回一度）
  python compute_stats_history.py --weeks 4         # 直近4週だけ（検証用）
  python compute_stats_history.py                   # 最新週のみ追記（daily_run から呼ぶ）
"""

from __future__ import annotations
import sys
import bisect
import time
from itertools import chain
from datetime import date, timedelta
from collections import defaultdict

from config import get_conn, bulk_upsert
from compute_price_stats import compute_stock_stats, STAT_COLS, _round, _fscore_7
from financial_metric_engine import (
    FINANCIAL_FORMULA_VERSION,
    calculate_annual_metrics,
    growth_pct,
)

LAG_DAYS = 45                       # 決算期末→公開とみなすまでのラグ（先読み対策）
SNAPSHOT_START = date(2024, 11, 1)  # MA200/スロープが揃う最古週（daily_prices は 2024-01〜）
PRICE_INPUT_START = date(2023, 6, 1)
PRICE_LOOKBACK_DAYS = 500
RECENT_SNAPSHOT_DAYS = 10
NIKKEI_SYMBOL = "^N225"

# STAT_COLS に無い、追加のファンダ列（stock_fundamentals 相当を PIT 再構成）
EXTRA_COLS = ["per", "pbr", "roe", "roa", "div_yield", "market_cap",
              "op_margin", "net_margin", "payout_ratio", "debt_to_equity", "beta"]
HISTORY_COLS = ["code", "snapshot_date"] + STAT_COLS + EXTRA_COLS + [
    "market", "source_series_revision", "financial_formula_version",
]

_FLAG_COLS = {"macd_gc", "break_20d", "break_65d", "cf_positive",
              "gc_5_25", "gc_75_200", "bb_upper", "bb_lower", "break_ytd_high"}


def _ensure_table():
    conn = get_conn(); cur = conn.cursor()
    col_defs = ["code VARCHAR(10) NOT NULL", "snapshot_date DATE NOT NULL"]
    for c in STAT_COLS + EXTRA_COLS:
        if c in _FLAG_COLS:
            col_defs.append(f"{c} TINYINT")
        elif c == "market_cap":
            col_defs.append(f"{c} BIGINT")
        else:
            col_defs.append(f"{c} DECIMAL(18,4)")
    col_defs.append("market VARCHAR(50)")
    col_defs.append("source_series_revision CHAR(64) NULL")
    col_defs.append("financial_formula_version VARCHAR(32) NULL")
    col_defs.append("UNIQUE KEY uq_code_date (code, snapshot_date)")
    col_defs.append("KEY idx_date (snapshot_date)")
    cur.execute("CREATE TABLE IF NOT EXISTS price_stats_history (\n  " +
                ",\n  ".join(col_defs) + "\n)")
    # 既存テーブルへの後付けカラム追加（STAT_COLS/EXTRA_COLS 追加時のマイグレーション。例: fscore）
    cur.execute("SHOW COLUMNS FROM price_stats_history")
    existing_columns = {r[0] for r in cur.fetchall()}
    for c in STAT_COLS + EXTRA_COLS:
        if c in existing_columns:
            continue
        typedef = "TINYINT" if c in _FLAG_COLS else ("BIGINT" if c == "market_cap" else "DECIMAL(18,4)")
        cur.execute(f"ALTER TABLE price_stats_history ADD COLUMN IF NOT EXISTS {c} {typedef}")
    if "source_series_revision" not in existing_columns:
        cur.execute("ALTER TABLE price_stats_history ADD COLUMN IF NOT EXISTS source_series_revision CHAR(64) NULL")
    if "financial_formula_version" not in existing_columns:
        cur.execute("ALTER TABLE price_stats_history ADD COLUMN IF NOT EXISTS financial_formula_version VARCHAR(32) NULL")
    cur.execute("""CREATE OR REPLACE VIEW price_stats_history_current AS
        SELECT h.* FROM price_stats_history h LEFT JOIN price_adjustment_state s ON s.code=h.code
        WHERE s.status IS NULL OR s.status='legacy'
           OR (s.status IN ('published','audit_due') AND h.source_series_revision=s.series_revision)
    """)
    # 最新の完成済み履歴を、AIファンドや資金フローも読める共通現在値にする。
    cur.execute("""CREATE OR REPLACE VIEW screening_metrics_current AS
        SELECT h.* FROM price_stats_history_current h
        WHERE h.snapshot_date=(SELECT MAX(snapshot_date) FROM price_stats_history_current)
    """)
    conn.commit(); cur.close(); conn.close()
    from screening_snapshot import ensure_schema as ensure_screening_snapshot_schema
    ensure_screening_snapshot_schema()


# ─── データ一括ロード ─────────────────────────────────────────────────────────

def _load_all(cur, price_since: date, rebuild_codes: set[str]):
    """daily_prices / financials / dividends / shares / 指数 / market を一括ロード。"""
    print("  daily_prices ロード中...")
    from price_store import iter_price_rows
    columns = ("code", "date", "close", "high", "low", "volume", "raw_close", "raw_volume")
    older_prices = (iter_price_rows(cur, columns, since=PRICE_INPUT_START, before=price_since,
                                    codes=sorted(rebuild_codes)) if price_since > PRICE_INPUT_START else ())
    recent_prices = iter_price_rows(cur, columns, since=price_since)
    prices = defaultdict(list)
    for code, dt, adj, hi, lo, vol, raw, raw_volume in chain(older_prices, recent_prices):
        prices[code].append((dt, float(adj), float(hi or adj), float(lo or adj),
                             float(vol or 0), float(raw or adj), int(raw_volume or 0)))

    print("  銘柄マスタ(market) ロード中...")
    cur.execute("""
        SELECT s.code, m.name FROM stocks s LEFT JOIN markets m ON s.market_id=m.id
    """)
    market = {r[0]: (r[1] or "") for r in cur.fetchall()}

    print("  financials(年次) ロード中...")
    annuals = defaultdict(list)
    from financials_view import annual_performance
    for code, rows in annual_performance(list(market), cur=cur).items():
        for row in rows:
            period_end = row.get("period_end")
            if period_end is None:
                continue
            annuals[code].append(dict(
                period_end=period_end, avail=period_end + timedelta(days=LAG_DAYS),
                rev=_f(row.get("revenue")), opi=_f(row.get("operating_income")),
                ord=_f(row.get("ordinary_income")), ni=_f(row.get("net_income")),
                ta=_f(row.get("total_assets")), teq=_f(row.get("net_assets")),
                tdebt=_f(row.get("total_debt")), cfo=_f(row.get("cf_operating")),
                roe_official=_f(row.get("roe_official")),
                roe_actual_pct=_f(row.get("roe_actual_pct")),
                roa_actual_pct=_f(row.get("roa_actual_pct")),
                operating_margin_pct=_f(row.get("operating_margin_pct")),
                ordinary_margin_pct=_f(row.get("ordinary_margin_pct")),
                net_margin_pct=_f(row.get("net_margin_pct")),
                equity_ratio_pct=_f(row.get("equity_ratio_pct")),
                debt_to_equity_pct=_f(row.get("debt_to_equity_pct")),
                roic_pct=_f(row.get("roic_pct")),
                formula_version=row.get("formula_version"),
                input_digest=row.get("input_digest"),
                source=row.get("source"),
            ))

    print("  financials(四半期) ロード中...")
    quarters = defaultdict(list)
    cur.execute("""
        SELECT code, period_end, net_income FROM financials
        WHERE period_type='Q' AND net_income IS NOT NULL
        ORDER BY code, period_end
    """)
    for code, pend, ni in cur.fetchall():
        quarters[code].append((pend, pend + timedelta(days=LAG_DAYS), float(ni)))

    print("  dividends ロード中...")
    divs = defaultdict(list)
    cur.execute("SELECT code, ex_date, amount FROM dividends WHERE amount IS NOT NULL ORDER BY code, ex_date")
    for code, exd, amt in cur.fetchall():
        divs[code].append((exd, float(amt)))

    print("  shares/beta（現在値・履歴近似）ロード中...")
    cur.execute("SELECT code, shares_outstanding, beta FROM stock_fundamentals")
    shares = {}
    for code, sh, beta in cur.fetchall():
        shares[code] = (float(sh) if sh else None, float(beta) if beta is not None else None)

    print("  指数(^N225) ロード中...")
    cur.execute("SELECT date, close FROM market_index_prices WHERE symbol=%s AND close IS NOT NULL ORDER BY date", (NIKKEI_SYMBOL,))
    nk = [(r[0], float(r[1])) for r in cur.fetchall()]

    return prices, annuals, quarters, divs, shares, nk, market


def _f(v):
    return float(v) if v is not None else None


def _missing_formula_snapshot_dates(cur) -> list[date]:
    """公開済みだが現行式版がまだ無いスナップショット日を返す。

    旧運用の日次スナップショットと現行の週次スナップショットが混在するため、
    物理履歴表の全行ではなく、実際に `ready` 公開された日だけを対象にする。
    同じ日に現行版の `ready` が1件でもあれば、旧版は読み取り順で選ばれない。
    """
    cur.execute("""
        SELECT snapshot_date
        FROM screening_snapshots
        WHERE status='ready' AND snapshot_date >= %s
        GROUP BY snapshot_date
        HAVING SUM(CASE WHEN financial_formula_version=%s THEN 1 ELSE 0 END)=0
        ORDER BY snapshot_date
    """, (SNAPSHOT_START, FINANCIAL_FORMULA_VERSION))
    return [row[0] for row in cur.fetchall()]


def _finalize_sync_state(rebuild_codes, revisions, formula_state_pending) -> None:
    """再生成完了stateを先に確定し、キャッシュ世代更新は別TXで再試行する。"""
    sync_rows = [
        (f"history_series:{code}", revisions[code], None)
        for code in sorted(rebuild_codes)
    ]
    if formula_state_pending:
        sync_rows.append(("financial_formula_version", FINANCIAL_FORMULA_VERSION, None))
    if sync_rows:
        conn = get_conn(); cur = conn.cursor()
        try:
            bulk_upsert(cur, "price_sync_state", ["name", "value", "error"], sync_rows)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close(); conn.close()

    from price_store import bump_generation
    for attempt in range(3):
        conn = get_conn(); cur = conn.cursor()
        try:
            bump_generation(cur)
            conn.commit()
            return
        except Exception as error:
            conn.rollback()
            code = getattr(error, "args", (None,))[0]
            if code not in (1205, 1213) or attempt == 2:
                raise
            time.sleep(1 + attempt * 2)
        finally:
            cur.close(); conn.close()


# ─── 週次スナップショット日の決定 ────────────────────────────────────────────

def _weekly_snapshot_dates(prices, start, end, earlier_trade_dates=()):
    """全銘柄の取引日を集約し、各 ISO 週の最終取引日を start〜end で返す。"""
    all_dates = {d for d in earlier_trade_dates if start <= d <= end}
    for series in prices.values():
        for row in series:
            if start <= row[0] <= end:
                all_dates.add(row[0])
    if not all_dates:
        return []
    by_week = {}
    for d in all_dates:
        key = (d.isocalendar().year, d.isocalendar().week)
        if key not in by_week or d > by_week[key]:
            by_week[key] = d
    return sorted(by_week.values())


# ─── PIT ファンダ計算 ─────────────────────────────────────────────────────────

def _pit_annuals(alist, D):
    """period_end+45日 <= D を満たす年次を新しい順に返す（[0]=最新, [1]=前期）。"""
    known = [a for a in alist if a["avail"] <= D]
    return known[::-1]  # alist は昇順なので反転して降順


def _shared_annual_metrics(latest, prior):
    """annual_performanceで作成済みの共通指標を優先し、旧行だけ補完する。"""
    if latest.get("formula_version") == FINANCIAL_FORMULA_VERSION:
        return latest
    return calculate_annual_metrics(latest, prior)


def _pit_fm(known_annuals, shares):
    """_load_financials と同じ計算を PIT の最新/前期年次で再現する。"""
    if not known_annuals:
        return {}
    latest = known_annuals[0]
    prior = known_annuals[1] if len(known_annuals) >= 2 else None
    shr = shares

    rev_l, opi_l, ord_l, ni_l = latest["rev"], latest["opi"], latest["ord"], latest["ni"]
    ta_l, eq_l, dbt_l, cfo_l = latest["ta"], latest["teq"], latest["tdebt"], latest["cfo"]
    rev_p = prior["rev"] if prior else None
    opi_p = prior["opi"] if prior else None
    ord_p = prior["ord"] if prior else None
    ni_p = prior["ni"] if prior else None
    ta_p = prior["ta"] if prior else None
    eq_p = prior["teq"] if prior else None

    eps_l = (ni_l / shr) if (ni_l is not None and shr and shr > 0) else None
    eps_p = (ni_p / shr) if (ni_p is not None and shr and shr > 0) else None

    annual_metrics = _shared_annual_metrics(latest, prior)
    cfo_per_share = cfo_l / shr if (cfo_l is not None and shr and shr > 0) else None
    rev_per_share = rev_l / shr if (rev_l is not None and shr and shr > 0) else None

    return {
        "rev_growth": _round(growth_pct(rev_l, rev_p)),
        "op_growth": _round(growth_pct(opi_l, opi_p)),
        "ord_growth": _round(growth_pct(ord_l, ord_p)),
        "eps_growth": _round(growth_pct(eps_l, eps_p)),
        "roic": _round(annual_metrics["roic_pct"]),
        # 未取得を「営業CFマイナス」と誤判定しない。
        "cf_positive": None if cfo_l is None else (1 if cfo_l > 0 else 0),
        "equity_ratio": _round(annual_metrics["equity_ratio_pct"]),
        "ord_margin": _round(annual_metrics["ordinary_margin_pct"]),
        "cfo_per_share": cfo_per_share,
        "rev_per_share": rev_per_share,
        "fscore": _fscore_7(ni_l, ta_l, ta_p, cfo_l, eq_l, eq_p,
                            opi_l, opi_p, rev_l, rev_p, ni_p),
    }


def _ttm_eps(qlist, D, shares):
    """D 時点で公開済みの直近4四半期 net_income 合計 / 株数。"""
    known = [q for q in qlist if q[1] <= D]
    if len(known) < 4 or not shares or shares <= 0:
        return None
    ttm_ni = sum(q[2] for q in known[-4:])
    eps = ttm_ni / shares
    return eps


def _trailing_dps(dlist, D):
    """D から遡って12ヶ月の配当合計（年間DPS近似）。"""
    lo = D - timedelta(days=365)
    total = sum(amt for exd, amt in dlist if lo < exd <= D)
    return total if total > 0 else None


def _pit_extra(known_annuals, price_D, ttm_eps, ann_dps, shares):
    """per/pbr/roe/roa/market_cap/op_margin/payout_ratio/debt_to_equity を PIT 計算。"""
    per = pbr = roe = roa = mcap = op_margin = net_margin = payout = d2e = None
    if price_D and shares and shares > 0:
        mc = price_D * shares
        # 株数データ破損による異常値を除外（実在の時価総額は 1京円未満）
        mcap = int(mc) if 0 < mc < 1e16 else None
    if ttm_eps and ttm_eps > 0 and price_D:
        per = _round(price_D / ttm_eps, 2)
        if per is not None and (per <= 0 or per > 9999):
            per = None
    if known_annuals:
        a = known_annuals[0]
        prior = known_annuals[1] if len(known_annuals) >= 2 else None
        eq = a["teq"]
        if eq and eq > 0 and shares and shares > 0 and price_D:
            bps = eq / shares
            pbr = _round(price_D / bps, 2) if bps > 0 else None
        annual_metrics = _shared_annual_metrics(a, prior)
        roe = _round(annual_metrics["roe_actual_pct"], 2)
        roa = _round(annual_metrics["roa_actual_pct"], 4)
        op_margin = _round(annual_metrics["operating_margin_pct"], 2)
        net_margin = _round(annual_metrics["net_margin_pct"], 2)
        d2e = _round(annual_metrics["debt_to_equity_pct"], 2)
    div_yield = None
    if ann_dps and price_D and price_D > 0:
        div_yield = _round(ann_dps / price_D * 100, 2)
    if ann_dps and ttm_eps and ttm_eps > 0:
        payout = _round(ann_dps / ttm_eps * 100, 2)
    return dict(per=per, pbr=pbr, roe=roe, roa=roa, div_yield=div_yield,
                market_cap=mcap, op_margin=op_margin, net_margin=net_margin,
                payout_ratio=payout,
                debt_to_equity=d2e)


# ─── メイン計算 ──────────────────────────────────────────────────────────────

def _nikkei_1m_chg(nk_dates, nk_closes, D):
    hi = bisect.bisect_right(nk_dates, D)
    if hi < 26:
        return None
    return (nk_closes[hi - 1] / nk_closes[hi - 26] - 1) * 100


def _compute_snapshot(D, prices, annuals, quarters, divs, shares, nk, market, revisions=None):
    nk_dates = [x[0] for x in nk]
    nk_closes = [x[1] for x in nk]
    nk_chg = _nikkei_1m_chg(nk_dates, nk_closes, D)

    d_500 = D - timedelta(days=PRICE_LOOKBACK_DAYS)
    d_380 = D - timedelta(days=380)
    d_ytd = date(D.year, 1, 1)

    rows = []
    for code, series in prices.items():
        dates = [r[0] for r in series]
        hi = bisect.bisect_right(dates, D)
        if hi == 0:
            continue
        last_date = dates[hi - 1]
        # D 近辺で取引が無い（=D以前に上場廃止/長期停止）銘柄はこの週の対象外
        if (D - last_date).days > 10:
            continue
        lo = bisect.bisect_left(dates, d_500)
        sl = series[lo:hi]
        if len(sl) < 5:
            continue

        # 52週・年初来（スライスから）
        lo52 = bisect.bisect_left(dates, d_380)
        w52_slice = series[lo52:hi]
        adjs = [r[1] for r in w52_slice]
        w52 = (max(adjs), min(adjs)) if adjs else (None, None)
        loytd = bisect.bisect_left(dates, d_ytd)
        ytd_slice = series[loytd:hi]
        adjy = [r[1] for r in ytd_slice]
        ytd = (max(adjy), min(adjy)) if adjy else (None, None)

        sh, beta = shares.get(code, (None, None))
        known_ann = _pit_annuals(annuals.get(code, []), D)
        fm = _pit_fm(known_ann, sh)

        stat = compute_stock_stats(sl, w52, ytd, nk_chg, fm)
        if stat is None:
            continue

        price_D = series[hi - 1][5]  # raw close（price_stats と同じ生終値）
        ttm = _ttm_eps(quarters.get(code, []), D, sh)
        dps = _trailing_dps(divs.get(code, []), D)
        extra = _pit_extra(known_ann, price_D, ttm, dps, sh)

        row = [code, D] + list(stat) + [
            extra["per"], extra["pbr"], extra["roe"], extra["roa"],
            extra["div_yield"], extra["market_cap"], extra["op_margin"],
            extra["net_margin"], extra["payout_ratio"],
            extra["debt_to_equity"], beta,
            market.get(code, ""), (revisions or {}).get(code),
            FINANCIAL_FORMULA_VERSION,
        ]
        rows.append(tuple(row))
    return rows


def _normalize_compare_value(val):
    if val is None:
        return None
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, (int, float)):
        return round(float(val), 4)
    try:
        from decimal import Decimal
        if isinstance(val, Decimal):
            return round(float(val), 4)
    except Exception:
        pass
    return val


_NON_DATA_COMPARE_COLS = frozenset({"source_series_revision"})


def _history_row_changed(old_row, new_row, cols=None) -> bool:
    """price_stats_history の既存行と新規計算行を比較し、実質的な変化があるか返す。

    価格系列の版番号（source_series_revision）だけが変わって株価・テクニカル・
    財務指標・計算式版のいずれも変化していない場合は False を返し、
    過去全期間の不要な再公開を防ぐ。分割調整や財務訂正で数値が変われば True。
    """
    if len(old_row) != len(new_row):
        return True
    col_names = cols if cols is not None else (
        HISTORY_COLS if len(old_row) == len(HISTORY_COLS) else None
    )
    for idx, (old_val, new_val) in enumerate(zip(old_row, new_row)):
        if col_names is not None and col_names[idx] in _NON_DATA_COMPARE_COLS:
            continue
        if _normalize_compare_value(old_val) != _normalize_compare_value(new_val):
            return True
    return False


def run(backfill=False, weeks=None, latest_only=False):
    _ensure_table()
    print("=== 週次スナップショット計算 ===")
    # 読込前の版を使う。計算中に再生成されても、古い版の結果は参照ビューで公開されない。
    conn = get_conn(); cur = conn.cursor()
    earlier_trade_dates = []
    try:
        cur.execute("SELECT code,series_revision FROM price_adjustment_state WHERE status IN ('published','audit_due')")
        revisions = dict(cur.fetchall())
        cur.execute("SELECT value FROM price_sync_state WHERE name=%s", ("financial_formula_version",))
        formula_state = cur.fetchone()
        formula_state_pending = not formula_state or formula_state[0] != FINANCIAL_FORMULA_VERSION
        formula_rebuild_dates = (
            _missing_formula_snapshot_dates(cur) if formula_state_pending else []
        )
        cur.execute("""SELECT s.code FROM price_adjustment_state s
                       WHERE s.status IN ('published','audit_due') AND s.series_revision IS NOT NULL
                         AND NOT EXISTS (SELECT 1 FROM price_sync_state h WHERE h.name=CONCAT('history_series:',s.code)
                                         AND h.value=s.series_revision AND h.error IS NULL)""")
        rebuild_codes = {r[0] for r in cur.fetchall()}
        price_since = PRICE_INPUT_START
        if not (backfill or weeks or formula_rebuild_dates):
            cur.execute("""SELECT date FROM price_history WHERE date >= %s AND close > 0
                           ORDER BY date DESC LIMIT 1""", (PRICE_INPUT_START,))
            latest = cur.fetchone()
            if latest:
                price_since = max(PRICE_INPUT_START, latest[0] - timedelta(days=PRICE_LOOKBACK_DAYS + RECENT_SNAPSHOT_DAYS))
        if rebuild_codes and price_since > SNAPSHOT_START:
            # 古い週の最終営業日は、修復銘柄にその日の約定がない場合も市場全体から決める。
            cur.execute("""SELECT DISTINCT date FROM price_history
                           WHERE date >= %s AND date < %s AND close > 0""", (SNAPSHOT_START, price_since))
            earlier_trade_dates = [r[0] for r in cur.fetchall()]
        data = _load_all(cur, price_since, rebuild_codes)
    finally:
        cur.close(); conn.close()
    prices, annuals, quarters, divs, shares, nk, market = data

    end = max((s[-1][0] for s in prices.values() if s), default=date.today())
    if backfill:
        start = SNAPSHOT_START
    elif weeks:
        start = end - timedelta(weeks=weeks)
    else:
        start = end - timedelta(days=RECENT_SNAPSHOT_DAYS)
    recent_start = start
    if rebuild_codes:
        start = min(start,SNAPSHOT_START)
    snap_dates = _weekly_snapshot_dates(prices, start, end, earlier_trade_dates)
    # 過去に公開した日次版も、式変更時はその日付だけ正確に再生成する。
    snap_dates = sorted(set(snap_dates) | set(formula_rebuild_dates))
    formula_rebuild_dates = set(formula_rebuild_dates)
    historical_prices = {c:s for c,s in prices.items() if c in rebuild_codes}
    print(f"  対象スナップショット: {len(snap_dates)}週 ({snap_dates[0] if snap_dates else '-'} 〜 {snap_dates[-1] if snap_dates else '-'})")

    total = 0
    for i, D in enumerate(snap_dates):
        is_partial_historical = (
            not backfill and D not in formula_rebuild_dates and D < recent_start
        )
        target_prices = (
            historical_prices if is_partial_historical else prices
        )
        rows = _compute_snapshot(D, target_prices, annuals, quarters, divs, shares, nk, market, revisions)
        if rows:
            conn = get_conn(); cur = conn.cursor()
            try:
                should_publish = True
                if is_partial_historical:
                    # 部分再計算対象コードの既存行と比較し、変化が無い過去週は
                    # 全銘柄のスクリーニング再シリアライズ・再保存を省略する。
                    column_sql = ", ".join("`" + c + "`" for c in HISTORY_COLS)
                    target_codes = [str(r[0]) for r in rows]
                    placeholders = ",".join(["%s"] * len(target_codes))
                    cur.execute(
                        f"SELECT {column_sql} FROM price_stats_history "
                        f"WHERE snapshot_date=%s AND code IN ({placeholders})",
                        [D, *target_codes],
                    )
                    existing_by_code = {str(r[0]): r for r in cur.fetchall()}
                    changed = False
                    for r in rows:
                        old = existing_by_code.get(str(r[0]))
                        if old is None or _history_row_changed(old, r):
                            changed = True
                            break
                    if not changed:
                        cur.execute(
                            "SELECT 1 FROM screening_snapshots "
                            "WHERE status='ready' AND snapshot_date=%s LIMIT 1",
                            (D,),
                        )
                        should_publish = cur.fetchone() is None

                bulk_upsert(cur, "price_stats_history", HISTORY_COLS, rows,
                            update_cols=[c for c in HISTORY_COLS if c not in ("code", "snapshot_date")])

                if should_publish:
                    # 部分再計算時も既存行と合わせた全コードがそろってから、
                    # 現在画面とバックテスト共通の完成版を公開する。
                    column_sql = ", ".join("`" + c + "`" for c in HISTORY_COLS)
                    cur.execute(
                        f"SELECT {column_sql} FROM price_stats_history_current WHERE snapshot_date=%s",
                        (D,),
                    )
                    complete_rows = cur.fetchall()
                    from screening_snapshot import publish_snapshot, serialize_history_rows
                    stocks = serialize_history_rows(
                        cur,
                        complete_rows,
                        HISTORY_COLS,
                        include_current_supplement=(D == end),
                    )
                    publish_snapshot(cur, D, stocks)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                cur.close(); conn.close()
            total += len(rows)
        print(f"  [{i+1}/{len(snap_dates)}] {D}: {len(rows)}銘柄  (累計 {total})")
    # 全週の保存後にだけ完了を記録する。途中終了した場合は次便で同じ版を再実行できる。
    if total or rebuild_codes or formula_state_pending:
        _finalize_sync_state(rebuild_codes, revisions, formula_state_pending)
    print(f"\n完了: {total} 行保存")
    return total


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--backfill" in args:
        run(backfill=True)
    elif "--weeks" in args:
        n = int(args[args.index("--weeks") + 1])
        run(weeks=n)
    else:
        run(latest_only=True)
