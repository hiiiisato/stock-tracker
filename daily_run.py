"""
日次実行スクリプト — 毎営業日の市場終了後（16:00以降）に実行する
実行順: 銘柄マスタ → カレンダー → 価格データ → テーマスコア → ランキング

一次スケジューラは Cloudflare Cron → GitHub Actions（.github/workflows/daily.yml）:
  16:05 JST メイン / 18:00 JST 未完了時の再実行 / 20:30 JST イブニング便

使い方:
  python daily_run.py              # 通常の日次更新（当日完了済みならスキップ）
  python daily_run.py --force     # 完了済みでも再実行
  python daily_run.py --evening   # イブニング便: 夜間開示の回収+市況考察+日次レポート確定版
  python daily_run.py --init       # 初回: 全期間の価格データを一括取得
  python daily_run.py --rankings   # ランキングのみ再計算
  python daily_run.py --catch-up 2026-11-06  # 指定営業日を強制救済
"""
import argparse
import sys
import traceback
from datetime import date, datetime, timedelta

from batch_dates import (
    JST,
    NEXT_BATCH_START,
    jst_now,
    price_fetch_end_date,
    resolve_evening_business_date,
)
from config import get_conn
from price_store import PricePublicationHeld, watched_codes


def _record_price_hold(error: PricePublicationHeld) -> list[str]:
    """個別保留を成功0件にせず記録。監視対象・全体取得失敗は確定処理を止める。"""
    _log("prices", "partial", error.published_rows, str(error))
    watched = watched_codes(error.errors)
    if not error.published_rows or watched:
        return [f"prices: {error}"]
    return []


def _jst_now() -> datetime:
    return jst_now()


def _latest_price_date() -> date | None:
    """DB上の最新価格日を返す。"""
    c = get_conn(); cur = c.cursor()
    try:
        cur.execute("SELECT MAX(date) FROM daily_prices")
        row = cur.fetchone()
        return row[0] if row else None
    finally:
        cur.close(); c.close()


def _latest_open_date_on_or_before(day: date) -> date | None:
    """公式取引カレンダーから指定日以前の直近営業日を返す。"""
    c = get_conn(); cur = c.cursor()
    try:
        cur.execute(
            "SELECT MAX(date) FROM trading_calendar WHERE date <= %s AND is_holiday = FALSE",
            (day,),
        )
        row = cur.fetchone()
        return row[0] if row else None
    finally:
        cur.close(); c.close()


def _main_guard_target_date(now: datetime | None = None) -> date | None:
    """通常便の重複ガード対象日をJSTで決める。

    16時以降は必ず当日を見る。16時前に遅延到着した便は、価格のMAX日付ではなく
    公式取引カレンダー上の直前営業日を見る。価格取得自体が止まっている時にも、
    古い完了レポートを見て誤スキップしないため。
    """
    current = now or _jst_now()
    if current.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    current = current.astimezone(JST)
    if current.time() >= NEXT_BATCH_START:
        return current.date()
    return _latest_open_date_on_or_before(current.date() - timedelta(days=1))


def _scheduled_target_date(value: str) -> date:
    """Cloudflareが渡すISO 8601の予定時刻をJSTの論理処理日に変換する。"""
    try:
        scheduled = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"scheduled-for must be ISO 8601: {value}") from exc
    if scheduled.tzinfo is None:
        raise ValueError("scheduled-for must include a timezone offset")
    return scheduled.astimezone(JST).date()


def _report_completed(target_date: date) -> bool:
    """対象営業日の確定版レポートが完成済みか。"""
    c = None
    cur = None
    try:
        c = get_conn(); cur = c.cursor()
        cur.execute(
            "SELECT completed_at FROM daily_reports WHERE report_date = %s",
            (target_date,),
        )
        row = cur.fetchone()
        return bool(row and row[0])
    except Exception:
        # 初回デプロイでcompleted_atがまだ無い場合は、処理を止めず本体側の
        # daily_report.ensure_table()でマイグレーションする。
        return False
    finally:
        if cur:
            cur.close()
        if c:
            c.close()


def _calendar_status(day: date) -> str:
    """取引カレンダーでその日を "open"（営業日） / "holiday"（休場） /
    "unregistered"（未登録・DB接続失敗）のいずれかで返す。

    未登録を営業日扱いしてしまうと「休場日なのに価格0件」を見逃す（2026-09-22の
    障害の原因）。営業日扱いにできるのは行が存在してis_holiday=FALSEの時だけにする。
    """
    c = None
    cur = None
    try:
        c = get_conn(); cur = c.cursor()
        cur.execute("SELECT is_holiday FROM trading_calendar WHERE date = %s", (day,))
        row = cur.fetchone()
        if row is None:
            return "unregistered"
        return "holiday" if row[0] else "open"
    except Exception:
        return "unregistered"
    finally:
        if cur:
            cur.close()
        if c:
            c.close()


def _evening_target_date(now: datetime | None = None) -> date | None:
    """DBの最新価格日とJST時刻から、イブニング便の対象営業日を確定する。"""
    try:
        return resolve_evening_business_date(_latest_price_date(), now or _jst_now())
    except Exception:
        # 判定不能のまま最新日を推測すると過去日を誤通知し得るため、明示的に失敗させる。
        raise


def run_evening(target_date_override: date | None = None) -> bool:
    """イブニング便（20:30 JST）: 夜間に出た適時開示を回収し、市況考察と日次レポートを確定版に更新する。"""
    print(f"\n{'='*50}\nイブニング便開始: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n{'='*50}")
    try:
        target_date = target_date_override or _evening_target_date()
    except Exception as e:
        print(f"対象営業日の判定に失敗: {e}")
        _log("daily_report_notify", "failed", error=f"target date: {e}")
        return False
    if not target_date:
        today = _jst_now().date()
        status = _calendar_status(today)
        if status == "holiday":
            print("対象営業日なし（取引カレンダーで休場日と確認できたためスキップ）")
            return True
        if status == "unregistered":
            message = "対象営業日なし（取引カレンダーが未登録の日付です。JPX休業日一覧の取り込みを確認してください）"
        else:
            message = "対象営業日なし（営業日に価格データが更新されていません）"
        print(message)
        _log("daily_report_notify", "failed", error=message)
        return False
    print(f"対象営業日: {target_date}")

    status = _calendar_status(target_date)
    if status == "holiday":
        print("対象日は取引カレンダーで休場日のためスキップ")
        return True
    if status != "open":
        message = f"対象日 {target_date} が取引カレンダーに未登録です"
        print(message)
        _log("daily_report_notify", "failed", error=message)
        return False
    latest_price_date = _latest_price_date()
    if latest_price_date is None or latest_price_date < target_date:
        message = f"対象日 {target_date} の価格データが未取得です（latest={latest_price_date}）"
        print(message)
        _log("daily_report_notify", "failed", error=message)
        return False

    report_ready = True
    notification_ok = True

    print("\n[適時開示] 夜間分を含めて再取得・市況考察を更新...")
    try:
        from disclosures import run_daily as disclosures_run_daily
        result = disclosures_run_daily(with_ai=True, target_date=target_date)
        if not result.get("summary_saved"):
            raise RuntimeError(f"{target_date} の市況サマリーを保存できませんでした")
        _log("disclosures_evening", "done", result.get("stored", 0))
    except Exception as e:
        print(f"  エラー: {e}")
        report_ready = False
        _log("disclosures_evening", "failed", error=str(e))

    # 夜間開示の分割・併合・訂正も同日中に唯一の公式台帳へ反映する。
    print("\n[権利台帳] 夜間開示を再解決...")
    try:
        from price_store import ensure_schema as ensure_price_schema
        from corporate_actions import sync_official_actions
        ensure_price_schema()
        result = sync_official_actions()
        if not result.get("coverage_ok"):
            raise RuntimeError(" / ".join(result.get("errors") or ["公式権利情報の範囲が不完全です"]))
        _log("corporate_actions_evening", "done", result.get("changed", 0))
    except Exception as e:
        print(f"  エラー: {e}")
        report_ready = False
        _log("corporate_actions_evening", "failed", error=str(e))

    # 夕方〜夜に出た決算・業績修正も当日中に反映（15時以降の開示が大半のためここが本命）
    print("\n[業績反映] 当日開示銘柄の業績・予想を更新...")
    try:
        from earnings_refresh import refresh_from_disclosures
        result = refresh_from_disclosures(target_date)
        _log("earnings_refresh", "done", result.get("revisions", 0))
    except Exception as e:
        print(f"  エラー: {e}")
        _log("earnings_refresh", "failed", error=str(e))

    print("\n[日次レポート] 確定版を保存...")
    try:
        from daily_report import save_report, notify_report_ready
        saved = save_report(target_date, final=report_ready)
        _log("daily_report", "done", 1)
        # 確定版が保存できたらLINE通知。失敗は最後に終了コードへ反映し、
        # 後続処理を止めずにGitHub Actionsの再試行対象とする。
        from line_notify import paused
        if saved and report_ready and paused():
            _log("daily_report_notify", "skipped", 0)
        elif saved and report_ready:
            try:
                notification_ok = notify_report_ready(saved)
                _log("daily_report_notify", "done" if notification_ok else "failed",
                     1 if notification_ok else 0,
                     None if notification_ok else "LINE push failed")
            except Exception as e:
                print(f"  [日次レポートLINE] エラー: {e}")
                notification_ok = False
                _log("daily_report_notify", "failed", error=str(e))
        else:
            notification_ok = False
            reason = "market summary was not saved" if saved else "report was not saved"
            _log("daily_report_notify", "failed", error=reason)
    except Exception as e:
        print(f"  エラー: {e}")
        notification_ok = False
        _log("daily_report", "failed", error=str(e))

    # JPX公式の決算発表予定日を更新（AIファンドの決算跨ぎ管理に必須。JPXは17時頃更新）
    print("\n[決算予定日] JPX公式の決算発表予定日を取込...")
    try:
        from earnings_calendar_jpx import import_schedule as jpx_earnings
        res = jpx_earnings()
        _log("jpx_earnings_schedule", "done", res.get("codes", 0))
    except Exception as e:
        print(f"  エラー: {e}")
        _log("jpx_earnings_schedule", "failed", error=str(e))

    # AIファンドの意思決定（当日の全情報が揃った最後に実施。約定は翌営業日の寄付＝先読みなし）
    print("\n[AIファンド] 意思決定...")
    try:
        from ai_fund import decide as ai_fund_decide
        n = ai_fund_decide(target_date)
        _log("ai_fund_decide", "done", n)
    except Exception as e:
        print(f"  エラー: {e}")
        traceback.print_exc()
        _log("ai_fund_decide", "failed", error=str(e))
    print("\nイブニング便 完了")
    return notification_ok
from master import update_stock_master, update_trading_calendar
from prices_yahoo import fetch_and_store_yahoo
from dividends import fetch_all_dividends
from financials import fetch_all_financials
from rankings import compute_daily_rankings, compute_weekly_rankings, print_rankings
from theme_score import compute_day as compute_theme_day
from fundamentals import fetch_all_known as update_fundamentals, recompute_price_metrics
from compute_price_stats import run as compute_price_stats
from event_researcher import research_top_movers
from market_indices import fetch_and_store as update_market_indices, ensure_table as ensure_indices_table
from research_strategy import RESEARCH_THRESHOLD_PCT


def _log(fetch_type: str, status: str, rows: int = 0, error: str = None):
    """ログを記録する。毎回新しい接続を使い、長時間処理後の接続切れを防ぐ。"""
    try:
        c = get_conn()
        cur = c.cursor()
        cur.execute("""
            INSERT INTO fetch_logs (fetch_type, status, rows_upserted, finished_at, error_msg)
            VALUES (%s, %s, %s, NOW(), %s)
        """, (fetch_type, status, rows, error))
        c.commit()
        cur.close()
        c.close()
    except Exception as log_err:
        print(f"  [ログ記録失敗] {log_err}")


def run(
    init: bool = False,
    rankings_only: bool = False,
    force: bool = False,
    target_date_override: date | None = None,
    recovery_only: bool = False,
) -> bool:
    start = datetime.now()
    critical_failures: list[str] = []
    print(f"\n{'='*50}")
    print(f"日次更新開始: {start.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"{'='*50}")

    # 重複実行ガード: 16:17メインが完走済みなら17:17リトライは何もしない
    guard_target = target_date_override or _main_guard_target_date()
    if not (force or init or rankings_only) and guard_target and _report_completed(guard_target):
        print(f"{guard_target} の確定版レポートは完了済み（重い処理をスキップ）。再実行は --force")
        # レポート完了後に価格通知判定だけ失敗した場合も、17:17便で自己回復させる。
        try:
            from price_alerts import check_alerts
            check_alerts(guard_target)
            return True
        except Exception as e:
            print(f"  [価格リマインダー] エラー: {e}")
            _log("price_alert_check", "failed", error=str(e))
            return False

    # 0. 主要指数データ更新（毎日・差分）
    if not rankings_only:
        print("\n[0/4] 主要指数データ更新...")
        try:
            ensure_indices_table()
            n = update_market_indices(init=False)
            print(f"  完了: {n} 件")
            _log("market_indices", "done", n)
        except Exception as e:
            print(f"  エラー: {e}")
            _log("market_indices", "failed", error=str(e))

    if not rankings_only:
        # 1. 銘柄マスタ更新
        print("\n[1/4] 銘柄マスタ更新...")
        try:
            n = update_stock_master()
            print(f"  完了: {n} 銘柄")
            _log("master", "done", n)
        except Exception as e:
            print(f"  エラー: {e}")
            _log("master", "failed", error=str(e))

        # 1.2 東証上場日の差分更新。初回全件はJPXデータポータルCSVで投入し、
        #     以後の新規上場はJPX公式一覧から日次追記する。
        print("\n[1.2/4] 東証上場履歴の新規銘柄を確認...")
        try:
            from stock_listings import refresh_new_listings
            n = refresh_new_listings()
            print(f"  完了: {n:,} 件を確認・更新")
            _log("stock_listings", "done", n)
        except Exception as e:
            print(f"  エラー: {e}")
            _log("stock_listings", "failed", error=str(e))

        # 1.5 銘柄名の名寄せインデックス（読み・別名 → コード）
        #     マスタ更新の直後に張り直す。AI要約・検索の社名解決がこれに依存する
        print("\n[1.5/4] 銘柄名の名寄せインデックス更新...")
        try:
            from stock_aliases import refresh as refresh_aliases
            n = refresh_aliases()
            print(f"  完了: {n:,} 別名")
            _log("stock_aliases", "done", n)
        except Exception as e:
            print(f"  エラー: {e}")
            _log("stock_aliases", "failed", error=str(e))

        # 2. 取引カレンダー更新
        print("\n[2/4] 取引カレンダー更新...")
        try:
            n = update_trading_calendar()
            print(f"  完了: {n} 日分")
            _log("calendar", "done", n)
        except Exception as e:
            print(f"  エラー: {e}")
            _log("calendar", "failed", error=str(e))

        # 2.5 取引カレンダーの先読み連続性チェック。
        #   JPX休業日一覧の取り込みが止まっても MAX(date) だけでは気づけない（途中の欠落や
        #   ページ構造変更を見逃す）ため、今日から先が何日連続して登録済みかを数える。
        #   2026-09-22 障害の再発防止: 猶予を切ったら「価格0件」より先にここで検知して失敗させる。
        try:
            from master import calendar_lookahead_days, CALENDAR_MIN_LOOKAHEAD_DAYS
            lookahead = calendar_lookahead_days()
            print(f"  先読み日数: {lookahead} 日（閾値 {CALENDAR_MIN_LOOKAHEAD_DAYS} 日）")
            if lookahead < CALENDAR_MIN_LOOKAHEAD_DAYS:
                msg = f"取引カレンダーの先読みが{lookahead}日しかありません（閾値{CALENDAR_MIN_LOOKAHEAD_DAYS}日）。JPX休業日一覧の取り込みを確認してください"
                print(f"  警告: {msg}")
                _log("calendar_lookahead", "failed", error=msg)
                critical_failures.append(f"calendar_lookahead: {msg}")
            else:
                _log("calendar_lookahead", "done", lookahead)
        except Exception as e:
            print(f"  エラー: {e}")
            _log("calendar_lookahead", "failed", error=str(e))
            critical_failures.append(f"calendar_lookahead: {e}")

        # 2.8 公式の権利台帳を先に更新。価格の段差から分割を認定しない。
        print("\n[権利台帳] JPX予定表・月報・TDnet本文を確認...")
        official_coverage_ok = False
        try:
            from price_store import ensure_schema as ensure_price_schema
            from corporate_actions import sync_official_actions
            from disclosures import fetch_and_store_day
            ensure_price_schema()
            fetch_and_store_day(target_date_override or guard_target or _jst_now().date())
            action_result = sync_official_actions()
            official_coverage_ok = action_result["coverage_ok"]
            if action_result["errors"]:
                if not official_coverage_ok:
                    raise RuntimeError(" / ".join(action_result["errors"]))
                unresolved = {message.split()[0].rstrip(":") for message in action_result["errors"]}
                if watched_codes(unresolved):
                    raise RuntimeError(" / ".join(action_result["errors"]))
                _log("corporate_actions", "partial", action_result["changed"], " / ".join(action_result["errors"]))
            else:
                _log("corporate_actions", "done", action_result["changed"])
        except Exception as e:
            _log("corporate_actions", "failed", error=str(e))
            critical_failures.append(f"corporate_actions: {e}")

        # 3. 取得原本から正規化・分割調整して一括公開
        print(f"\n[3/4] 価格データ取得...")
        try:
            if not official_coverage_ok:
                raise RuntimeError("公式の権利情報を更新できなかったため、価格公開を次便へ持ち越します")
            # 手動救済が大引け前に走っても当日の未確定日足を保存しない。
            fetch_end = target_date_override or guard_target or price_fetch_end_date()
            n2 = fetch_and_store_yahoo(max_workers=10, date_to=fetch_end)
            print(f"  Yahoo Finance: {n2} 件")
            # 取引カレンダーは update_trading_calendar()（J-Quants公式＋JPX休業日一覧）が
            # 唯一の正本。Yahooの価格有無で is_holiday を上書きしない
            # （ARCHITECTURE.md記載の「幽霊行」= 休場日でもstale値の行を返すことがあるため、
            #  Yahooの取得結果で公式休場日を営業日に書き換えるのは危険）。
            _log("prices", "done", n2)
        except PricePublicationHeld as e:
            print(f"  個別銘柄を保留: {e}")
            critical_failures.extend(_record_price_hold(e))
        except Exception as e:
            print(f"  エラー: {e}")
            traceback.print_exc()
            _log("prices", "failed", error=str(e))
            critical_failures.append(f"prices: {e}")

    # 休場日・遅延ガード: 同日または翌16時前までの最新営業日だけ後段へ進める。
    # 元データが更新されていないのに指標再計算・AI調査・レポート保存が走るのを防ぐ。
    target_date = target_date_override or guard_target or _evening_target_date()
    if init and target_date is None:
        target_date = _latest_price_date()
    if not (rankings_only or init) and target_date is None:
        today = _jst_now().date()
        status = _calendar_status(today)
        if status == "holiday":
            print("\n取引カレンダーで休場日と確認できたため、後段処理をスキップします。")
            return True
        if status == "unregistered":
            message = "取引カレンダーが未登録の日付です（JPX休業日一覧の取り込みが止まっている可能性）"
        else:
            message = "営業日なのに当日または直前日の価格データが取得できませんでした"
        print(f"\n{message}")
        _log("daily_batch", "failed", error=message)
        return False

    if target_date and not (rankings_only or init):
        status = _calendar_status(target_date)
        if status == "holiday":
            print(f"\n{target_date} は取引カレンダーで休場日のため、後段処理をスキップします。")
            return True
        if status != "open":
            message = f"対象日 {target_date} が取引カレンダーに未登録です"
            print(f"\n{message}")
            _log("daily_batch", "failed", error=message)
            return False
        latest_price_date = _latest_price_date()
        if latest_price_date is None or latest_price_date < target_date:
            message = f"対象日 {target_date} の価格データが未取得です（latest={latest_price_date}）"
            print(f"\n{message}")
            _log("daily_batch", "failed", error=message)
            return False

    # 過去全期間の価格整合性監査・保留銘柄修復は misc_batch の夜間処理へ分離する。
    # 当日便で全保留銘柄を再生成すると当日データの派生指標まで到達できないため、
    # ここでは直前に公開した当日系列だけを正として後段へ進む。
    if not rankings_only:
        # 公式権利台帳を反映して公開済みの確定終値で価格リマインダーを判定する。
        print("\n[価格リマインダー] 終値到達を判定中...")
        try:
            from price_alerts import check_alerts
            n_alerts = check_alerts(target_date)
            _log("price_alert_check", "done", n_alerts)
        except Exception as e:
            print(f"  エラー: {e}")
            _log("price_alert_check", "failed", error=str(e))
            critical_failures.append(f"price_alert_check: {e}")

    # AIファンド: 前夜に決定した注文を当日寄付で約定 → 終値でNAV記録
    # （価格・分割処理の直後＝当日の open/close が確定してから）
    if not rankings_only:
        print("\n[AIファンド] 約定・NAV記録...")
        try:
            from ai_fund import execute_orders, record_nav
            n_fill = execute_orders()
            record_nav()
            _log("ai_fund_execute", "done", n_fill)
        except Exception as e:
            print(f"  エラー: {e}")
            traceback.print_exc()
            _log("ai_fund_execute", "failed", error=str(e))

    # 4. 配当・財務・ファンダメンタルズ更新（毎週月曜のみ）
    if target_date and target_date.weekday() == 0 and not rankings_only and not recovery_only:
        print("\n[4/6] 配当データ更新（週次）...")
        try:
            n = fetch_all_dividends()
            _log("dividends", "done", n)
        except Exception as e:
            print(f"  エラー: {e}")
            _log("dividends", "failed", error=str(e))

        print("\n[5/6] 財務諸表更新（週次）...")
        try:
            n = fetch_all_financials()
            _log("financials", "done", n)
        except Exception as e:
            print(f"  エラー: {e}")
            _log("financials", "failed", error=str(e))

        print("\n[6/6] ファンダメンタルズ更新（週次・テーマ銘柄）...")
        try:
            n = update_fundamentals()
            _log("fundamentals", "done", n)
        except Exception as e:
            print(f"  エラー: {e}")
            _log("fundamentals", "failed", error=str(e))

        print("\n[週次] TDnet決算短信XBRL 財務実績・業績予想の広域取込（過去30日・取りこぼし補完）...")
        try:
            from financials_tdnet import import_recent as tdnet_import
            res = tdnet_import(days=30)
            _log("tdnet_financials_weekly", "done", res.get("financials", 0))
        except Exception as e:
            print(f"  エラー: {e}")
            _log("tdnet_financials_weekly", "failed", error=str(e))

    # ※会社概要・kabutanテーマタグの定期メンテは夜間バッチ（misc_batch.yml 23:45）に移動。
    #   市場時間と無関係なデータのため、夕方のクリティカルパスから外して日次レポートを早める。

    # テーマスコア計算（価格更新後）
    if not rankings_only:
        print("\n[テーマスコア] テーマ別過熱スコアを計算中...")
        try:
            compute_theme_day()
            _log("theme_score", "done")
        except Exception as e:
            print(f"  エラー: {e}")
            _log("theme_score", "failed", error=str(e))

    # PER/PBR/時価総額/配当利回りを最新株価で再計算（毎日）
    if not rankings_only:
        print("\n[指標再計算] PER/PBR/時価総額/配当利回りを更新中...")
        try:
            n = recompute_price_metrics()
            _log("metrics_recompute", "done", n)
        except Exception as e:
            print(f"  エラー: {e}")
            _log("metrics_recompute", "failed", error=str(e))

        print("\n[公開価値指標] 正規化済みEPS/BPS/DPSを当日終値へ再連動...")
        try:
            from valuation_metrics import refresh_valuation_prices
            n = refresh_valuation_prices()
            _log("valuation_metrics", "done", n)
        except Exception as e:
            print(f"  エラー: {e}")
            _log("valuation_metrics", "failed", error=str(e))
            critical_failures.append(f"valuation_metrics: {e}")

    # 株価テクニカル指標（MA・騰落率・乖離率・RSI など）を毎日計算
    if not rankings_only:
        print("\n[テクニカル指標] MA・騰落率・RSI・出来高比率を計算中...")
        try:
            n = compute_price_stats()
            _log("price_stats", "done", n)
        except Exception as e:
            print(f"  エラー: {e}")
            _log("price_stats", "failed", error=str(e))
            critical_failures.append(f"price_stats: {e}")

    # 理論株価（はっしゃん式）を計算 → theoretical_values に保存
    # price_stats と stock_fundamentals の最新値に依存するため、その後に実行する
    if not rankings_only:
        print("\n[理論株価] 資産価値・事業価値・理論株価・投資判断を計算中...")
        try:
            from compute_theoretical import run as compute_theoretical
            n = compute_theoretical()
            _log("theoretical_values", "done", n)
        except Exception as e:
            print(f"  エラー: {e}")
            _log("theoretical_values", "failed", error=str(e))

    # 複数年ファンダ指標（CAGR・連続増収増益増配・5年平均ROE等・最高益・ROE分解）を
    # EDINET年次から算出 → fundamental_metrics。スクリーニングの継続性条件に使う。
    if not rankings_only:
        print("\n[複数年ファンダ] fundamental_metrics を算出中...")
        try:
            from fundamentals_ext import run as compute_fundamentals_ext
            n = compute_fundamentals_ext(verbose=False)
            _log("fundamental_metrics", "done", n)
        except Exception as e:
            print(f"  エラー: {e}")
            _log("fundamental_metrics", "failed", error=str(e))

    # バックテスト用の週次スナップショット（直近週）を追記
    # price_stats_history に当週の全指標(PIT補正済)を upsert。過去分は
    # compute_stats_history.py --backfill で一度だけ生成済み。
    if not rankings_only:
        print("\n[週次スナップショット] バックテスト用 price_stats_history を追記中...")
        try:
            from compute_stats_history import run as compute_stats_history
            n = compute_stats_history(latest_only=True)
            _log("price_stats_history", "done", n)
        except Exception as e:
            print(f"  エラー: {e}")
            _log("price_stats_history", "failed", error=str(e))

    # スイングトレード候補のスコアリング → DB 保存（/swing ページで表示）
    if not rankings_only:
        print("\n[スイング] 候補スコアリング & DB 保存...")
        try:
            from swing_scorer import score_all, save_scores as save_swing_scores
            candidates = score_all()
            n_saved = save_swing_scores(candidates)
            print(f"  候補: {len(candidates)} 銘柄 → DB 保存: {n_saved} 件")
            _log("swing_score", "done", len(candidates))
        except Exception as e:
            print(f"  エラー: {e}")
            _log("swing_score", "failed", error=str(e))

    # ランキング計算
    step = "5/5" if target_date and target_date.weekday() == 0 else "4/4"
    print(f"\n[{step}] ランキング計算...")
    try:
        n_daily  = compute_daily_rankings()
        n_weekly = compute_weekly_rankings()
        total = n_daily + n_weekly
        print(f"  完了: 日次{n_daily}件 / 週次{n_weekly}件")
        _log("rankings", "done", total)
    except Exception as e:
        print(f"  エラー: {e}")
        _log("rankings", "failed", error=str(e))
        critical_failures.append(f"rankings: {e}")

    # 無料枠超過を防ぐ自動制御（容量4.50GiB以上または月間RU予測4,500万以上なら非必須処理を自動保留）
    allow_non_essential = True
    free_tier_guard_reasons: list[str] = []
    if not rankings_only:
        try:
            from db_storage_maintenance import check_storage_budget
            pre_storage = check_storage_budget()
            pre_guard = pre_storage.get("guard", {})
            allow_non_essential = bool(pre_guard.get("allow_non_essential", True))
            free_tier_guard_reasons = list(pre_guard.get("reasons") or [])
            if not allow_non_essential:
                print(
                    f"\n[無料枠ガード] CRITICAL ({free_tier_guard_reasons}): "
                    "主要機能（日次価格・指標・スクリーニング・開示・日次レポート）を優先し、"
                    "非必須処理（money_flow / events / edinet_business）を自動保留します（本人承認待ち）"
                )
                _log("free_tier_guard", "deferred", 0, error=",".join(free_tier_guard_reasons))
        except Exception as e:
            print(f"  [無料枠ガード] 事前判定スキップ: {e}")

    # 資金フロー週次集計（テーマ/業種/規模/スタイル別。直近26週を再計算=自己修復）
    # テーママスタ(theme_master)の同期は misc_batch.yml の夜間便で日次実行される
    # （みんかぶを正とし120テーマ/日巡回）。money_flow はDB上のマスタを参照するだけ。
    if not rankings_only:
        if not allow_non_essential:
            print("\n[資金フロー] 無料枠ガードにより自動保留（本人承認待ち）")
            _log("money_flow", "deferred_free_tier_guard", 0, error=",".join(free_tier_guard_reasons))
        else:
            print("\n[資金フロー] グループ別の週次売買代金シェアを集計中...")
            try:
                from money_flow import compute as compute_money_flow
                n = compute_money_flow()
                _log("money_flow", "done", n)
            except Exception as e:
                print(f"  エラー: {e}")
                _log("money_flow", "failed", error=str(e))

    # 日次レポート【速報版】を先に保存（数値系セクションはこの時点で全部揃っている。
    # AI変動理由・当日市況考察・当日開示は後段完了後の再保存とイブニング便で追記される）
    if not rankings_only:
        print("\n[日次レポート] 速報版を保存...")
        try:
            from daily_report import save_report
            save_report(target_date)
            _log("daily_report_interim", "done", 1)
        except Exception as e:
            print(f"  エラー: {e}")
            _log("daily_report_interim", "failed", error=str(e))

    # 適時開示の蓄積・好材料AI付加・市況考察
    # （TDnetは約1ヶ月で消えるため毎日蓄積が必須。時間のかかるイベント調査より先に実行し、
    #   タイムアウト等で途中終了しても当日の開示データは確保する。夜間分は20:30のイブニング便が回収）
    if not rankings_only:
        print("\n[適時開示] TDnet蓄積・好材料分析・市況考察...")
        try:
            from disclosures import run_daily as disclosures_run_daily
            result = disclosures_run_daily(with_ai=True, target_date=target_date)
            if not result.get("summary_saved"):
                raise RuntimeError(f"{target_date} の市況サマリーを保存できませんでした")
            _log("disclosures", "done", result.get("stored", 0))
        except Exception as e:
            print(f"  エラー: {e}")
            _log("disclosures", "failed", error=str(e))
            critical_failures.append(f"disclosures: {e}")

    # 決算・業績修正のタイムリー反映（当日開示の銘柄だけkabutan再取得→修正幅を算出・蓄積）
    if not rankings_only:
        print("\n[業績反映] 当日開示銘柄の業績・予想を更新中...")
        try:
            from earnings_refresh import refresh_from_disclosures
            result = refresh_from_disclosures(target_date)
            _log("earnings_refresh", "done", result.get("revisions", 0))
        except Exception as e:
            print(f"  エラー: {e}")
            _log("earnings_refresh", "failed", error=str(e))

    # ニュース収集（日次＋週次 TOP15）
    if not rankings_only:
        if not allow_non_essential:
            print("\n[ニュース] 無料枠ガードにより自動保留（本人承認待ち）")
            _log("events", "deferred_free_tier_guard", 0, error=",".join(free_tier_guard_reasons))
        else:
            print(f"\n[ニュース] 上昇/下落 ±{RESEARCH_THRESHOLD_PCT}%超えの材料を収集中...")
            try:
                n_d = research_top_movers(period="daily")
                n_w = research_top_movers(period="weekly")
                _log("events", "done", n_d + n_w)
            except Exception as e:
                print(f"  エラー: {e}")
                _log("events", "failed", error=str(e))

    # EDINET有報の「事業の内容」増分更新（直近7日に提出された有報のみ・年1回自動更新される）
    if not rankings_only:
        if not allow_non_essential:
            print("\n[事業内容] 無料枠ガードにより自動保留（本人承認待ち）")
            _log("edinet_business", "deferred_free_tier_guard", 0, error=",".join(free_tier_guard_reasons))
        else:
            print("\n[事業内容] EDINET有報の増分を確認中...")
            try:
                from edinet_business import run_incremental as edinet_biz_incremental
                n = edinet_biz_incremental()
                _log("edinet_business", "done", n)
            except Exception as e:
                print(f"  エラー: {e}")
                _log("edinet_business", "failed", error=str(e))

    # 日次レポートを生成してDBに蓄積（全ステップの後 = 開示・市況考察・資金フローが揃った状態）
    if not rankings_only:
        print("\n[日次レポート] 生成・保存中...")
        try:
            from daily_report import save_report
            # 価格・主要指標・ランキングのどれかが欠けた状態を「確定版」にすると、
            # 次の救済便が重複ガードで止まってしまう。失敗時は速報版のまま残す。
            saved = save_report(target_date, final=not critical_failures)
            if saved != target_date:
                raise RuntimeError(f"日次レポート保存日不一致: expected={target_date}, actual={saved}")
            _log("daily_report" if not critical_failures else "daily_report_interim", "done", 1)
        except Exception as e:
            print(f"  エラー: {e}")
            _log("daily_report", "failed", error=str(e))
            critical_failures.append(f"daily_report: {e}")

    # ストレージ容量・RUの軽量監視（推計値と管理画面実測値を区別し、超過予兆を検知する）
    if not rankings_only:
        try:
            from db_storage_maintenance import check_storage_budget
            storage = check_storage_budget()
            guard = storage.get("guard", {})
            ru = storage.get("ru_budget", {})
            print(
                f"\n[容量・RU監視] guard={guard.get('level')} "
                f"logical={storage['logical_gib']:.2f}GiB "
                f"judged={storage['judged_gib']:.2f}GiB({storage['judged_source']}) "
                f"ru_projected={ru.get('projected_monthly_ru')}"
            )
            if guard.get("requires_owner_approval"):
                print(
                    f"  [CRITICAL] 無料枠超過の恐れ ({guard.get('reasons')}): "
                    "非必須処理を保留し本人承認が必要です"
                )
            elif guard.get("level") == "warn":
                print(f"  [WARNING] 容量または月間RUが警告閾値を超過しています ({guard.get('reasons')})")
            _log("storage_audit", "done", int(storage["logical_gib"] * 1024))
        except Exception as e:
            print(f"  [容量・RU監視] 取得スキップ: {e}")

    elapsed = (datetime.now() - start).total_seconds()
    print(f"\n{'='*50}")
    print(f"完了: {elapsed:.1f}秒")

    print_rankings("daily",  "change_pct")
    print_rankings("weekly", "change_pct")
    if critical_failures:
        print("\nクリティカル処理失敗: " + " / ".join(critical_failures))
        return False
    return True


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="株式分析アプリの日次パイプライン")
    parser.add_argument("--evening", action="store_true")
    parser.add_argument("--init", action="store_true")
    parser.add_argument("--rankings", action="store_true")
    parser.add_argument("--force", action="store_true")
    target_group = parser.add_mutually_exclusive_group()
    target_group.add_argument(
        "--scheduled-for",
        help="Cloudflareから渡された予定実行時刻（ISO 8601、タイムゾーン必須）",
    )
    target_group.add_argument("--catch-up", metavar="YYYY-MM-DD", help="指定営業日を強制救済")
    return parser.parse_args()


if __name__ == "__main__":
    args = _parse_args()
    try:
        if args.catch_up:
            target_date = date.fromisoformat(args.catch_up)
            if target_date > _jst_now().date():
                raise ValueError("catch-up date must not be in the future")
        elif args.scheduled_for:
            target_date = _scheduled_target_date(args.scheduled_for)
        else:
            target_date = None
    except ValueError as exc:
        print(f"対象日エラー: {exc}", file=sys.stderr)
        sys.exit(2)

    if args.evening:
        if args.catch_up:
            print("--catch-up と --evening は同時に指定できません", file=sys.stderr)
            sys.exit(2)
        if not run_evening(target_date_override=target_date):
            sys.exit(1)
    elif not run(
        init=args.init,
        rankings_only=args.rankings,
        force=args.force or bool(args.catch_up),
        target_date_override=target_date,
        recovery_only=bool(args.catch_up),
    ):
        sys.exit(1)
