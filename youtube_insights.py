#!/usr/bin/env python3
"""YouTube株関連動画の週次巡回 — マーケット状況・テーマ・注目銘柄をAIで構造化して蓄積する。

【目的】
最新の市場ニュース・注目テーマ・個別銘柄の見方をいち早くキャッチし、投資戦略に役立てる。
複数の発信者が同時に言及する銘柄・テーマ＝市場の注目が集まっている先を機械的に抽出する。

【仕組み（すべて無料・サーバー側完結）】
1. チャンネルリスト(CHANNELS)のハンドルを channel_id に解決（初回のみ・DBキャッシュ）
2. YouTube公式RSS（キー不要）で直近 LOOKBACK_DAYS 日の新着動画を取得
3. Gemini の YouTube動画理解（URLを直接渡すと動画内容を解析できる）で各動画を構造化:
   マーケット状況 / 言及テーマ / 言及銘柄(コード・強気弱気・理由) / 発信者の相場観
4. 銘柄名・コードは stocks テーブルと突合して検証（存在しないコードは名前で再解決）
5. 全動画を横断して週次サマリーを生成（共通見解・複数動画で言及された銘柄・新出テーマ）
6. /youtube ページで表示（週次サマリー→動画別カード→言及銘柄ランキング）

【制約・設計判断】
- Gemini無料枠は YouTube動画処理 1日8時間まで → 1回の実行で MAX_ANALYZE 本・
  ライブ配信アーカイブ（長時間）はタイトルで除外
- 分析失敗（非公開化・年齢制限等）は failed 記録して再試行しない
- 週次: 週1実行（GHA・土曜朝）。CHANNELS を全巡回 → youtube_weekly → /youtube・LINE週報
- 日次: 平日19:00 JST（GHA）。DAILY_CHANNELS（大引け解説）を巡回 → youtube_daily →
  日次レポート(/daily)の資金フロー前に差し込む。手動: python youtube_insights.py --daily
- 手動実行: python youtube_insights.py [--daily] [--limit N] [--video VIDEO_ID]

【チャンネルの増減】CHANNELS / DAILY_CHANNELS を編集するだけ（ハンドルは youtube.com/@xxx のxxx部分）。
"""
from __future__ import annotations

import json
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta

import requests

from batch_dates import jst_today, latest_sunday
import stock_aliases
from config import get_conn, GEMINI_API_KEY

# ── 巡回チャンネル（ハンドルは実在検証済み。追加はここに1行足すだけ）──────────
CHANNELS: list[dict] = [
    {"handle": "DanTakahashi1",    "name": "高橋ダン"},
    {"handle": "kabunokaidoki",    "name": "株の買い時を考えるチャンネル"},
    {"handle": "gototatsuya",      "name": "後藤達也・経済チャンネル"},
    {"handle": "MatsuiSecurities", "name": "松井証券"},
    {"handle": "fukugankeizai",    "name": "複眼経済塾（渡部清二）"},
    {"handle": "kabu.moriguchi",   "name": "森口亮・毎日チャート分析"},
    {"handle": "NikkeiCNBC",       "name": "日経CNBC"},
    {"handle": "mabuchi-mariko",   "name": "馬渕磨理子・経済チャンネル"},
    {"handle": "diamond.officialch", "name": "ダイヤモンドZai"},
    {"handle": "ToshiruRsec",      "name": "トウシル（楽天証券）"},
]

LOOKBACK_DAYS   = 8      # 何日前までの動画を対象にするか（週次+バッファ）
MAX_PER_CHANNEL = 2      # 1チャンネルあたり最大何本（チャンネル増に伴い分散重視で2本に）
MAX_ANALYZE     = 12     # 1回の実行でGemini分析する最大本数（無料枠・GHA50分timeoutに配慮）
GEMINI_MODEL    = "gemini-2.5-flash"

# Geminiの構造化出力をプロンプト任せにせず、APIにも同じ契約を渡す。
# 週次・日次は共通の形なので1つのスキーマで管理する。
AGGREGATE_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "consensus": {"type": "string"},
        "hot_themes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "theme": {"type": "string"},
                    "note": {"type": "string"},
                },
                "required": ["theme", "note"],
                "additionalProperties": False,
            },
        },
        "hot_stocks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "code": {"type": "string"},
                    "note": {"type": "string"},
                },
                "required": ["name", "code", "note"],
                "additionalProperties": False,
            },
        },
        "divergence": {"type": "string"},
        "report_md": {"type": "string"},
    },
    "required": [
        "summary", "consensus", "hot_themes", "hot_stocks", "divergence", "report_md",
    ],
    "additionalProperties": False,
}

GEMINI_PREFLIGHT_SCHEMA = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}},
    "required": ["ok"],
    "additionalProperties": False,
}

# 日次モード（大引け後の相場解説を巡回・日次レポートに差し込む。平日19:00 JST実行）。
# 大引け解説を上げる少数チャンネルに絞る（週次の網羅巡回とは別枠）。
DAILY_CHANNELS: list[dict] = [
    {"handle": "iwaicosmosec",     "name": "岩井コスモ証券"},
    {"handle": "j-kabu-moriguchi", "name": "日本株速報（森口亮）"},
    {"handle": "NikkeiCNBC",       "name": "日経CNBC"},
]
DAILY_LOOKBACK_DAYS   = 1    # 当日分のみ（直近24時間）
DAILY_MAX_PER_CHANNEL = 2
DAILY_MAX_ANALYZE     = 6
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
      "Accept-Language": "ja"}

# ライブ配信アーカイブ等の長尺・分析対象外をタイトルで除外
SKIP_TITLE = re.compile(r"(生配信|ライブ|LIVE|ラジオ|雑談|切り抜き|shorts?)", re.I)

ANALYZE_PROMPT = """この投資系YouTube動画を分析し、以下のJSONのみを出力してください（コードブロック不要）。
{
  "market": "マーケット状況・地合いの要約（2文以内）",
  "themes": ["言及された投資テーマ（例: 半導体, データセンター。最大5つ）"],
  "stocks": [
    {"name": "銘柄名", "code": "証券コード4桁(日本株のみ・不明なら空)", "view": "強気|弱気|中立",
     "reason": "**背景・材料・根拠のある理由**（決算・受注・新製品・規制・バリュエーション・
       業績見通し等。具体的な数字を含める）"}
  ],
  "stance": "発信者の相場観・スタンス（1文）",
  "actionable": "視聴者への具体的な示唆があれば（1文・なければ空）",
  "key_points": ["動画中の重要な具体的情報を5-8個。数字・固有名詞・根拠をそのまま保持する。
    例: '安川電機の1Q営業益はコンセンサスを約30%下回った（ロボット事業の失速）'
    例: 'ASMLが通期売上見通しを上方修正、4-6月純利益27%増'"]
}
【stocksに入れる基準（重要）】
- 「なぜそう動いた/そう見るのか」の背景・材料がある銘柄のみ入れる。
- 「〇〇が弱気、X%下落」のような**値動きだけで背景が無い言及は入れない**（使えない情報のため除外）。
- 発信者が理由・材料に触れず、単に株価が動いた事実だけを述べた銘柄は stocks から除外してよい。
- 指数・ETFは stocks に入れず themes/market へ。動画内で実際に言及された内容のみ（創作禁止）。"""

WEEKLY_PROMPT = """あなたは投資情報誌の編集者です。以下は今週の株式投資系YouTube動画{n}本の分析結果（各動画の
要点・具体的ファクト・銘柄への見方）です。これらを**全て集約・整理して1本の週次レポート**に仕上げてください。

素材:
{videos}

以下のJSONのみを出力してください（コードブロック不要）。

{{
  "summary": "今週のマーケット状況と発信者たちの共通見解（3文以内・結論ファースト）",
  "consensus": "強気/弱気の全体トーン（1文）",
  "hot_themes": [{{"theme": "複数動画または強い確信で言及されたテーマ", "note": "何が言われているか（1文）"}}],
  "hot_stocks": [{{"name": "銘柄名", "code": "コード", "note": "**材料・根拠を伴う**言及内容（1文）。値動きだけの銘柄は入れない"}}],
  "divergence": "発信者間で見方が分かれている論点があれば（1文・なければ空）",
  "report_md": "Markdown形式の週次レポート本文（後述の構成・800〜1500字）"
}}

report_md の構成（Markdown・## 見出し）:
## 今週の結論
3行以内。今週何が起き、来週に向けて何を見るべきか。
## マーケット概況
各発信者の見立てを統合。指数の具体的な動き・数字は保持する（例: 日経平均は週間-4.0%）。
## 注目テーマ
テーマごとに小見出し(###)を立て、「何が起きたか→発信者の見方→関連銘柄」。具体的な数字・事実を残す。
## 個別銘柄の見方
**背景・材料のある銘柄のみ**を挙げる。1銘柄1-2行: **銘柄名(コード)** — 強気/弱気と、
その根拠（決算・受注・新製品・規制・バリュエーション等）を具体的な数字とともに。
複数の発信者が言及した銘柄は「複数言及」と明示（注目度が高いシグナル）。
★除外基準（厳守）: 材料・根拠（決算/受注/新製品/規制/業績見通し/バリュエーション等）を伴わない
言及は載せない。以下は全て除外:
 - 「〇〇が弱気、X%下落」のような値動きだけの言及
 - 「Appleが最高値更新、週間+5%」のような理由の無い株価変動
 - 「AI関連株全体の下落につられて下げた」のような、その銘柄固有の材料が無いもの
背景・材料が薄い銘柄は、たとえ動画で言及されていても載せないこと（情報の質を優先）。
## 見方が分かれる点
あれば。なければこのセクションごと省略。
## 来週の注目点
動画で言及された決算・イベント・指標があれば具体的に。

厳守事項:
- 抽象論に逃げず、素材のkey_pointsにある具体的な数字・固有名詞・根拠を積極的に本文へ残す
- 素材に無い情報を創作しない。銘柄コードは素材にあるもののみ使用
- どの発信者の見方かが分かるように適宜「（高橋ダン）」等と出典を添える"""

DAILY_PROMPT = """あなたは投資情報誌の編集者です。以下は本日の株式投資系YouTube動画{n}本の分析結果
（各動画の要点・具体的ファクト・銘柄への見方）です。これらを**全て集約・整理して1本の日次レポート**に
仕上げてください。大引け後の個人投資家が「今日の相場で何が語られたか」を数分で掴めることが目的です。

素材:
{videos}

以下のJSONのみを出力してください（コードブロック不要）。

{{
  "summary": "本日のマーケット状況と発信者たちの共通見解（3〜4文・結論ファースト）。**具体性を最優先**: 『半導体関連の一部』のような曖昧な括りは禁止。言及された具体的な銘柄名・指数の値動き(％)・材料を必ず織り込む（例: 『日経平均は+1.2%。アドバンテストがAI向けテスタ需要で+5%と牽引、一方○○は決算失望で-8%』）",
  "consensus": "強気/弱気の全体トーン（1文）",
  "hot_themes": [{{"theme": "複数動画または強い確信で言及されたテーマ", "note": "何が言われているか＋関連銘柄名を具体的に（1文）"}}],
  "hot_stocks": [{{"name": "銘柄名", "code": "コード", "note": "**材料・根拠＋できれば値動き(％)を伴う**具体的な言及内容（1文。例: 決算好調で+7%、通期上方修正）。値動きだけ/背景の無い銘柄は入れない"}}],
  "divergence": "発信者間で見方が分かれている論点があれば（1文・なければ空）",
  "report_md": "Markdown形式の日次レポート本文（後述の構成・500〜1000字）"
}}

report_md の構成（Markdown・## 見出し）:
## 今日の結論
2-3行。今日の相場で何が起き、明日に向けて何を見るべきか。
## マーケット概況
各発信者の見立てを統合。指数の具体的な動き・数字は保持する（例: 日経平均は本日+1.2%）。
## 注目テーマ
テーマごとに小見出し(###)を立て、「何が起きたか→発信者の見方→関連銘柄」。具体的な数字・事実を残す。
## 個別銘柄の見方
**背景・材料のある銘柄のみ**を挙げる。1銘柄1-2行: **銘柄名(コード)** — 強気/弱気と、
その根拠（決算・受注・新製品・規制・バリュエーション等）を具体的な数字とともに。
複数の発信者が言及した銘柄は「複数言及」と明示。
★除外基準（厳守）: 材料・根拠を伴わない値動きだけの言及は載せない。指数・ETFは個別銘柄に入れない。

厳守事項:
- 抽象論に逃げず、素材のkey_pointsにある具体的な数字・固有名詞・根拠を積極的に本文へ残す
- 素材に無い情報を創作しない。銘柄コードは素材にあるもののみ使用
- どの発信者の見方かが分かるように適宜「（日経CNBC）」等と出典を添える"""


# ═══════════════════════════════════════════════════════════
#  スキーマ
# ═══════════════════════════════════════════════════════════

def ensure_tables(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS youtube_channels (
            handle      VARCHAR(60) PRIMARY KEY,
            channel_id  VARCHAR(30),
            name        VARCHAR(80),
            resolved_at DATETIME
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS youtube_videos (
            video_id    VARCHAR(16) PRIMARY KEY,
            handle      VARCHAR(60),
            channel     VARCHAR(80),
            title       VARCHAR(300),
            published   DATETIME,
            status      VARCHAR(12),      -- analyzed / failed / skipped
            market      VARCHAR(500),
            stance      VARCHAR(300),
            actionable  VARCHAR(300),
            themes_json TEXT,             -- ["半導体", ...]
            stocks_json TEXT,             -- [{name, code, view, reason}, ...]
            analyzed_at DATETIME
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS youtube_weekly (
            week_end    DATE PRIMARY KEY,
            n_videos    INT,
            summary     VARCHAR(1000),
            consensus   VARCHAR(300),
            divergence  VARCHAR(300),
            themes_json TEXT,             -- [{theme, note}]
            stocks_json TEXT,             -- [{name, code, note}]
            report_md   TEXT,             -- 週次レポート本文(Markdown・全動画を集約した1本のレポート)
            notified_at DATETIME,          -- LINE送信成功時刻（二重送信防止）
            notify_attempts INT NOT NULL DEFAULT 0,
            notify_error VARCHAR(500),
            created_at  DATETIME
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS youtube_daily (
            report_date DATE PRIMARY KEY,
            n_videos    INT,
            summary     VARCHAR(1000),
            consensus   VARCHAR(300),
            divergence  VARCHAR(300),
            themes_json TEXT,             -- [{theme, note}]
            stocks_json TEXT,             -- [{name, code, note}]
            report_md   TEXT,             -- 日次レポート本文(Markdown・大引け解説を集約)
            created_at  DATETIME
        )
    """)
    # 旧スキーマからの移行（列が無ければ追加）
    for tbl, ddl in [("youtube_videos", "ADD COLUMN notes_json TEXT"),
                     ("youtube_weekly", "ADD COLUMN report_md TEXT"),
                     ("youtube_weekly", "ADD COLUMN notified_at DATETIME"),
                     ("youtube_weekly", "ADD COLUMN notify_attempts INT NOT NULL DEFAULT 0"),
                     ("youtube_weekly", "ADD COLUMN notify_error VARCHAR(500)")]:
        try:
            cur.execute(f"ALTER TABLE {tbl} {ddl}")
        except Exception:  # noqa: BLE001  既に存在
            pass


# ═══════════════════════════════════════════════════════════
#  取得
# ═══════════════════════════════════════════════════════════

def _resolve_channel(cur, handle: str, name: str) -> str | None:
    """ハンドル→channel_id（DBキャッシュ・初回のみHTMLから解決）。"""
    cur.execute("SELECT channel_id FROM youtube_channels WHERE handle=%s", (handle,))
    row = cur.fetchone()
    if row and row[0]:
        return row[0]
    try:
        r = requests.get(f"https://www.youtube.com/@{handle}", headers=UA, timeout=15)
        m = re.search(r'"externalId":"(UC[\w-]+)"', r.text)
        cid = m.group(1) if m else None
    except Exception as e:  # noqa: BLE001
        print(f"  [{handle}] 解決失敗: {str(e)[:60]}")
        cid = None
    if cid:
        cur.execute("""
            INSERT INTO youtube_channels (handle, channel_id, name, resolved_at)
            VALUES (%s,%s,%s,NOW())
            ON DUPLICATE KEY UPDATE channel_id=VALUES(channel_id), name=VALUES(name),
                                    resolved_at=NOW()
        """, (handle, cid, name))
    return cid


def _fetch_recent(channel_id: str) -> list[dict]:
    """公式RSSから直近動画（新しい順）。"""
    r = requests.get(f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}",
                     headers=UA, timeout=15)
    r.raise_for_status()
    ns = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
    out = []
    for e in ET.fromstring(r.content).findall("a:entry", ns):
        out.append({
            "video_id":  e.find("yt:videoId", ns).text,
            "title":     e.find("a:title", ns).text or "",
            "published": datetime.fromisoformat(e.find("a:published", ns).text).replace(tzinfo=None),
        })
    return out


# ═══════════════════════════════════════════════════════════
#  Gemini 分析
# ═══════════════════════════════════════════════════════════

def _gemini():
    from google import genai
    from google.genai import types

    # google-genai 3.0.0で既定APIがv1beta→v1に変わり、2.5-flashのJSON集約が
    # 400になった。SDKの既定値に依存せず、動作確認済みAPIを明示する。
    return genai.Client(
        api_key=GEMINI_API_KEY,
        http_options=types.HttpOptions(api_version="v1beta"),
    )


def _parse_json(text: str) -> dict | None:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:  # noqa: BLE001
        return None


# セクター名など「個別銘柄でない」語（ETFに誤マッチしやすい）
_SECTOR_WORDS = {"銀行", "不動産", "証券", "保険", "半導体", "自動車", "鉄鋼", "商社",
                 "海運", "空運", "電機", "化学", "医薬", "小売", "食品", "建設",
                 "Jリート", "REIT", "リート", "グロース", "バリュー", "高配当"}


def _resolve_code(cur, code: str, name: str, known: dict[str, str] | None = None) -> str:
    """銘柄コードを厳格に解決する。誤リンク（東京エレクトロン→東エレデバイス等）を避けつつ、
    表記ゆれでリンクを落とさないため下記の順に解く。

    ① 名寄せインデックス（`stock_aliases`）で社名→コード。読み（EDINET公式の提出者名ヨミ）を
       含むので「スクリーンホールディングス」→7735 のようにマスタの正式表記（ＳＣＲＥＥＮ〜）と
       字面が違っても解決できる。**表示名と一致するコードなので最優先**
    ② Geminiが出したコードを検証（社名の整合は正規化して比較。全角/半角・長音の違いで
       正しいコードを捨てない）
    ③ 動画レベルで解決済みのコード（known）— 集約時にGeminiがコードを落としても拾い直す
    ④ 社名の完全一致 → 前方一致（曖昧な部分一致は誤リンクの元なので使わない）
    ⑤ 解決できなければ空（リンクなし）
    """
    name = (name or "").strip()
    if name in _SECTOR_WORDS:      # セクター名はETFに誤マッチするので個別リンクしない
        return ""
    # ① 名寄せインデックス（読み・別名・接尾辞省略形。一意に定まる時だけ返る）
    if alias_code := stock_aliases.resolve(cur, name):
        return alias_code
    # ② Geminiのコードを検証（社名の整合も見る）
    if re.match(r"^[0-9][0-9A-Z]{3}$", code or ""):
        cur.execute("SELECT name FROM stocks WHERE code=%s", (code,))
        row = cur.fetchone()
        if row:
            db = stock_aliases.normalize(row[0] or "")
            nm = stock_aliases.normalize(name)
            # 社名が前方一致（どちらかが他方の先頭）なら整合とみなす
            if nm and db and (db.startswith(nm[:6]) or nm.startswith(db[:6]) or nm[:4] in db):
                return code
            # コードは実在するが社名が食い違う → 誤コードの可能性。名前解決に回す
    # ③ 同じ集約対象の動画で既に解決済みなら流用（集約AIのコード欠落を補う）
    if known and (k := known.get(stock_aliases.normalize(name))):
        return k
    # ④ 社名の完全一致 → 前方一致（曖昧な部分一致は誤リンクの元なので使わない）
    for cond, arg in [("name=%s", name), ("name LIKE %s", f"{name[:8]}%")]:
        if len(name) < 2:
            break
        cur.execute(f"SELECT code, COUNT(*) OVER() c FROM stocks WHERE is_active=1 AND {cond} LIMIT 1",
                    (arg,))
        row = cur.fetchone()
        if row and row[1] == 1:    # 一意に定まる時だけ採用
            return row[0]
    return ""


def _verify_codes(cur, stocks: list[dict], known: dict[str, str] | None = None) -> list[dict]:
    """Geminiが出した銘柄を検証。コードは厳格解決（誤リンク防止）。
    known: 正規化社名→コード。集約時に動画レベルの解決結果を引き継ぐために渡す。"""
    out = []
    for s in stocks or []:
        name = str(s.get("name") or "").strip()
        if not name:
            continue
        out.append({"name": name[:40],
                    "code": _resolve_code(cur, str(s.get("code") or "").strip(), name, known),
                    "view": str(s.get("view") or "中立")[:4],
                    "reason": str(s.get("reason") or "")[:150]})
    return out


def _known_codes(digest: list[dict]) -> dict[str, str]:
    """集約対象の動画で解決済みの「正規化社名 → コード」を作る。
    集約AIが銘柄名だけ返してコードを落とすケースの取りこぼしを防ぐ。"""
    known: dict[str, str] = {}
    for v in digest:
        for s in v.get("stocks") or []:
            code = str(s.get("code") or "").strip()
            if code:
                known.setdefault(stock_aliases.normalize(str(s.get("name") or "")), code)
    known.pop("", None)
    return known


def _gen_with_retry(client, contents, retries: int = 3, *, json_mode: bool = False,
                    json_schema: dict | None = None):
    """Gemini呼び出し。429(無料枠の分間トークン制限)は毎分リセットのため70秒待ち、
    503/500(モデル一時過負荷=UNAVAILABLE/overloaded)は指数バックオフで再試行する。
    503を放置すると日次集約が丸ごと欠落するため（実障害あり）、必ずリトライする。"""
    from google.genai import types
    cfg_kwargs = {
        # 動画トークンを約1/4に削減（内容・音声の分析品質には影響小。無料枠のTPM対策）
        "media_resolution": types.MediaResolution.MEDIA_RESOLUTION_LOW,
    }
    if json_mode or json_schema is not None:
        # MIMEとスキーマを両方固定し、SDK/API更新とモデルの自由形式出力で
        # JSON契約が無言で壊れるのを防ぐ。
        cfg_kwargs["response_mime_type"] = "application/json"
    if json_schema is not None:
        cfg_kwargs["response_json_schema"] = json_schema
    cfg = types.GenerateContentConfig(**cfg_kwargs)
    for attempt in range(retries + 1):
        try:
            return client.models.generate_content(model=GEMINI_MODEL, contents=contents, config=cfg)
        except Exception as e:  # noqa: BLE001
            es = str(e)
            if attempt < retries:
                if "429" in es:
                    print(f"  レート制限(429)・70秒待って再試行 ({attempt + 1}/{retries})")
                    time.sleep(70)
                    continue
                if any(k in es for k in ("503", "500", "UNAVAILABLE", "overloaded",
                                          "timeout", "Timeout", "deadline")):
                    wait = 8 * (attempt + 1)
                    print(f"  一時エラー({es[:40]})・{wait}秒待って再試行 ({attempt + 1}/{retries})")
                    time.sleep(wait)
                    continue
            raise


def _generate_json_with_retry(client, contents, *, label: str,
                              parse_retries: int = 2,
                              json_schema: dict | None = AGGREGATE_JSON_SCHEMA) -> dict | None:
    """Gemini応答をJSONとして検証し、形式不正も再試行対象にする。

    API上の429/503は `_gen_with_retry` が扱うが、従来はHTTP 200で壊れたJSONが
    返るとそのままFalseで終了し、GitHub Actionsが成功扱いになっていた。
    """
    for attempt in range(parse_retries + 1):
        resp = _gen_with_retry(
            client,
            contents,
            json_mode=True,
            json_schema=json_schema,
        )
        parsed = _parse_json(resp.text)
        if parsed:
            return parsed
        print(f"  [{label}] JSON形式不正・再生成 "
              f"({attempt + 1}/{parse_retries + 1}, {len(resp.text or '')}文字)")
        if attempt < parse_retries:
            time.sleep(5 * (attempt + 1))
    return None


def _gemini_json_preflight(client) -> bool:
    """動画処理前に、実運用と同じJSON出力経路の互換性を小さい要求で確認する。"""
    try:
        result = _generate_json_with_retry(
            client,
            'Return exactly one JSON object with the boolean field "ok" set to true.',
            label="Gemini JSON互換性",
            parse_retries=0,
            json_schema=GEMINI_PREFLIGHT_SCHEMA,
        )
    except Exception as e:  # noqa: BLE001
        print(f"  Gemini JSON互換性確認失敗: {str(e)[:160]}")
        return False
    if result != {"ok": True}:
        print(f"  Gemini JSON互換性確認失敗: 想定外の応答 {result!r}")
        return False
    return True


def analyze_video(cur, client, video: dict) -> bool:
    """1本をGeminiで分析してDB保存。成功=True。
    429等の一時的エラーは記録しない（次回実行で自動再試行）。恒久エラーのみ failed 記録。"""
    from google.genai import types
    url = f"https://www.youtube.com/watch?v={video['video_id']}"
    transient = False
    try:
        resp = _gen_with_retry(client, types.Content(parts=[
            types.Part(file_data=types.FileData(file_uri=url)),
            types.Part(text=ANALYZE_PROMPT),
        ]))
        d = _parse_json(resp.text)
    except Exception as e:  # noqa: BLE001
        transient = any(k in str(e) for k in ("429", "503", "500", "timeout", "Timeout"))
        print(f"  [{video['video_id']}] 分析失敗{'(一時的・次回再試行)' if transient else ''}: {str(e)[:80]}")
        d = None
    if not d:
        if not transient:
            cur.execute("""
                INSERT INTO youtube_videos (video_id, handle, channel, title, published, status, analyzed_at)
                VALUES (%s,%s,%s,%s,%s,'failed',NOW())
                ON DUPLICATE KEY UPDATE status='failed', analyzed_at=NOW()
            """, (video["video_id"], video["handle"], video["channel"],
                  video["title"][:300], video["published"]))
        return False

    stocks = _verify_codes(cur, d.get("stocks") or [])
    cur.execute("""
        INSERT INTO youtube_videos
            (video_id, handle, channel, title, published, status,
             market, stance, actionable, themes_json, stocks_json, notes_json, analyzed_at)
        VALUES (%s,%s,%s,%s,%s,'analyzed',%s,%s,%s,%s,%s,%s,NOW())
        ON DUPLICATE KEY UPDATE
            status='analyzed', market=VALUES(market), stance=VALUES(stance),
            actionable=VALUES(actionable), themes_json=VALUES(themes_json),
            stocks_json=VALUES(stocks_json), notes_json=VALUES(notes_json), analyzed_at=NOW()
    """, (video["video_id"], video["handle"], video["channel"], video["title"][:300],
          video["published"],
          str(d.get("market") or "")[:500], str(d.get("stance") or "")[:300],
          str(d.get("actionable") or "")[:300],
          json.dumps((d.get("themes") or [])[:6], ensure_ascii=False),
          json.dumps(stocks, ensure_ascii=False),
          json.dumps([str(k)[:200] for k in (d.get("key_points") or [])[:10]], ensure_ascii=False)))
    return True


def aggregate_weekly(cur, client, week_end: date) -> bool:
    """直近 LOOKBACK_DAYS 日の分析済み動画を横断して週次サマリーを生成・保存。"""
    cur.execute("""
        SELECT channel, title, market, stance, themes_json, stocks_json, notes_json
        FROM youtube_videos
        WHERE status='analyzed' AND published >= %s
        ORDER BY published DESC
    """, (datetime.now() - timedelta(days=LOOKBACK_DAYS),))
    rows = cur.fetchall()
    if not rows:
        print("  集約対象なし")
        return False
    digest = []
    for ch, title, market, stance, tj, sj, nj in rows:
        digest.append({"channel": ch, "title": title, "market": market, "stance": stance,
                       "themes": json.loads(tj or "[]"), "stocks": json.loads(sj or "[]"),
                       "key_points": json.loads(nj or "[]")})
    prompt = WEEKLY_PROMPT.replace("{n}", str(len(digest))).replace(
        "{videos}", json.dumps(digest, ensure_ascii=False))
    try:
        d = _generate_json_with_retry(client, prompt, label="週次集約")
    except Exception as e:  # noqa: BLE001
        print(f"  週次集約失敗: {str(e)[:80]}")
        return False
    if not d:
        print("  週次集約失敗: JSON形式不正が解消しませんでした")
        return False
    hot_stocks = _verify_codes(cur, [
        {"name": s.get("name"), "code": s.get("code"), "view": "", "reason": s.get("note")}
        for s in (d.get("hot_stocks") or [])], _known_codes(digest))
    # _verify_codesの出力を hot_stocks 形式に戻す
    hot_stocks = [{"name": s["name"], "code": s["code"], "note": s["reason"]} for s in hot_stocks]
    cur.execute("""
        INSERT INTO youtube_weekly
            (week_end, n_videos, summary, consensus, divergence, themes_json, stocks_json,
             report_md, created_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,NOW())
        ON DUPLICATE KEY UPDATE
            n_videos=VALUES(n_videos), summary=VALUES(summary), consensus=VALUES(consensus),
            divergence=VALUES(divergence), themes_json=VALUES(themes_json),
            stocks_json=VALUES(stocks_json), report_md=VALUES(report_md), created_at=NOW()
    """, (week_end, len(digest),
          str(d.get("summary") or "")[:1000], str(d.get("consensus") or "")[:300],
          str(d.get("divergence") or "")[:300],
          json.dumps((d.get("hot_themes") or [])[:8], ensure_ascii=False),
          json.dumps(hot_stocks[:10], ensure_ascii=False),
          str(d.get("report_md") or "")[:20000]))
    return True


def aggregate_daily(cur, client, day: date) -> bool:
    """日次チャンネルの直近分析済み動画を集約して日次サマリーを生成・保存。"""
    handles = tuple(ch["handle"] for ch in DAILY_CHANNELS)
    ph = ",".join(["%s"] * len(handles))
    cur.execute(f"""
        SELECT channel, title, market, stance, themes_json, stocks_json, notes_json
        FROM youtube_videos
        WHERE status='analyzed' AND handle IN ({ph}) AND published >= %s
        ORDER BY published DESC
    """, (*handles, datetime.now() - timedelta(days=DAILY_LOOKBACK_DAYS)))
    rows = cur.fetchall()
    if not rows:
        print("  日次集約対象なし")
        return False
    digest = []
    for ch, title, market, stance, tj, sj, nj in rows:
        digest.append({"channel": ch, "title": title, "market": market, "stance": stance,
                       "themes": json.loads(tj or "[]"), "stocks": json.loads(sj or "[]"),
                       "key_points": json.loads(nj or "[]")})
    prompt = DAILY_PROMPT.replace("{n}", str(len(digest))).replace(
        "{videos}", json.dumps(digest, ensure_ascii=False))
    try:
        d = _generate_json_with_retry(client, prompt, label="日次集約")
    except Exception as e:  # noqa: BLE001
        print(f"  日次集約失敗: {str(e)[:80]}")
        return False
    if not d:
        print("  日次集約失敗: JSON形式不正が解消しませんでした")
        return False
    hot_stocks = _verify_codes(cur, [
        {"name": s.get("name"), "code": s.get("code"), "view": "", "reason": s.get("note")}
        for s in (d.get("hot_stocks") or [])], _known_codes(digest))
    hot_stocks = [{"name": s["name"], "code": s["code"], "note": s["reason"]} for s in hot_stocks]
    cur.execute("""
        INSERT INTO youtube_daily
            (report_date, n_videos, summary, consensus, divergence, themes_json, stocks_json,
             report_md, created_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,NOW())
        ON DUPLICATE KEY UPDATE
            n_videos=VALUES(n_videos), summary=VALUES(summary), consensus=VALUES(consensus),
            divergence=VALUES(divergence), themes_json=VALUES(themes_json),
            stocks_json=VALUES(stocks_json), report_md=VALUES(report_md), created_at=NOW()
    """, (day, len(digest),
          str(d.get("summary") or "")[:1000], str(d.get("consensus") or "")[:300],
          str(d.get("divergence") or "")[:300],
          json.dumps((d.get("hot_themes") or [])[:8], ensure_ascii=False),
          json.dumps(hot_stocks[:10], ensure_ascii=False),
          str(d.get("report_md") or "")[:20000]))
    return True


def notify_weekly(cur, week_end: date) -> bool:
    """週次サマリーをLINEに通知（日次レポートと同じトランスポート・要点＋リンク）。
    送信成功時刻をDBへ保存し、救済ジョブの二重送信を防ぐ。"""
    from line_notify import is_configured, paused, push_text
    if paused():
        return False
    if not is_configured():
        print("  [YouTube週報LINE] LINE未設定のためスキップ")
        return False
    cur.execute("""
        SELECT n_videos, summary, consensus, themes_json, stocks_json, notified_at
        FROM youtube_weekly WHERE week_end = %s
    """, (week_end,))
    row = cur.fetchone()
    if not row:
        return False
    n_videos, summary, consensus, tj, sj, notified_at = row
    if notified_at:
        print(f"  [YouTube週報LINE] {week_end} は送信済み ({notified_at})")
        return True
    themes = [t.get("theme") for t in json.loads(tj or "[]") if t.get("theme")][:5]
    stocks = [s.get("name") for s in json.loads(sj or "[]") if s.get("name")][:6]
    from daily_report import _report_base_url
    lines = [f"📺 YouTube週報（{week_end.strftime('%m/%d')}・{n_videos}本を巡回）",
             "", (summary or "")[:300]]
    if consensus:
        lines += ["", f"🧭 {consensus[:120]}"]
    if themes:
        lines += [f"🔥 テーマ: {'、'.join(themes)}"]
    if stocks:
        lines += [f"👀 銘柄: {'、'.join(stocks)}"]
    lines += ["", f"▶ 詳細\n{_report_base_url()}/youtube"]
    sent = push_text("\n".join(lines), label="YouTube週報LINE")
    cur.execute("""
        UPDATE youtube_weekly
        SET notify_attempts=COALESCE(notify_attempts, 0)+1,
            notified_at=CASE WHEN %s THEN NOW() ELSE notified_at END,
            notify_error=CASE WHEN %s THEN NULL ELSE 'LINE Messaging API push failed' END
        WHERE week_end=%s
    """, (sent, sent, week_end))
    return sent


# ═══════════════════════════════════════════════════════════
#  実行
# ═══════════════════════════════════════════════════════════

def _crawl_and_analyze(cur, conn, client, channels: list[dict], lookback_days: int,
                       max_per: int, max_analyze: int, verbose: bool) -> dict:
    """指定チャンネル群の直近動画を収集 → 未分析のみGemini分析。週次/日次で共用。"""
    stats = {"videos_found": 0, "analyzed": 0, "failed": 0, "skipped": 0}
    since = datetime.now() - timedelta(days=lookback_days)
    targets = []
    for ch in channels:
        cid = _resolve_channel(cur, ch["handle"], ch["name"])
        conn.commit()
        if not cid:
            continue
        try:
            vids = _fetch_recent(cid)
        except Exception as e:  # noqa: BLE001
            print(f"  [{ch['handle']}] RSS失敗: {str(e)[:60]}")
            continue
        picked = 0
        for v in vids:
            if v["published"] < since or picked >= max_per:
                continue
            if SKIP_TITLE.search(v["title"]):
                stats["skipped"] += 1
                continue
            v["handle"], v["channel"] = ch["handle"], ch["name"]
            targets.append(v)
            picked += 1
        time.sleep(0.5)
    stats["videos_found"] = len(targets)
    if verbose:
        print(f"  対象動画: {len(targets)}本（直近{lookback_days}日・ライブ等除外後）")

    targets.sort(key=lambda v: v["published"], reverse=True)
    n = 0
    for v in targets:
        cur.execute("SELECT status FROM youtube_videos WHERE video_id=%s", (v["video_id"],))
        row = cur.fetchone()
        if row and row[0] in ("analyzed", "failed"):
            continue
        if n >= max_analyze:
            break
        ok = analyze_video(cur, client, v)
        conn.commit()
        stats["analyzed" if ok else "failed"] += 1
        n += 1
        if verbose and ok:
            print(f"  ✓ [{v['channel']}] {v['title'][:40]}")
        time.sleep(20)   # 動画1本=数十万トークン。無料枠の分間制限(TPM)に配慮した間隔
    return stats


def run_weekly(max_analyze: int = MAX_ANALYZE, verbose: bool = True) -> dict:
    if not GEMINI_API_KEY:
        print("GEMINI_API_KEY未設定のためスキップ")
        return {"videos_found": 0, "analyzed": 0, "failed": 0, "skipped": 0,
                "report_generated": False, "notified": False}
    conn = get_conn()
    cur = conn.cursor()
    ensure_tables(cur)
    conn.commit()
    client = _gemini()
    if not _gemini_json_preflight(client):
        cur.close()
        conn.close()
        return {"videos_found": 0, "analyzed": 0, "failed": 0, "skipped": 0,
                "report_generated": False, "notified": False}
    stats = _crawl_and_analyze(cur, conn, client, CHANNELS, LOOKBACK_DAYS,
                               MAX_PER_CHANNEL, max_analyze, verbose)
    # 週次集約 → LINE通知。どちらかが失敗した場合は呼び出し元が
    # 非ゼロ終了にし、GitHub Actionsの緑成功への誤検知を防ぐ。
    week_end = _latest_sunday(jst_today())
    report_generated = aggregate_weekly(cur, client, week_end)
    from line_notify import paused
    notified = False
    if report_generated and not paused():
        conn.commit()
        try:
            notified = notify_weekly(cur, week_end)
        except Exception as e:  # noqa: BLE001
            print(f"  [YouTube週報LINE] 送信失敗: {str(e)[:60]}")
    stats["report_generated"] = report_generated
    stats["notified"] = notified
    stats["line_paused"] = paused()
    conn.commit()
    cur.close()
    conn.close()
    if verbose:
        print(f"完了: 発見{stats['videos_found']} 分析{stats['analyzed']}"
              f" 失敗{stats['failed']} 除外{stats['skipped']}"
              f" 週報={'生成' if report_generated else '失敗'}"
              f" LINE={'送信' if notified else '未送信'}")
    return stats


def _latest_sunday(day: date) -> date:
    """指定日以前の直近日曜日（指定日が日曜なら当日）。"""
    return latest_sunday(day)


def recover_weekly(week_end: date | None = None, verbose: bool = True) -> bool:
    """直近週報の生成またはLINE送信が欠けている場合だけ救済する。

    動画の巡回・個別分析はやり直さず、DBの解析済み素材を再集約する。
    `notified_at` があれば何も送らないため、毎週実行しても二重通知しない。
    """
    if not GEMINI_API_KEY:
        print("GEMINI_API_KEY未設定のため週報救済失敗")
        return False
    week_end = week_end or _latest_sunday(jst_today())
    conn = get_conn()
    cur = conn.cursor()
    try:
        ensure_tables(cur)
        conn.commit()
        cur.execute("SELECT 1 FROM youtube_weekly WHERE week_end=%s", (week_end,))
        report_generated = bool(cur.fetchone())
        if report_generated:
            if verbose:
                print(f"  youtube_weekly {week_end} は生成済み")
        else:
            client = _gemini()
            if not _gemini_json_preflight(client):
                return False
            report_generated = aggregate_weekly(cur, client, week_end)
            if report_generated:
                conn.commit()
                if verbose:
                    print(f"  youtube_weekly {week_end} を救済生成しました")
        from line_notify import paused
        if paused():
            print("旧版LINEは停止中。週報の生成状態のみ確認")
            return report_generated
        notified = notify_weekly(cur, week_end) if report_generated else False
        conn.commit()
        if verbose:
            print(f"  週報救済: 週報={'OK' if report_generated else 'NG'} / "
                  f"LINE={'OK' if notified else 'NG'}")
        return report_generated and notified
    finally:
        cur.close()
        conn.close()


def run_daily(max_analyze: int = DAILY_MAX_ANALYZE, verbose: bool = True) -> dict:
    """大引け後の相場解説チャンネルを巡回 → 日次サマリー生成（daily_reportに差し込む）。
    LINEは日次レポート側（20:30確定版）で送るため、ここでは通知しない。"""
    if not GEMINI_API_KEY:
        print("GEMINI_API_KEY未設定のためスキップ")
        return {"videos_found": 0, "analyzed": 0, "failed": 0, "skipped": 0}
    conn = get_conn()
    cur = conn.cursor()
    ensure_tables(cur)
    conn.commit()
    client = _gemini()
    if not _gemini_json_preflight(client):
        cur.close()
        conn.close()
        return {"videos_found": 0, "analyzed": 0, "failed": 0, "skipped": 0}
    stats = _crawl_and_analyze(cur, conn, client, DAILY_CHANNELS, DAILY_LOOKBACK_DAYS,
                               DAILY_MAX_PER_CHANNEL, max_analyze, verbose)
    cur.execute("SELECT MAX(date) FROM price_history WHERE date <= %s", (jst_today(),))
    row = cur.fetchone()
    report_day = row[0] if row and row[0] else jst_today()
    if aggregate_daily(cur, client, report_day):
        conn.commit()
    conn.commit()
    cur.close()
    conn.close()
    if verbose:
        print(f"完了(日次): 発見{stats['videos_found']} 分析{stats['analyzed']}"
              f" 失敗{stats['failed']} 除外{stats['skipped']}")
    return stats


def aggregate_only(day: date | None = None, verbose: bool = True) -> bool:
    """当日の日次集約が未生成なら、既に解析済みの動画から集約だけ再試行する（救済）。
    19:00便でGemini 503等により集約が失敗しても、イブニング便(20:30)からこれを呼べば
    当日分を復旧できる。動画の巡回・解析はやり直さない（解析済みを使うのでコスト最小）。"""
    if not GEMINI_API_KEY:
        print("GEMINI_API_KEY未設定のためスキップ")
        return False
    conn = get_conn(); cur = conn.cursor()
    try:
        ensure_tables(cur); conn.commit()
        if day is None:
            cur.execute("SELECT MAX(date) FROM price_history WHERE date <= %s", (jst_today(),))
            row = cur.fetchone()
            day = row[0] if row and row[0] else jst_today()
        cur.execute("SELECT 1 FROM youtube_daily WHERE report_date=%s", (day,))
        if cur.fetchone():
            if verbose:
                print(f"  youtube_daily {day} は生成済み・救済不要")
            return False
        client = _gemini()
        if not _gemini_json_preflight(client):
            return False
        ok = aggregate_daily(cur, client, day)
        if ok:
            conn.commit()
            if verbose:
                print(f"  youtube_daily {day} を救済生成しました")
        return ok
    finally:
        cur.close(); conn.close()


def reresolve_codes(verbose: bool = True) -> int:
    """保存済みの言及銘柄について、社名→コードを現在のロジックで解き直す（Gemini不要）。

    名寄せインデックス（`stock_aliases`）の改善・銘柄マスタの社名変更を、過去に保存した
    要約へ遡って反映するための保守用。リンク切れの復旧と誤リンクの是正の両方に効く。

    解決済みのコードを空に戻すことはしない（セクター語を除く）。当時のマスタでのみ解けた
    旧社名（例: 日本ガイシ→現ＮＧＫ）のリンクを、後年の再実行で落とさないため。
    """
    updated = 0
    conn = get_conn(); cur = conn.cursor()
    try:
        for table, key in (("youtube_videos", "video_id"),
                           ("youtube_weekly", "week_end"),
                           ("youtube_daily", "report_date")):
            cur.execute(f"SELECT {key}, stocks_json FROM {table}")
            for pk, sj in cur.fetchall():
                stocks = json.loads(sj or "[]")
                changed = False
                for s in stocks:
                    old = str(s.get("code") or "")
                    name = str(s.get("name") or "")
                    new = _resolve_code(cur, old, name)
                    if not new and old and name not in _SECTOR_WORDS:
                        continue          # 解けなくなった＝旧社名の可能性。既存リンクは温存
                    if new != old:
                        if verbose:
                            print(f"  {table} {pk}: {s.get('name')} {old or '—'} → {new or '—'}")
                        s["code"] = new
                        changed = True
                if changed:
                    cur.execute(f"UPDATE {table} SET stocks_json=%s WHERE {key}=%s",
                                (json.dumps(stocks, ensure_ascii=False), pk))
                    updated += 1
        conn.commit()
    finally:
        cur.close(); conn.close()
    if verbose:
        print(f"再解決: {updated} レコード更新")
    return updated


if __name__ == "__main__":
    limit = None
    if "--limit" in sys.argv:
        limit = int(sys.argv[sys.argv.index("--limit") + 1])
    if "--reresolve" in sys.argv:
        reresolve_codes()
    elif "--weekly-recovery" in sys.argv:
        if not recover_weekly():
            sys.exit(1)
    elif "--aggregate-only" in sys.argv:
        aggregate_only()
    elif "--daily" in sys.argv:
        run_daily(max_analyze=limit or DAILY_MAX_ANALYZE)
    else:
        result = run_weekly(max_analyze=limit or MAX_ANALYZE)
        if not result.get("report_generated") or not (result.get("line_paused") or result.get("notified")):
            sys.exit(1)
