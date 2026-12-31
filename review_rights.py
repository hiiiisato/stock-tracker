"""Independent JPX observations. No portfolio, DB or legacy credentials."""
from __future__ import annotations

import hashlib
import io
import re
import unicodedata
from fractions import Fraction
from decimal import Decimal
from datetime import date
from urllib.parse import urljoin

import pdfplumber
import requests
from bs4 import BeautifulSoup

from corporate_actions import (SCHEDULE_URL, MONTHLY_URL, parse_schedule_xls,
                               parse_monthly_pdf, parse_disclosure_ratio, PriceBasisError)
from price_adjustments import Action

START = "2026-12-18"


def download(url: str, limit: int = 8_000_000) -> bytes:
    with requests.get(url, timeout=(5, 15), allow_redirects=False, stream=True,
                      headers={"User-Agent": "Mozilla/5.0 (compatible; stock-tracker/1.0)"}) as res:
        if res.status_code != 200:
            raise ValueError("source unavailable")
        data = bytearray()
        for chunk in res.iter_content(65536):
            data.extend(chunk)
            if len(data) > limit:
                raise ValueError("source too large")
        return bytes(data)


def links(root: str, suffix: str, fetch=download) -> list[str]:
    page = BeautifulSoup(fetch(root), "html.parser")
    urls = [urljoin(root, a["href"]) for a in page.select("a[href]")]
    return sorted({u for u in urls if u.startswith(root.rsplit("/", 1)[0] + "/")
                   and re.search(suffix, u)}, key=lambda u: u.split("/")[-1], reverse=True)


def notices(key: str, fetch=download) -> list[dict]:
    import json
    if not re.fullmatch(r"\d[0-9A-Z]{3}|\d{8}", key):
        raise ValueError("key")
    limit = 2000 if len(key) == 8 else 100
    payload = json.loads(fetch(f"https://webapi.yanoshin.jp/webapi/tdnet/list/{key}.json?limit={limit}"))
    rows = []
    for item in payload["items"]:
        x = item["Tdnet"]
        doc = re.fullmatch(r"(?:https://webapi\.yanoshin\.jp/rd\.php\?)?https://www\.release\.tdnet\.info/inbs/(\d{12,25})\.pdf", x["document_url"])
        code = str(x["company_code"])
        if len(code) == 5 and code.endswith("0"):
            code = code[:4]
        stamp = x["pubdate"]
        if not doc or not re.fullmatch(r"\d[0-9A-Z]{3,4}", code) or key not in (code, stamp[:10].replace("-", "")):
            raise ValueError("disclosure scope")
        rev=re.search(r"/(09[0-9]{16})\.zip$",x.get("url_xbrl") or "")
        revision=rev[1] if rev and rev[1][4:]==doc[1][4:] and "配当" in x["title"] else None
        rows.append(dict(code=code, revision=revision, pub=stamp, pdf=doc[1], name=x["company_name"], title=x["title"]))
    if len(rows) > limit or (len(key) == 8 and len(rows) != int(payload["total_count"])):
        raise ValueError("partial feed")
    return sorted(rows, key=lambda x: (x["pub"], x["pdf"]), reverse=True)


def document(row: dict, pages: int, fetch=download) -> tuple[str, str]:
    if not re.fullmatch(r"\d[0-9A-Z]{3}", row["code"]) or not re.fullmatch(r"\d{12,25}", row["pdf"]):
        raise ValueError("pdf")
    for address in ("https://www.release.tdnet.info/inbs/", "https://www2.jpx.co.jp/disc/"+row["code"]+"0/"):
        try:
            raw = fetch(address + row["pdf"] + ".pdf")
            with pdfplumber.open(io.BytesIO(raw)) as doc:
                text = "\n".join(p.extract_text() or "" for p in doc.pages[:pages])
            if text.strip():
                return text, hashlib.sha256(raw).hexdigest()
        except Exception:
            continue
    raise ValueError("unreadable document")


def observation(a: Action, doc: str, sha: str) -> dict:
    return dict(code=a.code, ex=str(a.ex_date), record=str(a.record_date), kind=a.kind,
                ratio=[str(a.after), str(a.before)] if a.status == "confirmed" else None,
                status=a.status, source=a.source, doc=doc, sha=sha)


def resolve(a: Action, fetch=download) -> dict | None:
    if a.kind not in ("split", "consolidation"):
        return None
    word = "分割" if a.kind == "split" else "併合"
    matches = [x for x in notices(a.code, fetch) if word in x["title"] and "分割会社" not in x["title"]]
    corrections = []
    for x in matches[:3]:
        text, sha = document(x, 5, fetch)
        try:
            action = parse_disclosure_ratio(text, a, x["title"])
        except PriceBasisError:
            # A share-count correction can leave the ratio unchanged. Require both
            # ratios and the dated original, never use the count alone.
            body = re.sub(r"[\s,]", "", unicodedata.normalize("NFKC", text))
            counts = re.findall(r"分割前の発行済株式総数(\d+)株.{0,60}?分割後の発行済株式総数(\d+)株",body)
            if ("訂正" in x["title"] and len(counts)==2 and all(int(b)>0 for b,_ in counts)
                    and "訂正後" in body and "分割の割合" not in body and "基準日の変更" not in body
                    and len({Fraction(int(n),int(b)) for b,n in counts})==1):
                corrections.append((x["pdf"],sha,Fraction(int(counts[0][1]),int(counts[0][0]))))
                continue
            if re.search("中止|撤回|変更|訂正", x["title"]):
                return None
            continue
        if action.status == "confirmed" and (action.after > action.before) != (a.kind == "split"):
            return None
        if any(Fraction(action.after)/Fraction(action.before) != ratio for _,_,ratio in corrections):
            return None
        out = observation(action, x["pdf"], sha)
        if x['revision']:
            out.update(revision=x['revision'],pub=x['pub'])
        if corrections:
            out["corrections"] = [[doc,h] for doc,h,_ in corrections]
        return out
    return None


def refresh(previous: dict, today: date, fetch=download, cap: int = 12) -> dict:
    events = {k: dict(v) for k, v in previous.get("events", {}).items()}
    schedules = links(SCHEDULE_URL, r"/\d{8}\.xls$", fetch)
    if not schedules:
        raise ValueError("schedule unavailable")
    url = schedules[0]
    raw = fetch(url)
    sha = hashlib.sha256(raw).hexdigest()
    asof = date.fromisoformat(url.split("/")[-1][:8])
    if str(asof) < previous.get("asof", START) or asof > today:
        raise ValueError("stale schedule")
    current = {}
    for a in parse_schedule_xls(raw, url):
        if str(a.ex_date) <= START:
            continue
        key = f"{a.code}/{a.ex_date}/{a.kind}"
        if key in current:
            raise ValueError("duplicate official event")
        current[key] = a
        old = events.get(key, {})
        if old.get("source") == "jpx_monthly":
            continue
        if old.get("record") != str(a.record_date) or old.get("status") not in ("confirmed","cancelled"):
            events[key] = dict(observation(a, url, sha),attempts=old.get("attempts",0))
    for key, row in events.items():
        if key not in current and row["ex"] >= str(asof) and row["source"] != "jpx_monthly":
            row.update(status="needs_review", ratio=None)
    monthly = previous.get("monthly", "")
    for root in [MONTHLY_URL] + ([urljoin(MONTHLY_URL,"00-archives-01.html")] if today.month == 1 else []):
        try:
            urls = links(root, r"/17_kenri\d{4}\.pdf$", fetch)
            for doc in urls[:2]:
                month = doc[-8:-4]
                if month < "2612" or month < monthly:
                    continue
                pdf = fetch(doc)
                parsed = parse_monthly_pdf(pdf, doc)
                if not parsed:
                    continue
                digest = hashlib.sha256(pdf).hexdigest()
                for a in parsed:
                    if str(a.ex_date) > START:
                        events[f"{a.code}/{a.ex_date}/{a.kind}"] = observation(a, doc, digest)
                monthly = max(monthly, month)
        except Exception:
            continue
    # Keep trying unresolved ratios even after the ex-date leaves the schedule.
    for key, row in events.items():
        if key not in current and row["status"]=="needs_ratio" and row["ex"]<str(asof):
            current[key]=Action(row["code"],date.fromisoformat(row["ex"]),Decimal(1),Decimal(1),
                                row["kind"],"needs_ratio",record_date=date.fromisoformat(row["record"]))
    pending = [(key,a) for key,a in current.items() if events[key]["source"]!="jpx_monthly"
               and events[key]["status"]!="cancelled" and
               (not events[key]["ratio"] or events[key].get("checked")!=sha)]
    pending.sort(key=lambda pair: (events[pair[0]].get("attempts",0), pair[1].ex_date))
    for key, action in pending[:cap]:
        try:
            found = resolve(action, fetch)
        except Exception:
            found = None
        if found:
            events[key] = dict(found,checked=sha)
        else:
            events[key]["attempts"] = previous.get("events", {}).get(key, {}).get("attempts", 0) + 1
    return dict(asof=str(asof), url=url, sha=sha, monthly=monthly, events=events)


def after_split(row: dict, day: str, raw: bytes, prior: str) -> list | None:
    """Use only two post-event sessions. Never infer the split from a price jump."""
    import json
    from datetime import datetime, timezone, timedelta
    from math import isfinite
    if row["status"]!="confirmed" or not row["ex"]<=prior<day:
        return None
    code=row["code"]
    data=json.loads(raw)["chart"]["result"][0]
    meta=data['meta']
    def local(t):
        return datetime.fromtimestamp(t,timezone(timedelta(hours=9))).date().isoformat()
    if meta['symbol']!=code+'.T' or meta['currency']!='JPY' or local(meta['regularMarketTime'])!=day:
        return None
    dates=list(map(local,data['timestamp']))
    q=data['indicators']['quote'][0]
    splits=list(data.get('events',{}).get('splits',{}).values())
    if len(splits)!=1 or local(splits[0]['date'])!=row['ex']:
        return None
    n,b=map(Decimal,row['ratio'])
    if n*Decimal(str(splits[0]['denominator']))!=b*Decimal(str(splits[0]['numerator'])):
        return None
    if dates[-2:]!=[prior,day] or len(set(dates))!=len(dates):
        return None
    for i in (-2,-1):
        o,h,l,c,v=[q[k][i] for k in ('open','high','low','close','volume')]
        if not all(isinstance(x,(int,float)) and isfinite(x) and x>0 for x in (o,l,h,c,v)) or l>min(o,c) or h<max(o,c):
            return None
    if abs(c-meta['regularMarketPrice'])>.005:
        return None
    return [code,round(c,4),round(q['close'][-2],4),v]


def supplemental(rights: dict, day: str, prior: str, rows: dict, fetch=download) -> list:
    out=[]
    missing=[r for r in rights["events"].values() if r["code"] not in rows and r['status']=='confirmed'
             and r['ex']<=prior<day and (date.fromisoformat(day)-date.fromisoformat(r['ex'])).days<15]
    for item in missing[:30]:
        code=item['code']
        if not re.fullmatch(r'\d[0-9A-Z]{3}',code):
            continue
        url=f'https://query1.finance.yahoo.com/v8/finance/chart/{code}.T?interval=1d&range=1mo&events=splits'
        try:
            price=after_split(item,day,fetch(url),prior)
            if price and price not in out:
                out.append(price)
        except Exception:
            continue
    return out
