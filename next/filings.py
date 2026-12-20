"""TDnet read-only comparison. Never open a database or publish partial observations."""
from datetime import date
from hashlib import sha256
from io import BytesIO
import re
from zipfile import ZipFile

import financials_tdnet as legacy


def parse(item: dict, raw: bytes) -> dict:
    with ZipFile(BytesIO(raw)) as archive:
        docs = [x for x in archive.infolist()
                if '/Summary/' in x.filename and x.filename.endswith('-ixbrl.htm')]
        if len(docs) != 1 or docs[0].file_size > 5_000_000:
            raise ValueError('ambiguous or oversized summary')
    s = legacy._parse_zip(raw)
    code = (s.meta('SecuritiesCode') or '').strip()[:4]
    title = s.meta('DocumentName') or ''
    if code != item['code'] or '決算短信' not in title:
        raise ValueError('identity')
    quarter = (s.meta('QuarterlyPeriod') or '').strip()
    if quarter not in ('', '1', '2', '3', '4'):
        raise ValueError('period')
    interim = quarter in ('1', '2', '3')
    prefix = f'CurrentAccumulatedQ{quarter}Duration' if interim else 'CurrentYearDuration'
    key = s._pick_ctx(prefix, prefix)
    published = item['disclosed'].date()
    entries = []
    for kind, ctx in [
        ('cumulative' if interim else 'annual', key),
        ('forecast_annual', legacy._forecast_ctx(s, 'CurrentYearDuration' if interim else 'NextYearDuration')),
        ('forecast_half', legacy._forecast_ctx(s, 'CurrentAccumulatedQ2Duration' if interim else 'NextAccumulatedQ2Duration')),
    ]:
        if not ctx:
            continue
        _, start, end = s.ctx[ctx]
        if not start or not end or date.fromisoformat(start) > date.fromisoformat(end):
            raise ValueError('duration')
        if not kind.startswith('forecast') and date.fromisoformat(end) > published:
            raise ValueError('future actual')
        values = {k: s.val(elements, ctx) for k, elements in [
            ('revenue', legacy._EL_REVENUE), ('operating_income', legacy._EL_OP),
            ('ordinary_income', legacy._EL_ORDINARY), ('net_income', legacy._EL_NET)]}
        if kind == 'forecast_annual':
            values['dps'] = legacy._forecast_annual_dps(s, interim)
        if any(v is not None for v in values.values()):
            entries.append(dict(kind=kind, context=ctx, start=start, end=end, values=values))
    if not entries:
        raise ValueError('no usable values')
    return dict(code=code, published=item['disclosed'].isoformat(),
                source=item['xbrl_url'], digest=sha256(raw).hexdigest(),
                standard=legacy._accounting_standard(title), title=title, entries=entries)


def retrieve(item: dict) -> bytes:
    url = item['xbrl_url']
    if not re.fullmatch(r'https://www\.release\.tdnet\.info/inbs/[0-9]+\.zip', url):
        raise ValueError('unexpected source')
    with legacy.requests.get(url, headers=legacy._HEADERS, timeout=15,
                             allow_redirects=False, stream=True) as response:
        if response.status_code != 200:
            raise ValueError('source unavailable')
        data = response.raw.read(10_000_001)
        if len(data) > 10_000_000:
            raise ValueError('oversized archive')
        return data


def compare(docs: list[dict]) -> list[dict]:
    """Retain all source links and isolate contradictory or irregular figures."""
    groups = {}
    for doc in docs:
        for entry in doc['entries']:
            key = (doc['code'], doc['published'], entry['kind'], entry['start'], entry['end'])
            days = (date.fromisoformat(entry['end']) - date.fromisoformat(entry['start'])).days + 1
            reasons = set()
            if entry['kind'] in ('annual', 'forecast_annual') and not 360 <= days <= 371:
                reasons.add('nonstandard_period')
            if 'ＲＥＩＴ' in doc['title'] or 'REIT' in doc['title']:
                reasons.add('reit')
            row = groups.setdefault(key, dict(code=doc['code'], published=doc['published'],
                                              entry=entry, standard=doc['standard'],
                                              sources={}, hold=set()))
            row['sources'][doc['digest']] = doc['source']
            row['hold'].update(reasons)
            if row['entry'] != entry or row['standard'] != doc['standard']:
                row['hold'].add('conflict')
    for row in groups.values():
        row['hold'] = sorted(row['hold'])
        if 'conflict' in row['hold']:
            row['entry'] = {**row['entry'], 'values': None}
    return list(groups.values())
