"""Top ten, in published order. Never infer a non-disclosed issue."""
import calendar
from datetime import date
import hashlib
import re
import unicodedata

import fund_watch


def normalize(s: str) -> str:
    return unicodedata.normalize('NFKC', s)


def extract(key: str, raw: str) -> dict:
    text = normalize(raw)
    dates = set(re.findall(r'(20\d\d)年(\d{1,2})月(末|\d{1,2})日?基準', text))
    if key == 'yui2101':
        dates = set(re.findall(r'基準日:\s*(20\d\d)年(\d{1,2})月(末|\d{1,2})日', text))
    if len(dates) != 1:
        raise ValueError('date')
    y, m, d = dates.pop()
    end = calendar.monthrange(int(y), int(m))[1]
    asof = date(int(y), int(m), end if d == '末' else int(d))
    body = text.split('組入上位10銘柄', 1)[1].splitlines()[1:50]
    rows = {}
    for line in body:
        if len(rows) == 10:
            break
        pattern = r'^(\d+) (\d[0-9A-Z]{3}) (.+?) (?:プライム|スタンダード|グロース) .+? (\d+\.\d+)%'
        if key == 'saikou':
            pattern = r'(?:^| )(\d+) (\d[0-9A-Z]{3}|-) (.+?) \S+ (\d+\.\d+)%'
        elif key == 'yui2101':
            pattern = r'^()(\d[0-9A-Z]{3}) (.+?) (?:匠|人|共生) (\d+\.\d+)%'
        elif key == 'senko_japan':
            pattern = r'^(\d+) ()(.+?) \S+ (\d+\.\d+)$'
        elif key == 'obune_japan':
            pattern = r'^()()(.+?) \S+ (\d+\.\d+)%$'
        for rank, code, name, pct in re.findall(pattern, line):
            i = int(rank) if rank else len(rows)+1
            if i in rows or len(name) > 80 or (code == '-' and name != '非開示'):
                raise ValueError('format')
            rows[i] = dict(code=None if code in ('-', '') else code, name=name, weight_pct=float(pct))
    items = [rows[i] for i in range(1, 11)]
    weights = [r['weight_pct'] for r in items]
    disclosed = [r['code'] or r['name'] for r in items if r['name'] != '非開示']
    if (len(rows) != 10 or sorted(weights, reverse=True) != weights or
            min(weights) <= 0 or sum(weights) > 101 or len(disclosed) != len(set(disclosed))):
        raise ValueError('invalid holdings')
    return dict(date=str(asof), items=items)


def monthly(fund: dict, previous: dict, today: date) -> dict | None:
    pdf, url, _ = fund_watch.find_latest_report_pdf(fund)
    sha = hashlib.sha256(pdf).hexdigest()
    if previous.get('sha') == sha:
        return None
    text = fund_watch._extract_pdf_text(pdf, page_range=fund.get('page_range'))
    report = extract(fund['fund_key'], text)
    if report['date'] > str(today) or report['date'] < previous['date']:
        raise ValueError('out of range')
    if report['date'] == previous['date']:
        if [(i['code'],i['weight_pct']) for i in previous['items']] != [
                (i['code'],i['weight_pct']) for i in report['items']]:
            raise ValueError('revised report requires review')
        report = previous.copy()
    return dict(report, pdf=url, sha=sha)
