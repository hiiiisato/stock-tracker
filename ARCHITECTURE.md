# ARCHITECTURE.md — システム全体マップ

AI・開発者がこのリポジトリを読み解くための地図。**変更時はこのファイルも更新すること。**

## 一言でいうと

日本株の分析Webアプリ。TiDB Cloud (MySQL互換) にデータを持ち、Render.com で
Flask アプリ + cron バッチが動く。データ取得は無料ソース（Yahoo Finance・kabutan・
J-Quants 無料枠・EDINET）のみで構成。

```
[Yahoo/kabutan/J-Quants/EDINET/ファンド各社PDF]
        │  (cronバッチが毎日/毎週/毎月取得)
        ▼
   TiDB Cloud (stock_tracker DB)
        │
        ▼
   app.py (Flask・単一ファイル) ── Render.com Web Service
```

## DB設計の目的とメンテナンス契約

新サイトの権利・配当・市況を更新する独立ジョブは、既存の review_generation.yml の AI 起動時（取引日23:15・翌02:10 JST）に同じ時刻の重複を抑止して実行。初回の market モードは手動のみ。旧DB、個人資産、LINEに接続しない。署名用の既存認証を通したWorkerで公開済み日付と財務版を固定し、主キー順に20ページずつ最大260ページ。状態を含む予算は1回280行読取・10行書込。新しいテーブルは作らない。

JPX予定表とTDnetの比率を照合し、月報確定後はJPX月報を優先。株価変動による推定はしない。権利落ちの翌営業日以降の補完は直近2取引日の時刻・四本値・出来高・分割比率を検査。日次ランキングは直近の取引日に比較できる終値が必要。通期配当は公表日、年度末、資料ID、株数基準日を持ち、予想修正で分割前後が混在する場合は内訳を検証し、不明なら保留。空欄は既存値を消さず、明示された無配は0として保存。

市況の業種別上昇社数とテーマ内の上昇銘柄比率は騰落率と別に同じ日付の facts に保持し、配信側で数値を組み立てる。開示は既存の分類と上限24件を使い、原文PDFと業種・テーマ騰落から本人限定の分析を生成。無料確認済みの鍵のみ利用。原文の識別子で重複を避け、入力digest一致の完成済み日報は再生成しない。一部失敗時は有効なカードを残し次の枠で未処理分を再試行する。台帳更新と分析の成否を分離。

新サイトの日次通知の高速化は、20時30分に準備済みの入力がある日のみ。専用のGitHub通知処理が既存の認証付き経路から最大130回、同時実行1で処理を進める。銘柄情報やDB鍵を渡さない。確認するのは進捗のみ。通常処理と同じ集計関数と公開条件を使い、公開後に同じ通知処理が送信を判定する。20時35分10秒で受付終了。20時36分から通常の時計が未完了分を再開する。遅延・未送信時には従来の救済も残す。新規テーブルなし。

| 新サイトの既存テーブル | 高速化時の扱い |
|---|---|
| trial_analysis_input | 終値処理が当日分を準備済みの場合のみ再開する。 |
| trial_analysis_page / trial_signal_page / trial_series | 同一のページ単位のトランザクションを使用する。 |
| trial_analysis_ready / review_delivery58 | 公開判定と一意の送信記録を維持する。 |

新サイトの夜間集計で追加する財務欄は任意。試用時は公開済みの株価・年次原本を維持し、同一日付の検証済み開示と同一期間の非NULL値を優先する。期末45日後を基準に年次と直近4四半期を集計し、会社予想に対する進捗は開示済みの同一年度の累計だけを使う。review_finance.py は集計済みの行だけを参照。TiDBへの接続や新たな読取なし。終値照合は旧DBと同じ小数4桁。

動画別の分析を保存し、横断分析が利用制限・一時障害で失敗した場合は暫定集計を明記する。weekly_cached は無料AIキーを渡さず保存済み分析のみ再集計する。

新サイトの資料生成は旧TiDBを参照しない。review_generation.yml は公開リポジトリの標準ランナーを使用。GitHub予約の未起動を受け、既存時計から日本時間5/15/25日と各翌日6:10に月報、平日19:00・21:15に日報、日曜22:00・月曜5:30に週報、平日23:15と翌朝2:10に模擬運用を起動する。20時30分以降の終値集計の完了を待ち、前回成功日の次の営業日を処理。通知に関係する起動時刻は共通化し、データ・実行を分離し、時計のreview-タスクのみで停止可能。新サイト側の認証付き生成APIを先に配備する。無料プロジェクトで確認したキーの照合値を REVIEW_FREE_KEY_DIGEST に設定し、一致した実行だけ REVIEW_FREE_CONFIRMED=yes とする。キー変更時は再照合。標準ランナーのみ。D1のスキーマ変更なし。

月報は公式PDFを10枠・日付・比率・既存月との一致で検査。模擬運用は前回確定日の次の営業日の公開版を使い、前日注文の約定、評価、次回判断の順。決算等は直前20日各24件上限、価格履歴は候補等210銘柄以内。全旧シグナルの移植は未完了。動画は公式フィードと保存済み日次分析を合わせ、動画IDごとに再利用。生成失敗・データ欠落時は確定状態を維持。同日週報・日報の再公開は既存動画すべてを含む増補のみ。旧版の通知・売買・データベースに書き戻さない。

### 旧サイトのLINE送信停止

旧版は GitHub Actions のリポジトリ変数 `LEGACY_LINE_DELIVERY` が `enabled` の場合のみ送信可能。停止中は日次・価格朝便・週報と週報救済にLINEの鍵・宛先を渡さず、Python側も送信を抑止する。集計・サイト公開を継続し、通知済みの印を付けない。新版は `REVIEW_LINE_DAILY` で独立管理する。
再開前に未送信の価格イベント等を確認すること。過去コミットの再実行は当時の処理に戻るため、救済は最新masterから起動する。

### 新サイト専用通知

- 新版は REVIEW_LINE_DAILY が enabled の場合のみ送信。Cloudflareの旧版スロットを共用し、旧ジョブの終了を待たずに別のジョブを起動する。平日20:30に日次判定、毎日07:30に価格通知、日曜22:00と月曜05:30に週報生成後の通知。00:30の既存枠では日次の未送信、価格・週報は保留分のみ救済。GitHub cronや旧版の完了イベントでは起動しない。check・feeds・inspectは送信しない。
- 本番切替順はGitHub、時計、本人限定Worker、終値Worker。終値側は20:30以降、再取得が終わったら夜間処理へ進み、遅延時は従来の再取得時間を確保する。公開印の確定時に通常と自動復旧の双方から内部サービスの ReportPublished.daily() で日次判定を起動する。旧DB・LINE鍵へのアクセスは不要。内部連携を外す際は終値側を先に戻す。
- review_delivery.py は旧DBへ接続せず新サイトの送信待ちを取得。日次は12/28以降の公開版で最終ページと指標を照合し、当日20時30分以降、前回財務なら翌日以降。価格は翌暦日07:30以降、公開済みの直近16版と編集履歴100件・有効30銘柄以内で判定。週報は10チャンネルの公開RSSから最大各2本の見出し集計。旧Gemini版とは別。8チャンネル未満や対象0本では停止。同一週の取得済みRSSを台帳に保持し、次回は失敗分だけ再取得する。
- LINE残枠不明・残10通以下で停止。LINE鍵と宛先はGitHubのみ。再試行キーは固定。暗号化した保留と受付履歴を新サイト側へ保存。受付不明のまま23時間45分または12回に達した場合は自動再送を止め、受付確認する。旧版通知とは独立。


読取量の制御　price_stats の52週（380暦日）と年初来の高安は、
price_history の close と adj_close が同じ公開調整値である契約のもと、移動平均用の
500暦日読取に集約する。高安には0を含め、境界値0は従来どおりNULL。移動平均には正値だけを渡す。
最新のスクリーニングは idx_screening_ready から最新日を先に取得し、ready がない場合に互換履歴を利用する。日付候補の互換読取も最初の ready より前に限定する。スキーマ・公開版・実行順・履歴保持は変更しない。


この節は、テーブル名の一覧ではなく「なぜその層を分けるのか」を示す恒久的なデータ契約である。
DB構造、取得元の優先順位、正本、公開ビュー、品質状態、バッチ順序のいずれかを変える場合は、
コード・マイグレーション・テストと**同じコミットでこの節と下のDBテーブル表を更新する**。
未実装の計画を現在稼働中の構造として書かず、計画中と明記して対応する設計書へリンクする。

### データを6層に分ける理由

| 層 | 目的 | 代表例 | 変更規則 |
|---|---|---|---|
| 取得原本 | 後から取得元の変更・誤解析を検証できるようにする | `price_source_snapshots`, `financials_*_source`, 公式PDF/XLS | 原則追記。派生値で上書きしない |
| 公式履歴 | 訂正・取消を含め、いつ何を観測し何を採用したか残す | `corporate_action_history`, `stock_listing_history` | 観測を追記し、現在値と分離する |
| 解決済み正本 | 複数原本から現在採用する事実を一意にする | `corporate_actions`, canonical `financials` | 優先順位・由来・品質状態を保存する |
| 再生成可能な派生値 | 原本と正本から決定的に再計算する | 調整済みOHLCV, `forecast_metrics`, 各種指標 | 計算版と入力版を持ち、派生値へ再補正しない |
| 公開読取モデル | 画面・分析が同じ確定版だけを読む | `price_history`, `price_stats_current` | 版・digest・品質状態が一致しない行を返さない |
| 運用状態 | 未取得、対象外、失敗、保留、完了を区別する | `price_adjustment_state`, 各種meta/coverage | NULLや0件だけで状態を推測しない |

この分離により、取得元の値が後日書き換わる、公式開示が訂正される、バッチが途中で失敗する、
同じ処理が再実行される、という通常運用上の事象が起きても、原本を失わず同じ結果を再生成できる。
画面だけで補正・フォールバックするとこの証跡が切れるため禁止する。

### 正本と派生値の共通不変条件

1. 同じ意味の正本を複数作らない。公式権利は `corporate_actions`、価格公開は `price_pipeline`、
   財務統合は `financials_store` を唯一の入口とする。
2. 原本・公表版は上書きせず、訂正は新しい版として保存する。現在値は版の解決結果である。
3. 派生値には入力のID/digest、基準日、計算版、品質状態を持たせる。入力版が変われば公開を止めて再生成する。
4. 部分レスポンスのNULLで既存の正しい非NULL値を消さない。別方式の推測値で欠損を黙って埋めない。
5. `held` / `pending` / `needs_review` / `not_applicable` / `no_data` / `error` を区別する。
   未確認値を表示・採点するより、理由付きで非公開にする。
6. 日次再実行、同じ公式文書の再取得、途中失敗後の再開で、原本件数と公開値が不必要に変わらないことを
   テストする。並行実行では古い結果が新しい公開版を巻き戻さないことを保証する。
7. 価格監査の結果・保留とそのキャッシュ世代は日付単位の同一トランザクションで保存する。
   `price_sync_state` の価格等の世代とバリュエーションの世代は別行とし、Webは両方を1回で読む。
   バリュエーションは価格版を保存直前に検証する。一時的なロック競合・接続断では失敗した銘柄群だけを
   新しいトランザクションで読み直す。
8. 定期集計は既存の計算窓と週・日付の決定規則を維持する。テーマ日次統計と週次資金フローは
   計算値が変わった行を保存し、資金フローで対象週から消えたグループは同じトランザクションで除去する。
9. ファンドの月次レポートは取り込み済みの基準日と照合したPDFのSHA-256を記録する。同じファンドの
   同一PDFを再取得した場合は抽出結果を再利用する。基準日が近似の場合は次回も解析する。
10. 夜間の監査・修復で確定した価格系列は先に保存する。財務・評価を1回だけ正規化し、その後で
    未処理の価格系列に依存する指標を更新する。全派生値の保存成功後に系列版を完了として記録する。

### スクリーニング公開版の契約

`price_stats_history` をPIT計算原本、`screening_snapshots` を画面とバックテストの
唯一の公開読取モデルとする。PER/PBR/ROE/配当利回りとテクニカル指標は
`financial_metric_engine.py` と `compute_stats_history.py` の同じ定義で作り、現在画面だけ別のライブJOIN値に差し替えない。
配当利回りは直近12か月の実績配当、ROE/PBRは公開済みの最新年次実績に統一する。
ROEは整合性検証済みのEDINET公式値を優先し、無い場合だけ純利益÷期首・期末の
平均自己資本で補完する。ROAは純利益÷平均総資産。利益率・自己資本比率・ROICも
同じ純粋計算エンジンを使い、個別画面・現在指標・PIT履歴で別式を持たない。
一方、直近年次EPSとTTM EPS、実績ROEと予想ROEなど意味の異なる指標は別名・別定義のまま保持する。

`price_stats_history` と `screening_snapshots` に `financial_formula_version` を保存する。
バッチは `price_sync_state.financial_formula_version` と現行版を比較し、式が変わったときだけ
全PIT履歴を自動再生成する。最新の完成済み行は `screening_metrics_current` で公開し、
AIファンド・資金フロー・日次レポートも旧 `stock_fundamentals.roe` を再利用しない。
バックテストで未公開情報を先読みしない。未取得はNULLとし、負値や0と区別する。

バッチは全コードのAPI行をメモリ上で完成させ、件数と主要指標の有効数が
前回正常版から20%以上急減していないことを確認してから、圧縮済みpayloadを1行で原子的に保存する。
失敗や途中終了では新しい `ready` が作られず、APIは直前の `ready` を読み続ける。
現在版の前日比は直近14日間の公開価格から最終行を選ぶ。範囲内に行がない銘柄だけを小分けで遡り、
最終行の前日比がNULLの場合はそのまま保存する。
同一日付の最新 `ready` 版と内容digest・計算式版が完全一致する場合は再保存を行わない。
また、各 `snapshot_date` の保持世代は最新＋直前障害復旧用の **2世代** とし、`daily.yml` / `misc_batch.yml` 上で
`SCREENING_AUTO_PRUNE_ENABLED=1` と `SCREENING_PRUNE_ARCHIVE_DIR` を有効化して継続運用する。
自動削除時は削除対象を事前に gzip JSONL + SHA-256 へ退避し、全件デコード＆`content_digest` 検証に成功した場合のみ
`DELETE` を実行する（退避先未設定・バックアップ/検証失敗時は削除を中止）。退避ファイルは GitHub Actions Artifact
として 90 日間クラウド保存され、Mac の起動状態に依存しない。
部分再計算（`rebuild_codes`）では、`source_series_revision` を除く実質データ列に変化がある過去週だけを再公開する。

### ストレージ保持契約と容量・RU監視

TiDB Starter無料枠（5.00 GiB / 50M RU）を維持するため、`price_source_snapshots` の日次自動整理は
現時点では保留（`PRICE_SNAPSHOT_AUTO_PRUNE_ENABLED` は既定無効）とする。
自動整理は必ずSQL側の読取上限（`read_limit`）と書込上限（`max_delete`）を設け、全件読取を行わない。
行数に依存せず、取得目的（`purpose`）・`split_events`・`official_window`・期間幅（21日超）・参照関係（`original_id`）・
保留/修復中状態・判定不能データ（展開不能・NULL日付等）を保護対象とし、`legacy` / `official_document` / `jquants` /
`split_adjusted` とともに保持する。
`db_storage_maintenance.py` は以下を担当する。
- 容量・RU監視と自動制御（`--audit` / `--check-guard`）：DB論理サイズ（`LIMIT 20` サーバー内 `OCTET_LENGTH` 集計で Egress 極小）、固定係数(1.39x)による参考推計値、TiDB管理画面の実測値（`TIDB_CONSOLE_ACTUAL_GIB` 等）を明確に区別。容量 4.25 GiB 以上／月間RU予測 4,000 万以上で警告、容量 4.50 GiB 以上／月間RU予測 4,500 万以上で `allow_non_essential=false` とし、`daily_run.py`（`money_flow` / `events` / `edinet_business`）および `misc_batch.yml`（`financials_edinet` / `theme_master` / `company_profile` / `--refresh-pending`）の非必須処理を自動保留して本人承認を要求する。
- 復元可能バックアップ＆全件検証（`--backup-dir`）：Git管理外の専用新規ディレクトリへ退避（上書き禁止）し、先頭サンプリングなしで全件のSHA-256、Base64/zlib/JSON展開、`content_digest`・ID完全一致、隔離SQLite環境への全件復元試験を実行。
- 安全切替（`--compact-screening --verified-backup-dir`）：検証済みバックアップ必須・削除対象を検証済みIDに限定・名前付きロックと同時更新検知付きで新表へ切替え、旧テーブルは `screening_snapshots_archive_*` として保持（自動DROP禁止）。機能検証後に `--drop-archive-table ... --confirm-verified` で明示削除する。

### 株式分割・併合に関する稼働構成

2026-11-22から、公式台帳 `corporate_actions` は `action_id` を主キーとし、同日の別事象を
別行で保持する。現在の採用結果は同表、改訂は `corporate_action_history`、取得元ごとの
全観測は `corporate_action_observations` に分離する。当時値と調整済み値は `daily_prices`、公開状態は
`price_adjustment_state`、公開ビューは `price_history` である。価格・EPS・BPS・DPSの係数は
`price_adjustments.py` の `Action` からのみ求め、画面は追加補正しない。

EDINETのEPS/BPS原本は `per_share_fact_versions`、同じ権利digestへの派生値は
`per_share_fact_projections` に保存する。純利益または純資産を1株値で割った逆算株式数と
現在株式数、公式権利の連続suffixを照合し、一意に決まらない原本は `needs_review` のままとする。
公開価格へEPS/BPS・配当を結合する経済キーは `action_digest` とする。
各入力の `target_basis_date` は監査用に残すが、間に権利事象がなくdigestが同一なら日付差だけで入力値を落とさない。
平均株式数と現在株式数は自己株式取得等で通常ずれるため、全派生処理で15%以内を同じ株式分割基準とし、
1:2分割等の明確な基準違いだけを保留する。
配当は `dividend_notices` の中間・期末等を個別に正規化し、`dividend_events` を経て
`dividend_annual_normalized` で年度合計する。現在の理論株価と個別画面が読む価値指標の正本は
`valuation_metrics_current` は現在の価格版・digest・基準日を転記し、Webは3項目が公開価格と一致する
最新の出力行だけを使う。入力のEPS/BPS・配当はdigestで結び、入力側の基準日差は除外理由にしない。
旧読取先の `stock_fundamentals` には移行互換用のPER/PBR/利回り/時価総額だけを投影し、
Yahoo原本のEPS/BPS/DPSは上書きしない。
権利落ち前に、公表済みの将来分割を織り込んだ予想DPSが出る場合は、XBRL値だけで
分割前基準へ逆変換しない。権利落ちまで `needs_review` とし、株価と基準が異なる数値を公開しない。
また、比率が同じで公表日・基準日だけが後から補完された場合、OHLCVは保留・再補正せず、
価格状態のdigestだけを更新してEPS/BPS/DPS/valuationを再生成する。

権利イベントの恒久的な契約は次のとおり。

- 公式イベントは価格変動から創作せず、価格・EPS・BPS・DPS・保有単価が同じ台帳を参照する。
- 同一経済イベントをJPX、TDnet、J-Quantsで観測しても一つの `action_id` に解決し、各観測は履歴へ残す。
  一方、同じ銘柄・同じ権利落ち日に別の権利がある場合は別 `action_id` とする。
- 原本値に反映済みのイベントID集合と、今回適用したイベントID集合を保存し、補正済み値へ再度係数を掛けない。
- 係数は `Decimal` で公式台帳から毎回再計算する。保存列も計算精度を失わない桁数にし、整数・floatへ丸めない。
- 台帳訂正でdigestが変わったら、価格、一株指標、配当、valuation、通知、AIファンドを同じdigestへ再生成する。

### 対象銘柄集合と失敗キュー

「JPXに株式として掲載」と「このアプリで価格監査・採点できる普通株」は同義ではない。
J-Quants公式価格の対象外であるTOKYO PRO MARKETを通常のJ-Quants照合失敗として再試行し続けてはならない。
市場・商品区分・上場状態から、価格取得対象、公式監査対象、予想指標採点対象をそれぞれ明示的に判定し、
対象外は `not_applicable` とする。対象外銘柄が通常市場の `held` 修復キューを枯渇させないよう、
キューは対象集合、ウォッチリスト、未試行時刻、再試行上限で優先制御する。

### DB変更時の完了チェック

- 後方互換のDDL、既存行のバックフィル、再実行、読取先だけを戻す復旧手順を用意する。
- 取得原本→解決済み正本→派生値→公開ビュー→画面の各境界で件数・NULL・版一致を確認する。
- 分割なし、単回、複数回、同日複数、訂正、取消、将来予定、取得元ですでに遡及修正済みをテストする。
- 新規上場、上場廃止、対象外市場、データ0件、取得失敗を別状態として確認する。
- 全テスト、実DB不変条件、PC/スマホ表示、本番 `/health` と対象APIを確認し、結果を完了報告へ残す。

## エントリーポイント

**Webサイト**: Render.com（`render.yaml`）の `kabushiki-tracker`（`gunicorn app:app`・常駐）のみ。

**定期時刻はすべて Cloudflare Scheduler、実処理は GitHub Actions**
（Render無料プランはcron非対応。GitHub Actions自身のcronは使わない）:

| ワークフロー | スケジュール(JST) | コマンド | 役割 |
|---|---|---|---|
| daily.yml | 平日16:05 メイン（Cloudflare一次便） | `python daily_run.py --scheduled-for ...` | 日次バッチ本体（価格→指標→ランキング→開示→AI調査→レポート保存） |
| daily.yml | 平日18:00 同日リトライ（Cloudflare） | 同上 | 16:05便が未完了の時だけ再実行。daily_run側の重複ガードで完了済みならスキップ |
| daily.yml | 平日19:00 YouTube日次 | `python youtube_insights.py --daily` | YouTube日次巡回後、レポートを再生成（確定状態は変更しない） |
| daily.yml | 平日20:30 イブニング便 | `python daily_run.py --evening` | 夜間開示回収→権利台帳再解決→財務・配当更新→日次レポート確定版→旧LINE有効時のみ通知→AIファンド意思決定 |
| price_alerts.yml | 毎日7:30 | `python price_alerts.py --migrate --send` | 旧LINE有効時のみ前営業日の終値で到達した価格リマインダーを通知（金曜分は土曜朝） |
| misc_batch.yml | ~~毎日23:45~~ **一時停止中** | `python edinet_texts.py --all` | EDINET本文ドリップ（`if:false`。財務キャッチアップ中は枠譲渡） |
| misc_batch.yml | ~~毎日23:45~~ **一時停止中** | `python edinet_segments.py --all` | 事業セグメント時系列（`if:false`。同上） |
| misc_batch.yml | 毎日**00:30 JST** | `price_pipeline --sync-actions --audit --defer-derived` → `financials_edinet.py` → 正規化モジュール → `price_pipeline --refresh-pending` | 権利・価格を先に確定し、EDINET更新後にEPS/BPS→予想→DPS→valuationを同じdigestで再生成。未処理の価格系列がある場合だけ他の指標を更新 |
| misc_batch.yml | 5/15/25日 6:00 | `python fund_watch.py` | ファンド月次レポート取込 |
| misc_batch.yml | 日曜 22:00 | `python youtube_insights.py` | YouTube株動画の週次巡回（Gemini動画理解→構造化→週次サマリー→/youtube→旧LINE有効時のみ通知） |
| misc_batch.yml | 月曜 5:30 | `python youtube_insights.py --weekly-recovery` | 週報の生成/旧LINE有効時の送信漏れを自動救済。`notified_at` により二重通知なし |
| retry_failed_batch.yml | （失敗・キャンセル時に自動発火） | `gh run rerun` | **ランナー割当失敗やタイムアウト時の救済**。`run_attempt==1` の時だけ再実行するので無限リトライにならない |

**GitHub Actions cron は使用しない**: 発火が数十分〜数時間遅延した実績（7時間超）があるため、
Cloudflare Cronから16:05 JSTに起動し、同日18:00に未完了だけ再実行する。`scheduled_for` のJST日付を
処理対象日の正本にするため、GitHubランナーの割当が遅れても対象日は変わらない。通常便が16時前に遅延到着した場合も、価格のMAX日付ではなく
公式取引カレンダーの直前営業日を処理する。欠損日は `daily.yml` の `catch_up` + `target_date` で同じ経路を強制救済する。
`batch_dates.py` をJST・対象日の共通ルールとする。週報は実行ホストのTZではなくJSTの直近日曜、YouTube日次はDBの最新営業日を使う。
daily_run.py には (a)対象営業日ごとの確定状態（`daily_reports.completed_at`）による重複実行ガードと
(b)休場日・古い価格ガード（次回バッチ開始後に当日価格がなければ後段をスキップ）が入っている。
過去全期間の価格整合性監査・保留銘柄修復は00:30のメンテナンス末尾へ分離し、15分・40銘柄上限で
翌日へ継続する。当日便が過去修復で止まり、当日の指標・ランキングを作れない構造にはしない。

**取引カレンダーの正本（2026-09-22障害後に再設計）**: `trading_calendar` はJ-Quants公式の
休日区分（`master.update_trading_calendar`）を過去〜契約範囲まで採用し、それより先（無料枠の
窓外）はJPX公式サイトの「休業日一覧」（`jpx_calendar.py`。翌々年末まで掲載）で平日と祝日を埋める。
HolDiv 0・3=休場、1・2=営業日（3=祝日取引ありの日で株式は休場。旧実装はこれを営業日として誤登録
しており、2025-09-23等24日分の原因だった）。daily_run.pyの休場判定（`_calendar_status`）は
「営業日／休場／未登録」の3状態を返し、未登録を営業日扱いしない（未登録のまま処理を進めると
「営業日なのに価格0件」を誤検知する＝2026-09-22の障害）。価格データの有無で`trading_calendar`を
上書きする処理は廃止した（Yahooは休場日にもstale値の「幽霊行」を返すことがあり、公式休場日を
Yahooで覆すのは危険なため）。`master.calendar_lookahead_days()` が今日から連続何日分カレンダーが
埋まっているかを数え、`CALENDAR_MIN_LOOKAHEAD_DAYS`(180日)を割り込んだらdaily_runを失敗させる
（JPXページの構造変更で未来分の取り込みが止まったことに早期に気づくため）。
速報保存と確定版を区別し、営業日に価格・主要指標・ランキング・対象日の市況サマリー・確定版のいずれかが作れなければ
非ゼロ終了として自動再試行へ回す（補助データ取得失敗はログに残し、主処理は継続）。

**ジョブがそもそも起動しない失敗**: `The job was not acquired by Runner of type hosted even after
multiple attempts`（GitHub側のホストランナー割当失敗）は、ログすら残らず全ジョブが cancelled になる。
misc_batch は1日1回の巡回枠（EDINET 100件/日・会社概要 150件/日）なので
1回落ちるとその日の枠が丸ごと消える。cron を増やす方式は正常日にも二重実行してみんかぶ/IFISへ
余計なアクセスをかけるため、**失敗時のみ発火する `retry_failed_batch.yml`** で救済する。
`gh run rerun --failed` は元のイベントペイロード（`github.event.schedule`）を保持するため、
落ちた便に対応する正しいステップだけが再実行される。

## 日次バッチのパイプライン順序（daily_run.py）

依存関係があるので順序を崩さないこと:

1. 主要指数更新 (`market_indices`)
2. 銘柄マスタ (`master`) → **東証上場履歴の新規銘柄** (`stock_listings`) → **銘柄名の名寄せインデックス** (`stock_aliases`) → 取引カレンダー
3. **公式権利台帳更新** (`corporate_actions`) — JPX予定表・月報・TDnet本文。全体の取得失敗時は価格公開を次便へ持ち越す
4. 価格取得・正規化・公開 (`prices_yahoo` → `price_pipeline` → `price_store`) — 原本から当時値と分割調整済みOHLCVを銘柄別トランザクションで更新し、台帳との整合性を検査する
   - 全銘柄公開は銘柄ロックを保った16並列。workerごとにDB接続を1本だけ再利用する。公式照合値・無約定日・不一致状態は全銘柄分を先に一括読込し、銘柄ごとの重複DB照会と同一原本の二重保存を避ける
5. 【月曜のみ】配当 (`dividends`)・財務 (`financials`)・ファンダ (`fundamentals`)・TDnet短信の広域取込 (`financials_tdnet` 過去30日)
6. テーマスコア (`theme_score`)
7. PER/PBR等の最新値再計算 (`fundamentals.recompute_price_metrics`) → 現在価値指標の価格版追随
   (`valuation_metrics.refresh_valuation_prices`)。通常日は全件財務JOINをせず1回の集合UPDATE、
   action digest変更・未作成銘柄だけ `rebuild_valuation_metrics` で完全再生成する
8. テクニカル指標 (`compute_price_stats`) → `price_stats`
9. **理論株価** (`compute_theoretical`) — price_stats と stock_fundamentals に依存するため必ずその後
10. 週次スナップショット追記 (`compute_stats_history`) → `price_stats_history`（PIT計算原本）→ `screening_snapshots`（現在画面・バックテスト共通の完成版）
    - 全コードを計算し、品質検査を通過した後に同一トランザクションで `ready` にする。失敗時は直前の `ready` を読み続ける
11. スイング候補スコア → `swing_scores` テーブル保存 (`swing_scorer`。/swing ページで表示)
12. ランキング (`rankings`)・資金フロー週次集計 (`money_flow`)
13. 適時開示 (`disclosures`) — 重いAI調査より先に実行（timeout時も当日開示を確保）
14. 変動要因AI調査 (`event_researcher`)
15. EDINET有報の事業内容 増分 (`edinet_business`)
16. 日次レポート生成・保存 (`daily_report.save_report`) — 全データが揃った最後
※ 20:30のイブニング便（`daily_run.py --evening`）が 13 と 16 を再実行し夜間開示を反映した確定版にする

## モジュール一覧（リポジトリルート＝すべて現役）

### 基盤
- `config.py` — DB接続・bulk_upsert・APIキー・理論株価の係数テーブル。**設定値は必ずここに置く**
  - `with db() as cur:` — 例外時も必ずrollback+closeする接続。**app.py（常駐プロセス）の新規コードはこちらを使う**。`get_conn()`は自前でclose管理する既存コード・バッチ用
- `batch_dates.py` — GitHub Actionsの遅延・UTCホスト差を吸収するJST時刻、直近日曜、イブニング対象営業日の共通ルール
- `render.yaml` — Render.com のWebサービス定義（定期処理は持たない）。デプロイ用livenessは
  DB非依存の `/health/live`、DBを含むreadinessは `/health` と分離する
- `infra/cloudflare-scheduler/` — 本番の一次スケジューラ。JST実行表を1本のCloudflare Cronに集約し、GitHub Actionsを起動

### データ取得
- `master.py` — 銘柄マスタ・取引カレンダー（J-Quants）
- `stock_listings.py` — 東証上場日の公式履歴。初回はJPXデータポータル「企業・銘柄」の
  全件CSV（`東証上場日`）を `--csv` で一括投入し、以後はJPX「新規上場会社情報」を
  日次取得して上場日到来済みの普通株を追記する。JPX CSVの5文字コード末尾0を落として
  アプリの4文字コードへ正規化する。現在マスタへ上場日を上書きせず、再上場に備えて
  `stock_listing_history` に根拠URL・観測日・原本ハッシュとともに保存する。
- `stock_aliases.py` — **銘柄名の名寄せインデックス（2026-07新設）**。マスタの正式表記は英字社名が
  全角（例: 7735=ＳＣＲＥＥＮホールディングス）だが、AI要約・ニュース・YouTube書き起こしは
  読み（スクリーンホールディングス）や略称（スクリーンHD）で書くため、字面一致では社名→コードが
  解決できずリンクが張られなかった。**EDINETコードリスト（金融庁・公式ZIP／キー不要）の
  「提出者名（ヨミ）」を一次ソース**に、正式名・英語名も加えて `stock_aliases` を構築する。
  正規化: NFKC（全角英数→半角）→大文字化→法人格除去→記号・長音除去。tier1=正式名/読み、
  tier2=接尾辞（ホールディングス/グループ等）省略形。**引く側は一意に定まる時だけ採用**し
  「フジ」等の曖昧な別名では誤リンクさせない。更新は**追記型**（社名変更後も旧社名で引ける。
  正規化ルールを変えた時のみ `python stock_aliases.py --rebuild`）。
  利用側: `youtube_insights._resolve_code` / `/api/search`
- `prices_yahoo.py` — 日次価格（Yahoo Finance chart API・並列）。DB全体のMAX日付だけに依存せず、
  **直近14日を全銘柄で毎回再取得・UPSERT**して、数日停止と途中終了（一部銘柄だけ最新）の両方を自己修復する。
  公式営業日の価格件数が有効銘柄の90%未満なら成功扱いにせず次便へ再試行する。大引けデータ確定前の手動救済は
  `batch_dates.price_fetch_end_date` により前日までに限定し、Yahooが`period2`境界より後の足を返しても
  レスポンス側で要求範囲外を除外して当日の未確定日足を保存しない
- `corporate_actions.py` — JPX予定表（権利落ち日）、月報（確定比率）、TDnet本文（直近の比率・訂正・取消）を公式台帳へ取り込む。PDF/XLS原本も保持。予定表の掲載期間を過ぎた提供元候補も、保存済み公式開示の基準日と公式カレンダーで検証する。TDnetの短期URL失効時はJPXの同じ開示番号へ切り替える。
- `price_adjustments.py` — Decimalによる価格・株数係数と基準判定。隣接日の値動きではなく、同日の公式当時値と提供値を比較。価格と出来高を別々に判定し、配当込みadjcloseは使わない。
- `price_pipeline.py` — 唯一の価格公開経路。台帳変更・分割・取消・失敗時は過去を取り直して再生成。曖昧なものは保留。初回移行は `--migrate` → `--sync-actions --history` → `--check` → `per_share_metrics.py` → `forecast_metrics.py` → `dividend_metrics.py` → `valuation_metrics.py`。価格が実際に不一致の銘柄だけ `--repair --codes ...` する。`--migrate` は旧 `(code,ex_date)` PKに `action_id` をバッフィルする。TiDBのクラスタ化主キーは直接DROPせず、新表へ全件コピーして件数検証後に原子的RENAME、旧表を `corporate_actions_legacy_pk` として保持する。同時に `adj_factor` を `DECIMAL(28,18)` へ拡幅する。旧行と価格原本は削除しない。
- `price_store.py` — 原本保存・互換マイグレーション・銘柄別の原子的公開。`daily_prices` は当時値と調整済み値を分離して保持し、分析・チャートは **`price_history`**、指標は **`price_stats_current`**、週次指標は **`price_stats_history_current`** を読む。系列再生成時に週次指標・テーマ指数も再計算する。約定再現など当時値が必要な箇所は `raw_price_history` を明示する。WebからDDLは実行しない。
- 全期間の価格整合性検査は、実施済み権利の係数を適用する銘柄だけをPythonへ読み込む。係数が1の銘柄はDB内で全行を同じ許容差で検査し、保留対象コードを返す。
- `price_verification.py` — J-Quants Freeを12週＋安全余裕1日後に照合。V2のfrom/to・全ページ対応、DBによる全プロセス共通の呼出間隔、処理済み日・不一致の再試行を管理。価格・出来高の調整前後のOHLCV全項目を照合し、判定結果を一括保存する。429の待機期限も全プロセスで共有する。夜間00:30のmisc_batchが毎日実行。初期移行の参照日は日付指定で全銘柄を取得する。
- `splits.py` — 既存CLIの互換窓口。旧処理・旧バックフィルは `archive/splits_legacy_2026_07.py` / `archive/split_backfill_legacy_2026_07.py` に保管。
- `ai_fund_adjustments.py` — 模擬運用の保有株数・取得単価・未約定注文を同じ公式イベントで補正。適用台帳で二重処理を防止し、約定原本・現金は変更しない。端株・ライツ・適用済み情報の訂正は要確認として評価を止める。
- `dividends.py` — Yahooの権利落ち配当イベント原本。正式DPSの取得元にはせず、TDnet通知の株数基準照合に使う。
- `per_share_metrics.py` — EDINET年次EPS/BPSを不変の公表版として取り込み、逆算株式数と公式権利suffixが一意に整合する場合だけ同一digestへ投影。入力不足・複数候補はNULLと理由を保存する。
- `dividend_metrics.py` — TDnet短信XBRLの配当コンテキスを年額に潰さず保存。各コンポーネントを正規化後に年額へ合計する。
- `valuation_metrics.py` — 公開価格と同じdigestへ正規化済みのEPS/BPS/予想DPSだけでPER/PBR/配当利回り/時価総額を作る。入力基準日は監査情報で、digestが同じなら日付差で値を落とさない。出力には現在の価格版・digest・基準日を転記する。通常の日次価格更新は既存の検証済み入力を集合UPDATEで価格版へ追随させ、digest変更時だけ完全再生成する。復旧は読取先を旧 `stock_fundamentals` へ戻せるだけで可能で、原本表のロールバックは不要。
- `financials_store.py` — 財務実績の取得元保存とcanonical統合。`financials` は互換読取モデルとして維持し、
  TDnetは非NULL値だけ更新、YahooはNULLだけ補完、EDINETは同一年度の既存項目と整合する行のNULLだけ補完する。
  取得元の部分レスポンスで高優先値を消さない。初回DDLはバッチ実行時の `ensure_source_tables`。
- `financials.py` — Yahoo Finance の損益/BS（crumb方式）。**穴埋め専用フォールバック**:
  レスポンスは `financials_yahoo_source` に保存し、canonicalは全項目で既存値を優先してNULLだけ埋める。
  Yahooが項目の無い年度を部分行で返しても、TDnet/EDINET値をNULLで消さない。
- `financials_tdnet.py` — TDnet決算短信XBRL(サマリー)から実績+会社予想を取得（financialsに未来日付期=予想として入る）。
  実績原本は `financials_tdnet_source` に開示日付きで保存。canonicalは取得値が非NULLのセルだけ更新する。
  kabutanがデータセンターIP遮断のため公式一次データに置換(2026-07)。`import_recent(days)` で直近短信を取込。
  earnings_refresh から呼ばれ、detect_revisions が上方/下方修正を検知。旧 `financials_kabutan.py` は archive/ へ
- `forecast_metrics.py` — `financials_forecast` の会社予想純利益から予想EPS・予想ROEを
  固定式で再生成する。予想EPS=`予想純利益÷(直近実績純利益÷同じdigestへ正規化した実績EPS)`、
  予想ROE=`予想EPS÷同じdigestへ正規化した実績BPS`。canonical自己資本は通貨・連結範囲の異常検知に
  だけ使い、計算分母にはしない。取得元による式の切替やYahoo予想EPSの混用はせず、入力不足は
  NULLと理由を保存する。採点対象はJPX公式履歴に載る上場中の国内普通株だけ。
  `quality_status/quality_flags` に会社予想なし、債務超過、実績値不整合、株数基準15%超乖離、
  使用fact IDとaction digestを保存し、`verified` 以外を採点へ渡さない。TDnet予想更新直後は該当銘柄だけ、
  00:30のEDINET保守後は全件を再計算する。
- `financials_edinet.py` — **EDINET公式有報XBRL（edinetdb.jp経由）を1コールで2役**:
  **(1) 過去業績の欠損を穴埋め**: 既存の重複項目が整合する年度だけ、有報値でNULLを補完。
  edinetdb.jpの概念選択に連結/単体の取り違えが実在するため、非NULL値の一律上書きは禁止。
  EDINETの円単位生値を百万円に丸めてTDnet由来データと桁を揃える。`fiscal_year` を既存NULL行の
  `YEAR(period_end)` に対応させ既存行のみ更新（新しい期は作らない）。`normalize_zero_artifacts` で
  Yahoo由来の `op=0` 疑似欠損(rev>0)をNULLに戻して補完対象化。
  **(2) 有報の豊富な年次データを蓄積**: 同じレスポンスで返る損益内訳・CF・capex・R&D・従業員・給与・
  ガバナンス・持合い・TSR等（約60項目）を `financials_edinet_annual`（生値精密・EDINET権威データで全更新）へ。
  **年次・四半期の両対応**（`period=annual`/`quarterly_standalone`）。四半期は period_end 列が無いため
  `(会計年度, 四半期, 決算月)` から四半期末日を導出（`_q_end`）して既存Q行に対応。
  取得タスクの優先度（2026-07改）: **①年次未取得を時価総額大きい順（全銘柄の長期業績整備＝主目的）
  →②年次op欠損（穴埋め）→③四半期op欠損**。Yahooは日本株4年上限のため長期(15年)はEDINETのみ。
  edinetdb.jp無料枠100件/日の残数ヘッダで自動停止 → 期種別メタ（`financials_edinet_meta`/`_qmeta`）に取得済記録（90日周期で再取得）。
- `financials_view.py` — **業績時系列の統一アクセス層**。`annual_performance(codes)` は
  年度・項目単位でcanonicalと整合性検証済みEDINETを統合。業績カード、CAGR算出、銘柄詳細の年次財務がこれを通す。
  EDINET取得済みでも、まだ有報の無い最新TDnet年度を落とさない。IFRS/USGAAPは「経常利益」ではなく「税引前利益」を表示する。
  **枠集中のため edinet_texts/segments は一時停止中**（misc_batch.yml の `if: false`。キャッチアップ後に再開）
- `financial_metric_engine.py` — **年次実績指標の唯一の純粋計算実装**。ROE/ROA/利益率/自己資本比率/
  D/E/ROICと成長率を作り、式版と入力digestを付与する。年次実績の統合後に一度付与し、
  `compute_price_stats` / `fundamentals_ext` / 銘柄詳細 / PIT履歴はその値を使う。
- `earnings_calendar_jpx.py` — JPX公式「決算発表予定日」Excelを取込 → `earnings_schedule`（決算跨ぎ管理）
- `fundamentals.py` — PER/PBR/時価総額等 → `stock_fundamentals`
- `market_indices.py` — 海外・国内指数 → `market_index_prices`
- `edinet_texts.py` — EDINET有報の定性テキスト全17セクション → `edinet_text_blocks`（edinetdb.jp経由・10件/日制限）
  ＋取得試行 `edinet_text_meta`（edinet_code を解決できない銘柄=新形式コード/非EDINET等は`no_edinet_code`記録で30日間再スキャン防止。毎回755件をフルスキャンして28分浪費するのを回避）。
- `edinet_segments.py` — 事業セグメント別の売上・利益・構成比の時系列（約7年分）→ `company_segments`
  ＋取得状態 `company_segments_meta`（単一セグメント企業は404→`no_data`記録で再取得ループ防止）。
  80件/日ドリップ（未取得は時価総額の大きい順→90日周期で巡回更新）。edinetdb.jp無料枠100コール/日をtextsと分け合う。
  銘柄ページ「会社概要」内にセグメント構成バーとして表示（app.py `_build_stock_page`）
- `edinet_business.py` — **EDINET公式API直接**で有報「事業の内容」→ `stocks.business_description`（詳細な事業内容）。
  日次は増分（直近7日の提出分のみ→各社年1回自動更新）。初回は `--backfill` で過去380日を一括。要 `EDINET_API_KEY`（無料）
- `company_profile.py` — kabutan銘柄トップページから会社概要（簡単な事業内容）・会社サイト
  → `stocks.business_summary`/`stocks.website`。日次150件で未取得優先→古い順（約1ヶ月で全銘柄一巡）。
  **テーマタグ取得は2026-07廃止**（ユーザー指示・テーマは theme_master=みんかぶに一本化。kabutan_themesは更新停止・未参照）
- `analyst_consensus.py` — **アナリスト業績コンセンサス取得（2026-07新設・みんかぶ）**。
  /stock/<code>/analyst_consensus から目標株価(＋1週/1月/3月前の推移)・上昇余地・レーティング
  (強気買い/買い/中立/売り/強気売りの人数)・**今期のアナリスト予想 vs 会社予想**(売上/営業益/
  経常益/純益/EPS)を取得 → `analyst_consensus` テーブル。会社予想がコンセンサスを下回る
  ＝上方修正余地を定量化。時価総額大きい順に日次250件巡回(全体≒2週間で一巡・misc_batch)。
  UA判定あり(MINKABU_HEADERS)。取得失敗は既存維持。銘柄ページにコンセンサスカードを表示。
  **2026-11-10現在、GitHub=HTTP 405・Render=HTTP 403で自動取得を拒否されるため定期実行は停止中**。
  `misc_batch.yml` の手動 `job=consensus` は取得経路の再診断用に残す。
- `quarterly_consensus.py` — **四半期アナリストコンセンサス取得（2026-07新設・IFIS株予報）**。
  index.php?sa=report&bcode=<code> の「経常利益四半期進ちょく」表から、今期の四半期毎コンセンサス
  累計(1Q/2Q/3Q/通期・百万円)を取得 → `quarterly_consensus` テーブル(metric='ordinary')。
  四半期毎のアナリスト予想を無料提供するのはIFISのみ(みんかぶ/Yahoo/株探は通期のみ)。銘柄ページの
  今期進捗チャートに「四半期の目安(SBIの赤三角相当)」として表示。時価総額大きい順に日次60件巡回
  (≒月1周・misc_batch consensus便)。robots.txt尊重・間隔ランダム化・403で当日打ち切り。
  **2026-11-10現在、Render経由もHTTP 503のため、みんかぶ便と同様に定期実行は停止中**。
- `youtube_insights.py` — **YouTube株動画の週次巡回（2026-07新設）**。CHANNELS（ハンドル定義）→
  channel_id解決(HTMLのexternalId・DBキャッシュ) → 公式RSS(キー不要)で直近8日の新着 →
  **GeminiのYouTube動画理解**(URL直接渡し・無料枠の動画処理8h/日内)で各動画を構造化
  (マーケット/テーマ/言及銘柄+強弱/相場観) → 銘柄コードを `_resolve_code` で厳格解決 →
  週次サマリー(共通見解・複数言及銘柄・注目テーマ)を横断生成。
  → `youtube_channels`/`youtube_videos`/`youtube_weekly`。/youtube ページで表示。
  日曜22時JST週次(misc_batch.yml)。ライブ配信等はタイトルで除外。1回の分析上限 MAX_ANALYZE=12本。
  週次集約はJSON MIME固定＋形式不正時の再生成、LINEは一時エラー再試行。
  生成または送信失敗は非ゼロ終了でActionsに可視化し、月曜5:30に自動救済する。
  週キーはJSTの直近日曜、日次キーはDBの最新営業日とし、遅延実行で翌日の空レポートを作らない。
  - **`_resolve_code` の解決順**: ①名寄せ(`stock_aliases`。読み・略称に対応) →②Geminiのコードを
    正規化比較で検証 →③同じ集約対象の動画で解決済みのコード（集約AIのコード欠落を補う）
    →④社名の完全/前方一致 →⑤空（リンクなし）。**一意に定まらない時は必ず空**にして誤リンクを防ぐ
  - `python youtube_insights.py --reresolve` — 保存済み要約の社名→コードを現行ロジックで解き直す
    （Gemini不要）。名寄せ改善やマスタ社名変更を過去分へ反映する保守用。**解決済みコードを空に戻さない**
    （旧社名でのみ解けていたリンクを落とさないため）
- `fund_watch.py` — ファンド月次レポートPDF取込＋Gemini構造化抽出 → `fund_master`/`fund_reports`。FUND_DEFSの `url_mode` (template/scrape/direct) と `page_range` で各運用会社の方式差を吸収。定期便は確認済みの同一PDFの解析を省略し、`--force` で再解析できる。
- `disclosures.py` — TDnet適時開示の蓄積・分析 → `disclosures`/`market_summary`。タイトルからカテゴリ・ポジネガをルール分類（APIコストゼロ）。好材料（上方修正・増配等）はPDF本文をGeminiで読み修正理由＋関連テーマを抽出、テーマ経由で関連銘柄をサジェスト。業種・テーマ・開示動向から日次市況コメントも生成。**TDnetは約1ヶ月で消えるため毎日蓄積が必須**

### 計算・分析
- `quarter_analysis.py` — 四半期業績の決算評価を行う純粋ロジック。前年同期比から増収増益・増収減益・
  黒字転換・赤字縮小等を判定し、連続する四半期の営業増益率差から加速/減速も判定する。
  赤字・黒字転換時は率の比較を避ける。閾値は `config.QUARTER_MOMENTUM_THRESHOLD_PCT`
- `compute_price_stats.py` — テクニカル指標一式＋財務指標 → `price_stats`（現在値スナップショット）。
  財務は `_load_financials`（年次実績のみ=period_end<=今日で会社予想を除外）。
  `ord_margin` は低売上の研究開発企業で±100万%を超える実値があるため `DECIMAL(18,4)`（履歴表と同型）。
  計算窓と `updated_at` は実行ホストの日付ではなく `daily_prices` の最新営業日を基準にする。
  `fscore` = 当サイト版 Piotroski F-score（`_fscore_7`・7点。標準9項目のうち流動比率/希薄化はデータ未保持で除外し、
  総負債→自己資本比率改善・粗利率→営業利益率改善で代替。クオリティ・ファクター。詳細は docs/capital_gains_strategy_survey.md）
- `compute_stats_history.py` — 週次スナップショット → `price_stats_history`（PIT補正=期末+45日）。
  fscore も PIT（`_pit_fm`）で再現。式版変更時は全履歴を自動再生成する。各日の全行保存後に
  `screening_snapshot.py` を通して公開用の完成版を作る。`screening_metrics_current` は最新日の行だけを返す
  通常便の全銘柄価格は直近の対象日と最大500日の計算窓を含む範囲で読む。古い価格系列は修復対象の銘柄だけを読み、
  週の最終取引日は市場全体の公開価格から決める。バックフィルと式版変更時は従来の全価格期間を読む。
- `screening_snapshot.py` — 現在画面とバックテストの共通読取モデル。同じ指標定義・NULLルールでAPI行を作り、`ready` の完成版だけを返す。財務未取得は不合格(0)ではなくNULLとする。同一内容の再保存をスキップし、バックアップ完了後に環境変数で有効化した場合のみ各日付を最新＋直前復旧用の2世代に自動制限する
- `db_storage_maintenance.py` — TiDB無料枠(5.00 GiB / 50M RU)維持のための容量・RU監視（`--audit`）、Git管理外への上書き禁止バックアップ＆全件デコード・隔離SQLite復元検証（`--backup-dir`）、検証済みバックアップ必須・ロック付き・旧表アーカイブ保持の安全切替（`--compact-screening`）、明示アーカイブ削除（`--drop-archive-table --confirm-verified`）、読取・書込上限付きの日次原本整理（`--prune-price-snapshots`）を担当。`daily_run.py` 末尾から監視を実行する
- `compute_theoretical.py` — はっしゃん式理論株価 → `theoretical_values`。係数は config.py
- `theme_master.py` — **統一テーママスタ（みんかぶを正とする。2026-07再設計）**。
  minkabu.jp の全テーマ(~780)と**銘柄ごとの編集済み関連度(0-100)**を同期（kabutanと同じ
  ミンカブ・ジ・インフォノイド運営でテーマ体系は同一だが、関連度はみんかぶのみ公開）。
  tier: 関連度70+=3(コア)/50+=2(関連)。**集計(money_flow等)は tier>=2 のみ**。
  指数構成・IPO年度等の非テーマは除外フィルタ。みんかぶから消えて21日で自動archive。
  `theme_members.manual_lock`(pin3/pin2/pin1/exclude)は同期に常に勝つ（手動メンテ用）。
  日次で120テーマずつ古い順に巡回(全体≒週1周)・テーマ一覧は毎日取得し新テーマ即日検出。
  **アクセス注意**: minkabuはUA判定あり（Chrome風UAは503）。必ず `MINKABU_HEADERS`(Safari系UA+Referer)を使う。
  取得失敗時は既存データを維持する。HTTP 429、または一覧と構成銘柄で拒否応答が続く場合は
  当日の巡回を打ち切り、次の定期便で再開する。旧ヒューリスティック版(kabutanタグ+EDINET本文+Gemini)はgit履歴参照。
  **手動テーマ**: みんかぶに無いテーマは `MANUAL_THEMES`（宇宙開発・SaaS。origin='manual'・同期対象外・構成はpin固定）。
  **掲載枠指定(featured列)**: `LONGRUN_THEMES`(手動15件)→'long' / `WATCH_THEMES`(オーナー興味・手動)→'watch' に毎回同期。
  好調テーマは自動判定＋'pin'/'ban'で上書き。優先順: long > watch（同名はロングラン扱い）
- `theme_score.py` — テーマ別日次統計・過熱スコア → `theme_daily_stats`（全~1,100テーマ・2024-01〜）。
  ソースは統一テーママスタ（tier>=2・みんかぶ関連度60-100を加重に使用）。個別リターンは±25%に
  クリップ（新規上場初日等の異常値が指数を歪めない頑健化）。日次は増分計算（過去70日をロードし
  アンカー継続・派生値はレンジクリップして書込み）。全再計算 (`--all` または価格系列更新時) は
  10営業日ずつ価格を一括取得し、生統計と派生値の差分だけを保存する。
- `rankings.py` — 日次/週次ランキング → `rankings`
- `line_notify.py` — LINE Messaging API への汎用テキストpush（`push_text`/`is_configured`）。
  日次レポート完成通知のトランスポート。環境変数 `LINE_CHANNEL_ACCESS_TOKEN`/`LINE_USER_ID`、
  未設定なら送信スキップ（例外を出さない）。LINE初回設定手順は line_notify.py の docstring
  `retry_key` 指定時は `X-Line-Retry-Key` を付け、タイムアウト後の再送でも重複配信を防ぐ
- `watchlist_service.py` — ウォッチリストの複数リスト所属・価格通知設定・追加専用スキーマ移行。
  既存 `watchlist`/`stock_memos` を正として維持し、リスト削除時も銘柄・メモを残す。
  調査記録は1銘柄に複数保存し、見出し・参照URLを `stock_memo_sources` に付加する。
  本文・URL検証と追加/編集/削除を共通化し、本文と参照情報を同じトランザクションで保存する
- `watchlist_workspace.py` — ウォッチリストの読取モデル（リスト・銘柄・情報件数・価格通知の一括取得）。
  銘柄別の記録履歴と3年分のOHLCVをAPIへ提供。ローソク足のOHLCは既存adj_close/closeで
  分割調整基準を統一し、出来高は当日株数を表示。独自の分割推定・配当調整は行わない
- `templates/watchlist.html` / `static/watchlist.{css,js}` — PCは銘柄一覧と詳細の2列、スマホは縦配置。
  検索は大きなdialog内に候補を通常フローで表示し、親cardのoverflowで隠れない構造。
  新規登録時も見出し・参考URL・メモを同時保存し、銘柄と参考情報を同じトランザクションで作成する。
  初回確認は登録dialog内で行い、30日間の認証CookieとCSRFを更新してそのまま保存を続ける。
  登録途中の銘柄・所属・参考URL・メモはsessionStorageで復元する（パスコードは保存しない）。
  日/週/月足・期間・移動平均・出来高・拡大チャート、絞り込み/並べ替え/選択のURL保持を担当
- `templates/stock_notes.html` / `static/stock_notes.{css,js}` — ウォッチリストと銘柄詳細で共通の調査履歴。
  複数のメモ/X投稿/参考URL、全文展開、本文/見出し/URL検索、編集/削除、タブ内下書きを提供。
  状態はJSオブジェクト、下書きはsessionStorageで銘柄別に保持。保存失敗時も入力を残す
- `price_alerts.py` — 上値/下値の終値到達判定と翌朝LINE通知。到達イベントと送信バッチをDB保存し、
  日次バッチ再実行・朝便再試行を冪等化。株式分割後の旧設定は自動通知せず確認待ちにする
- `swing_scorer.py` — スイング候補スコア → `swing_scores`（/swing ページで表示）
  ※旧 `swing_notifier.py`（スイングのLINE通知）はテスト用途のみで廃止し archive/ へ移動（2026-07）
- `event_researcher.py` — 急騰急落銘柄の要因をニュース検索+Geminiで要約 → `price_events`。
  Phase1.5で `event_classifier` が理由を機械分類（`reason_category`）してからGeminiが要約＋残りの分類を補完
- `event_classifier.py` — 株価変動の「理由」を機械分類 → `price_events.reason_category`。
  自由文だけでは集計/持続日数分析/戦略検証ができないため14カテゴリのタクソノミーに分類。
  一次データ優先: ①開示由来(disclosures/forecast_revisions)で決算好感/失望・上方/下方修正・自社株買い・
  TOB・提携等を機械確定(信頼度high) ②テーマ物色/地合い連動/継続を theme_daily_stats/TOPIX/直近イベントで判定(med)
  ③残りはGeminiが構造化出力(【分類】)で補完。REASON_CATEGORIES が表示バッジ・集計の単一の真実
- `research_strategy.py` — event_researcher の調査対象選定・閾値＋ニュース取得(TDnet/kabutan/Google)＋Gemini要約
- ~~theme_report.py~~ — 旧テーマレポート（2026-07廃止→archive/。/report/<date>は/themesへリダイレクト）
- `daily_report.py` — 日次相場レポートHTML生成（app.py の /daily から利用）。結論→数字→資金フロー変化→
  騰落TOP5+理由+スパークライン→トリガー銘柄(基準は TRIGGER_DEFS)→好材料開示→ウォッチリスト。
  自己完結HTML（外部JS/CSSなし）なのでメール・LINE転送にも流用可能。
  `notify_report_ready(date)` = 確定版のLINE通知（リンクのみの最小通知。全文URLは `REPORT_BASE_URL` 環境変数、
  既定は `DEFAULT_REPORT_BASE_URL`）。`daily_reports.notified_at/notify_attempts/notify_error` で送信状態を保持し、
  同じ日を再実行しても二重送信しない。旧LINE有効時の鍵未設定・送信失敗は非ゼロ終了となりActionsの失敗時再試行対象になる。
  `completed_at` は速報版と確定版を区別する対象営業日単位の完了状態で、日時ログを完了判定には使わない。
  手動テスト: `python daily_report.py --save --notify` / 保存済み最新が未通知なら送信 `python daily_report.py --notify`
- `money_flow.py` — 資金フロー週次集計 → `money_flow_weekly`。テーマ(統一テーママスタ tier>=2)/業種/時価総額帯/スタイル別に
  週間売買代金シェアの対13週平均比（flow_ratio）・**Zスコア**（母数非依存の流入強度＝今週シェアが過去13週の
  変動幅の何σ分か。小グループの偶然のブレを排除）・騰落率中央値・上昇銘柄比率・対TOPIXを算出。
  **flow_class**で分類: inflow=買い優勢の流入 / dump=大商い×下落の投げ売り / outflow=流出 / neutral。
  毎回直近26週を再計算し、値の変化と対象から外れたグループを反映する。週キーはISO週の金曜日。
  ※売買代金だけでは「買われた」と「売られた」を区別できない → 表示(/flows・日次レポート)は
    「買い優勢の流入」と「投げ売り警戒」を分けて出す。テーマは規模足切り(100億+・8銘柄+)でノイズ除去
- `seed_themes.py` — テーママスタ・銘柄×テーマ関連の投入（テーマ追加時に再実行する保守スクリプト）
- `ai_fund.py` — AIファンドマネージャー（模擬運用・/aifundタブ）。元本1000万・常時8銘柄・100株単位・
  コスト0.1%/片道。**先読み防止が最重要**: イブニング便で意思決定(`decide`)→翌営業日の寄付で約定
  (`execute_orders`は決定日 >= 最新取引日の注文を約定させない)。ハイブリッド判断=定量6観点
  （モメンタム/押し目/ブレイク/割安成長/業績イベント/資金流入テーマ内の出遅れ=先回り材料）で候補約30銘柄
  →Geminiが売買と理由・シナリオを決定→ガードレール（8銘柄維持・予算60万〜250万・入替3/日・
  再購入7日禁止・-20%強制ロスカット・**先回り(予測)スタイルは最大2銘柄**・AI出力不足時は定量補完）。
  さらに毎晩: **投資基準を明文化して`ai_fund_policy`に日次蓄積**（前回基準+成績フィードバック+
  資金流入テーマを見て更新→次回プロンプトに注入する学習ループ）、**控え8銘柄を`ai_fund_bench`で別管理**
  （選定日終値からの騰落を計測・候補プールに合流して昇格可能）。NAVは終値評価で日次記録（ベンチ=1306）
- `import_sbi.py` — **SBI証券CSV明細の取込（2026-07新設・ローカル手動）**。保有証券一覧・約定履歴（cp932・多セクション・
  株/投信で列意味が異なる・新JPX英数字コード混在）を専用パーサで `my_holdings`（全置換）/`my_trades`（row_hashで冪等）へ。
  取込時にSBI表示合計との照合＋stocks未照合コード警告を出力。使い方: `python import_sbi.py SBI明細/<日付>/`。
  ※明細は個人の金融情報のため `SBI明細/` を .gitignore で除外
- `portfolio_analytics.py` — **ポートフォリオ分析の純ロジック層（2026-07新設）**。集中度(HHI)・テーマ/業種
  エクスポージャー・2軸ヘルスチェック（テクニカル×F-score／撤退は両方崩壊時のみ）・リスク指標（年率ボラ・
  ヒストリカルVaR95/99・最大DD・β vs TOPIX）・ストレステスト（現保有構成での過去最悪局面の再現＋β連動ショック）・
  `trade_summary`（約定履歴→移動平均取得原価法の実現損益・投資活動・初回購入日。窓外取得の売りは除外）・
  予想年間DPSと直近の権利落ち実績からの月別配当見込み。
  DB/HTMLに非依存（app.py が呼び出し `/portfolio` で描画）。numpy不使用（statistics/math のみ）

### Web (app.py — 単一ファイル約6200行)
セクション見出し（`# ═══` コメント）で区切られている。構成:
- インメモリキャッシュ `_get`/`_set`/`_bust_prefix`（TTL 1時間）
- `_BASE_CSS` / `_nav()` / `_page_html()` — 共通レイアウト（ダークテーマ）
- ページビルダー `_build_*_page()` 群 + ページ固有CSS/JS定数
- ルート定義はファイル末尾にまとまっている
- `/earnings` 決算プレビュー: 今後14日の発表予定（JPX）×進捗率の上振れ候補ピックアップ×想定インパクト
  （過去の決算級イベント日=|前日比|4%超×出来高3倍の反応統計によるシミュレーション。`_earnings_impact_stats`）。
  銘柄ページにも同素材の「決算プレビュー」カード（次回発表日・進捗率・想定インパクト）を表示。
  進捗率は ai_fund `_progress_batch` を共用。日付比較はJST(Python)側で行う（DBのCURDATE()はUTC）

| ルート | 内容 |
|---|---|
| `/` | ホーム（指数・注目銘柄） |
| `/stock/<code>` | 銘柄詳細（チャート・業績・理論株価・メモ）。四半期業績は単独3か月値をQ1〜Q4表示し、最新四半期の増収増益等の評価・加速/減速・前年同期比・利益率・会社予想進捗を結論カードで表示。グラフ横軸はQ×決算期の2段階層、比較表は指標×四半期の横持ち（スマホは最新列へ自動スクロール） |
| `/screen` + `/api/screen` | スクリーニング（条件stateはDOM非依存のJSオブジェクト `_cmin/_cmax/_cflg`）。`screening_snapshots` の最新 `ready` を読み、ライブ表を部分JOINしない。株価カードは表示範囲に近づいた時にチャートを描画する |
| `/api/period_stats` | 任意期間（days=N or from=日付）の騰落率・高安レンジ幅。スクリーニングの期間騰落条件📅で使用。バックテストでは期間条件は無視される |
| `/api/screen_asof` `/api/backtest` `/api/backtest_dates` | バックテスト（週次スナップショット、TOPIX ETF 1306がベンチマーク） |
| `/valuation` + `/api/theoretical/<code>` | 理論株価ランキング・個別シミュレーション |
| `/disclosures` | 適時開示（市況考察・好材料ハイライト・関連銘柄サジェスト・全開示一覧） |
| `/flows` | 資金フロー（テーマ/業種/規模/スタイル別の週次資金流入度ランキング・週切替可） |
| `/daily` `/daily/<date>` | 日次相場レポート（daily_report.py が生成する自己完結HTML・逆ピラミッド構成） |
| `/youtube` | YouTube週報（株系チャンネルの週次AI巡回。今週のまとめ＋動画別カード＋言及銘柄リンク） |
| `/funds` | ファンドウォッチ（複数ファンド共通銘柄ハイライト） |
| `/aifund` | AIファンド（模擬運用: 保有8銘柄・次の売買予定と理由・NAV vs TOPIX・売買履歴） |
| `/themes` | テーマ株一覧（みんかぶ全~1,150テーマ＋手動テーマ）。上部に3枠: **ロングランテーマ**（`LONGRUN_THEMES`=手動15件・構造テーマ・featured='long'）、**気になるテーマ**（`WATCH_THEMES`=オーナー興味の手動・featured='watch'。空なら非表示）、**好調テーマ10**（自動: 6銘柄+&時価総額1兆+足切り→大局スコア順。pin/banで上書き可）。どちらも1年指数ミニチャート付きカード。みんかぶに無い「宇宙開発」「SaaS」は`theme_master.MANUAL_THEMES`の手動キュレーション（origin='manual'・同期対象外）。一覧は**大局×短期の2軸スコア＋四象限判定**（主力トレンド/押し目/大局良好/一過性疑い/冷却）でデフォルト大局順。大局=1年・6ヶ月の対TOPIX超過×資金流入持続週数(26週)×高値圏×増益率中央値 |
| `/theme/<id>` | テーマ詳細（みんかぶ風・2026-07刷新。説明文＋前日/前月/前年比＋テーマ指数vsTOPIXチャート(期間切替)＋関連度バー・3ヶ月ミニチャート付き構成銘柄表＋周辺銘柄折りたたみ） |
| `/rankings` `/events` `/swing` | 各分析ページ（/report/<date>は/themesへリダイレクト） |
| `/watchlist` | PCは銘柄一覧＋大きな詳細パネル。リスト分類・絞り込み・並べ替え、終値/PER/PBR/配当利回り、日/週/月足＋出来高＋MA、銘柄ごとに複数のメモ/X投稿/参考URLを蓄積。上値/下値リマインダーと到達フラグも共用。閲覧は公開、変更は `WATCHLIST_PASSCODE`（未設定時は `PORTFOLIO_PASSCODE`）とCSRF検証で保護 |
| `/api/watchlist/memos/<code>` `/api/watchlist/chart/<code>` | 共通メモの全履歴（URL/見出し含む・no-store）と分割調整済み3年分OHLCV。選択銘柄だけを遅延取得。チャートは既存の1時間キャッシュを利用 |
| `/watchlist/access` `/watchlist/login` | 編集状態とCSRFをno-storeで取得。初回のパスコード確認はJSONでも受け付け、登録画面を離れずに保存できる。未認証のJSON書込は401、古いCSRFは403で復旧方法を返す |
| `/portfolio` (+ `/portfolio/login` `/portfolio/logout`) | ポートフォリオ（SBI証券の保有/約定を取込表示）。概要サマリーを常時表示し、**資産・配当／診断・リスク／保有銘柄／取引履歴**の4ビューで既存情報を整理。総資産・含み損益・**実現損益（取引履歴から）**・銘柄別ヒートマップ/口座別/業種別の切替式資産構成・年間/月別/銘柄別の配当見込み・集中度HHI・テーマ/業種エクスポージャー・2軸ヘルスチェック・リスク指標/ストレステスト・**取引履歴＆実現損益**。ヒートマップ内は文字サイズを拡大し、投信は短縮表示（正式名はホバー）を使用。月別配当は予想年間DPSを直近の権利落ち実績パターンへ配分（支払月とは区別）。**評価額は当社の日次終値ベースで毎日自動更新**（SBI明細は取得単価・保有構成の取込元＝随時でOK。投信のみSBI値）。**個人情報のため `PORTFOLIO_PASSCODE`(env) の簡易Cookie認証で保護**、未設定時OFF。データ投入は `import_sbi.py`（ローカル手動）、分析は `portfolio_analytics.py` |
| `/api/chart_grid` `/api/search` `/health` | 補助API |

## 新サイトの通知・資料用テーブル（旧TiDBとは独立）

| テーブル | 役割 |
|---|---|
| review_delivery58 | 新サイトD1。k主キー、bodyはJSON。保留、受付記録、日次送信位置、価格到達済みID、見出し週報。公開完了・復旧の両経路で同じ送信IDを使う。スキーマ変更なし。初回は新サイト側のline58.sqlだけを適用。 |
| 新サイト trial_analysis_page / trial_signal_page | 拡張行の添字30は財務指標・基準期・資料・進捗。既存行は従来通り。新しいテーブル・移行SQLなし。 |
| review_delivery58 の gen60: 接頭辞（新サイト導入用） | 既存の通知キーと分離。各月報・模擬運用・日報・週報の最新と日付別、動画IDごとの分析を保持。比較更新と世代保存は同一バッチ。同じ動画集合の再保存は暫定版から横断分析への更新のみ。 |

## DBテーブル（stock_tracker）

| 分類 | テーブル | 内容・更新元 |
|---|---|---|
| 新サイト独立D1 | `review_delivery58` | market80: 接頭辞で既存送信と分離。slot＝実行印、basis＝権利・予想・補完、history＝更新履歴、日付＝開示要約・騰落率・上昇銘柄比率・市況。版の一致を条件に保存。旧DBの移行なし。 |
| マスタ | `stocks` `markets` `sectors` `trading_calendar` | master.py |
| マスタ履歴 | `stock_listing_history` | stock_listings.py（JPX全件CSVで初期化、JPX新規上場一覧を日次追記。上場日・上場廃止日・出典・原本ハッシュ） |
| マスタ | `stock_aliases` | stock_aliases.py（社名の読み・別名→コード。EDINET公式コードリストの「提出者名（ヨミ）」＋正式名/英語名。日次バッチのマスタ更新直後に追記更新） |
| 価格 | `daily_prices` | price_pipeline（当時値OHLCV＋調整済みOHLCV・基準・公開版） |
| 価格・ビュー | `price_history` / `raw_price_history` | 公開可の系列だけを提供。前者は調整済み、後者は当時値。画面側で追加補正しない |
| 価格 | `price_source_snapshots` | 取得原本・公式文書・移行前の旧系列（圧縮・ハッシュ保存） |
| 価格 | `corporate_actions` / `corporate_action_history` / `corporate_action_observations` | `action_id`単位の公式権利台帳、改訂履歴、JPX/TDnet/J-Quantsごとの観測原本。同日複数事象を保持 |
| 価格 | `price_adjustment_state` | 銘柄別の公開版・`action_digest`・価格日・`target_basis_date`・保留理由 |
| 価格・運用 | `price_official_checks` / `price_sync_state` | J-Quants公式当時値・照合結果・再開位置・共有レート制限。キャッシュ世代は `publication_generation` と `valuation_publication_generation` に分ける。`nightly_derived_prices_revision` は夜間の価格依存指標を全件更新できた系列版で、初回の正常完了時に作成 |
| 価格 | `stock_splits` | 旧CLIとの互換投影。現役の価格判断・通知はcorporate_actionsを使用 |
| AIファンド | `ai_fund_action_applications` | 保有・未約定注文への権利適用履歴（ai_fund_adjustments。模擬運用の単位を維持） |
| 価格 | `market_index_prices` | market_indices.py |
| 財務 | `financials` | canonical互換読取モデル。TDnet非NULL更新→整合性検証済みEDINETの欠損補完→Yahoo欠損補完。未来日付の期は会社予想 |
| 財務原本 | `financials_yahoo_source` `financials_tdnet_source` | Yahoo取得値とTDnet開示別実績。低優先ソースによるcanonicalのNULL上書きを防ぎ、追跡可能にする |
| 財務 | `financials_edinet_annual` `financials_edinet_quarterly` | financials_edinet.py（有報の豊富な年次/四半期データ約60項目・生値精密） |
| 財務 | `financials_edinet_meta` `financials_edinet_qmeta` | financials_edinet.py（年次/四半期の取得済メタ・90日周期で再取得） |
| 財務 | `financials_forecast` `dividends` `stock_fundamentals` | 各取得モジュール |
| 1株原本・派生 | `per_share_fact_versions` / `per_share_fact_projections` | per_share_metrics.py（EDINET EPS/BPS原本の版と、公式台帳の未反映事象だけを1度適用したdigest別派生値） |
| 配当原本・派生 | `dividend_notices` / `dividend_events` / `dividend_annual_normalized` | dividend_metrics.py（TDnetの中間・期末・年額通知を分離保存し、通知単位で正規化後に年度合計） |
| 財務派生 | `forecast_metrics` | forecast_metrics.py（`per_share_fact_projections`の検証済みEPS/BPSと会社予想純利益から、単一固定式で予想EPS/ROEを再生成。TOKYO PRO MARKETは`not_applicable`） |
| 現在価値指標 | `valuation_metrics_current` | valuation_metrics.py（入力はaction digestで結合し、出力は現在のprice version/action digest/target basisを持つEPS/BPS/DPS/PER/PBR/利回り/時価総額） |
| 再計算・適用範囲 | `corporate_action_projection_state` / `data_coverage_state` | consumerごとの必要/completed digestと、新規上場待ち・対象外市場・品質保留を欠損と区別 |
| 指標 | `price_stats` / `price_stats_current` | compute_price_stats（52週・年初来の高安も同一読取で集計。最新値と元の価格版。参照ビューは公開価格と版が一致する指標だけを返す） |
| 指標 | `price_stats_history` / `price_stats_history_current` / `screening_metrics_current` | compute_stats_history.py（週次PIT履歴・価格版整合ビュー・最新完成行ビュー。式版を保存） |
| スクリーニング公開版 | `screening_snapshots` | screening_snapshot.py / compute_stats_history.py（日付・内容digest・式版・品質件数・圧縮済み共通API行。最新日はready索引から取得。日付・版IDを応答と一緒にキャッシュ。全1行を原子的に保存し、`ready`のみ公開。失敗時は前回版を維持） |
| 指標 | `stock_metrics_history` | 旧方式（archive/compute_metrics_history.py）。現役コードから参照なし・更新停止 |
| 分析 | `theoretical_values` | compute_theoretical.py |
| 分析 | `rankings` `swing_scores` `price_events` | 各計算モジュール |
| テーマ | `themes` `theme_members` | **theme_master.py（統一テーママスタ＝みんかぶ全~780テーマ×編集済み関連度）**。集計は tier>=2 のみ |
| テーマ | `theme_daily_stats` | theme_score.py（テーマ指数・過熱スコア。theme_id=themes.id・みんかぶマスタベース。計算値の差分を書き込む） |
| テーマ | `theme_categories` `stock_themes` | 旧自前キュレーション（2026-07にみんかぶへ統一・現役コードから参照なし・更新停止。seed_themes.py/theme_report.pyはarchive/へ） |
| テーマ | `kabutan_themes` | 旧kabutanタグ（2026-07取得廃止・未参照・履歴として残置） |
| 分析 | `money_flow_weekly` | money_flow.py（グループ別の週次資金フロー。更新時刻は集計値が最後に変わった時刻） |
| テキスト | `edinet_text_blocks` `edinet_text_meta` | edinet_texts.py（metaは解決失敗銘柄のnegative cache・再スキャン防止） |
| 会社情報 | `company_segments` `company_segments_meta` | edinet_segments.py（セグメント別売上・利益の時系列） |
| 開示 | `disclosures` `market_summary` | disclosures.py（TDnet全開示の蓄積＋日次市況考察） |
| 会社情報 | `stocks.business_summary/website`（カラム） | company_profile.py（簡単な事業内容=kabutan概要） |
| 会社情報 | `stocks.business_description`（カラム） | edinet_business.py / edinet_texts.py（詳細=有報「事業の内容」） |
| ファンド | `fund_master` `fund_reports` | fund_watch.py。初回バッチで `checked_pdf_sha256` をNULL許容で追加し、基準日を照合したPDFの再解析を省略 |
| YouTube | `youtube_channels` `youtube_videos` `youtube_weekly` `youtube_daily` | youtube_insights.py（週次AI巡回・動画分析・横断サマリー。日次は大引け解説を集約し日次レポートへ差し込む） |
| レポート | `daily_reports` | daily_report.py（日次HTMLとLINE送信状態。送信停止中は通知済みにしない。通知はreport_date単位で冪等） |
| コンセンサス | `analyst_consensus` | analyst_consensus.py（みんかぶ・目標株価/レーティング/会社予想vsコンセンサス） |
| アプリ | `watchlist` `stock_memos` `stock_memo_sources` `watchlist_lists` `watchlist_list_items` | 保存銘柄・共通メモ・メモごとの見出し/参照URL・複数リスト分類（app.py / watchlist_service.py / watchlist_workspace.py） |
| 通知 | `price_alerts` `price_alert_events` `price_alert_notification_batches` | 終値リマインダー設定・到達履歴・LINE送信の冪等管理（price_alerts.py） |
| 運用 | `fetch_logs` | daily_run.py のバッチ実行ログ |
| ポートフォリオ | `my_holdings` `my_trades` | import_sbi.py（SBI証券CSVをローカル手動取込・保有は全置換／約定はrow_hashで冪等）。/portfolio で表示 |
| AIファンド | `ai_fund_state` `ai_fund_positions` `ai_fund_orders` `ai_fund_trades` `ai_fund_nav` `ai_fund_policy` `ai_fund_bench` | ai_fund.py（模擬運用・全売買に理由を記録・投資基準と控え銘柄を日次蓄積） |
| 決算予定 | `earnings_schedule` | earnings_calendar_jpx.py（JPX公式の決算発表予定日Excel・日次更新）。ai_fund.py `_earnings_dates` が読み取り。kabutan/ J-Quants無料枠(12週遅延)は使用不可のため公式JPXに置換 |

**トレード戦略の実証研究**: `docs/trade_strategy_research.md`（2024-2026全銘柄・全シグナル機械検証。
第1弾: 52週高値ブレイク×2段階エグジットが主力、深押し逆張りは期待値マイナスで禁止等。
第2弾(2026-07): 相対強度リーダー=平均+12%/勝率55%を主力追加、テーマ主役>出遅れ、RSI>=85新規買い禁止、
利益保全トレール-15%化、TOPIX200日線割れでモメンタム系ビューを自動停止（レジームゲート）。
第3弾(2026-07): E:好業績ドリフト=発表後初動+7〜15%×高値圏で平均+11.8%/勝率57%（プロキシ検証）を追加、
投資スタイル分類 STRATEGIES(A/R/E/T/C/V/L) を新設し買い注文ごとに strategy 列へ永続化・/aifund に常時表示、
保有期間を最長9ヶ月に延長。
結論は ai_fund.py の PLAYBOOK 定数として毎晩の意思決定に注入され、EDGE_VIEWS が週次で前提を再検証する）

## 落とし穴（過去に踏んだもの）

- **取得値のcloseを無条件に当時値とみなさない**。旧DBには生値と分割後基準が混在していた。新方式は原本・公式台帳・公開系列を分離し、同日の公式当時値で基準を確認してから保存する。旧方式の「権利落ち日前後の段差検証」は遅延取得時に失敗するため廃止。登録済みでも適用ハッシュが違えば全履歴を再生成する。
- **Yahooのadjcloseは配当・分配金込み**。価格源にはquoteを使い、公式台帳から分割・併合等だけを調整する。J-QuantsのAdjCにはさらに係数を掛けない。
- **無料枠より古い分割で基準確認ができない系列**は、取得できる公式当時値の期間＋全権利実施後の直近価格から再構築する。確認できない古い区間は原本に保持し、正常なチャートへ混ぜない。新方式の公開ビューでは未確認行を除外する。
- **価格公開後の指標・キャッシュ**: 指標にsource_price_versionを保持し、価格と異なる版はprice_stats_currentで除外。Webは価格等とバリュエーションの公開世代を両方確認し、いずれかが進むと5秒以内にキャッシュを失効させる。ブラウザー復帰時もチャートを再取得する。
- **TiDB Starterの月間RU上限**: 無料枠を使い切ると新規DB接続が全面拒否される。Webは内部情報を含む500ではなくメンテナンス503を返し、`/health` は `DB_QUOTA_EXHAUSTED` を返す。Renderのデプロイ判定はDB非依存の `/health/live` を使い、障害中も修正版を配信可能にする。日次の価格追随で全件財務JOINを繰り返さず、自動リトライは利用枠エラーを再実行しない。完全再生成は00:30の正規化バッチまたは明示修復に限定する。
- **financialsに未来日付の期が入っている**（会社予想）。実績として使う時は `period_end <= CURDATE()` で除外
- **財務の部分行を通常UPSERTしない**。Yahooは同一年度の一部項目だけを返すため、NULLまで上書きするとTDnet/EDINET値が消える。
  取得元原本を保存し、`financials_store` のセル単位統合を使う。EDINETも連結/単体の概念取り違えがあるため、整合性未検証の値で既存値を上書きしない
- **バックテストの先読み防止**: ファンダは期末+45日を公開日とみなす（PIT補正）。price_stats_history生成時に適用済み
- **業績修正・増配のバックテストは必ず `forecast_revisions.reaction_date` を基準にする**。
  発表時刻(disclosed_at)から場中/引け後(session)を判定済みで、reaction_date=「実際に売買できる最初の営業日」。
  場中発表は当日株価に既に織り込まれ、引け後発表は翌営業日に反応する。announced_at（発表日）で
  エントリーを測ると引け後発表分を「発表日に買えた」と誤計上する先読みバイアスになる。
  reaction_dateの始値エントリーで測れば場中/引け後を問わず先読みしない
- **フォーム値をJSの状態として使わない**: bfcacheが復元して壊れる。純粋JSオブジェクトで管理
- J-Quants無料枠はレート制限が厳しい。大量アクセス後は`Rate limit exceeded`が数時間続く
- **kabutan の `/stock/info?code=` は廃止(404)**。会社概要はトップページ `/stock/?code=` の
  `.company_block` から取得する（company_profile.py）。ライブ取得はせずDB保存値を表示する
- **GitHub ActionsランナーIP→kabutanはHTTP 405で一律遮断される**（2026-07-09実測。RenderのAWS IPは通る）。
  kabutan取得は必ず `kabutan_client.get()` を使うこと（直接→遮断検知でRenderの
  `/internal/kabutan` プロキシへ自動切替。認証はTIDB_PASSWORDのSHA256先頭32桁）。
  requests直叩きで新規コードを書くとGHA上で沈黙失敗する
- **edinetdb.jp 無料枠は300件/月（実質10件/日）**で全銘柄カバー不能。事業内容の一括取得は
  EDINET公式API（edinet_business.py・無料キー）を使う。名証など東証外単独上場はマスタ対象外
- **Gemini無料枠はモデルごとに独立したRPD枠で、gemini-2.5-flashは20回/日しかない**。
  用途でモデルを分離している: イベント調査=gemini-2.5-flash / 適時開示・市況=gemini-2.5-flash-lite。
  新しいAI機能を足す時は既存の枠を食い潰さないようモデル配分を確認すること
- `archive/` は本番不使用の旧コード。詳細は `archive/README.md`

### 株価データ品質の知見（2026-07-06のETF/REITスパイク大規模修復で判明）

- **J-Quantsの `AdjC` は取得時点の全分割を織り込んだ累積調整済み値**。データ窓（無料枠は
  約12週遅延・過去2年）の外で起きた分割も反映される。ただし窓外の分割は `AdjFactor` 行としては現れないため、公式月報・開示の台帳と合わせて検証する。比だけから日付・イベントを創作しない
- **Yahoo chart APIの `close` は銘柄により生値/分割調整済みが混在**し、しかも取得時点の
  基準で歴史が書き換わる。DBに過去に書き込んだcloseと今取得するcloseは基準が違うことがある。
  基準判定は「C≠AdjCの判別日」だけで比較すること（C=AdjCの日は判別力ゼロ）
- **幽霊行**: J-Quantsにバーが無い日（=公式には取引なし）でもYahooはstale値の行を返すことが
  あり、これがDBに入ると比率系指標が全滅する。窓内でJQに無い日の行は削除してよい
- **薄商いのマイクロETF**（326A等の業界改革厳選シリーズ、486A/487A等）はYahooデータの品質が
  根本的に低く（停止期間のstale値・分割の反映漏れ）、無料ソースでは完全な修復が不可能。
  スクリーニングでは時価総額・流動性フィルタで自然に除外される前提で許容する
- **本物の急変動の例**: 2553（中国A株ETF）の2024年10月の数倍化→暴落（国慶節休場中の
  東証プレミアム）、7691の1円株化。スパイク≠必ずデータ異常。公式データと突合してから直すこと
