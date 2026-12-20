import { rank } from './rank.mjs';
const bind = (db, s, ...args) => db.prepare(s).bind(...args);
const iso = (ms) => new Date(ms + 32400000).toISOString().slice(0, 10);
function insist(ok) {
  if (!ok) throw Error('invalid feed');
}
const value = (n) => (Number.isFinite(n) ? n : null);
export function financial(a, start, day) {
  insist(
    Number.isInteger(a.total) &&
      a.total >= 3000 &&
      a.total <= 6500 &&
      a.offset === start &&
      a.results.length === Math.min(200, a.total - start),
  );
  return a.results.map((r) => {
    const m = r.metrics;
    insist(
      /^\d{3}[\dA-Z]$/.test(r.ticker) &&
        r.span === 'FY' &&
        r.filing_status === 'filing' &&
        r.period_end <= day &&
        r.latest_filing_date <= day &&
        r.name_ja &&
        /^[A-Z0-9]{8}$/.test(r.source_doc_id) &&
        m,
    );
    return [
      r.ticker,
      r.name_ja,
      r.period_end,
      r.source_doc_id,
      r.reporting_standard,
      r.basis,
      value(m.revenue_growth),
      value(m.roe),
      value(m.operating_margin),
      value(m.equity_ratio),
      r.currency === 'JPY' ? value(m.eps) : null,
      r.currency === 'JPY' ? value(m.bvps) : null,
      value(m.eps_growth),
      value(m.net_margin),
      r.latest_filing_date,
    ];
  });
}
export function news(a, day) {
  insist(
    Number.isSafeInteger(a.total_count) &&
      a.total_count >= 0 &&
      a.items.length <= a.total_count,
  );
  const ids = new Set();
  return a.items.map(({ Tdnet: n }) => {
    const pdf =
      /^(?:https:\/\/webapi\.yanoshin\.jp\/rd\.php\?)?https:\/\/www\.release\.tdnet\.info\/inbs\/(\d{12,25})\.pdf$/.exec(
        n.document_url,
      );
    insist(
      pdf &&
        n.pubdate.slice(0, 10) === day &&
        /^\d+$/.test(n.id) &&
        !ids.has(n.id) &&
        n.title &&
        /^[0-9A-Z]{4,5}$/.test(n.company_code),
    );
    ids.add(n.id);
    return [
      n.id,
      n.pubdate,
      n.company_code.length === 5 && n.company_code.endsWith('0')
        ? n.company_code.slice(0, 4)
        : n.company_code,
      n.title,
      pdf[1],
    ];
  });
}
async function get(url) {
  const r = await fetch(url, {
    redirect: 'manual',
    signal: AbortSignal.timeout(15000),
  });
  if (!r.ok) throw Error('feed HTTP ' + r.status);
  return r.json();
}
export async function notices(db, day, now, getter = get) {
  const a = await getter(
    'https://webapi.yanoshin.jp/webapi/tdnet/list/' +
      day.replaceAll('-', '') +
      '.json?limit=2000',
  );
  const rows = new Map();
  for (const row of news(a, day)) rows.set(row[0], row);
  const writes = [],
    items = [...rows.values()];
  for (let i = 0; i < items.length; i += 180) {
    writes.push(
      bind(
        db,
        "INSERT OR IGNORE INTO notice_item SELECT ?,json_extract(v.value,'$[0]'),json_extract(v.value,'$[1]'),json_extract(v.value,'$[2]'),json_extract(v.value,'$[3]'),json_extract(v.value,'$[4]') FROM json_each(?) v",
        day,
        JSON.stringify(items.slice(i, i + 180)),
      ),
    );
  }
  writes.push(
    bind(
      db,
      'INSERT INTO notice_run VALUES(?,?,?,?) ON CONFLICT(day) DO UPDATE SET tick=excluded.tick,total=excluded.total,complete=excluded.complete WHERE excluded.tick>notice_run.tick',
      day,
      now,
      a.total_count,
      Number(rows.size === a.total_count),
    ),
  );
  await db.batch(writes);
}
export async function finances(db, day, now, getter = get) {
  if (await bind(db, 'SELECT day FROM report_ready WHERE day=?', day).first())
    return;
  const last = await bind(
    db,
    'SELECT start,total FROM report_page WHERE day=? ORDER BY start DESC LIMIT 1',
    day,
  ).first();
  const start = last ? last.start + 200 : 0;
  if (!last || start < last.total) {
    const a = await getter(
      'https://hachiquant.com/api/v1/screener?limit=200&offset=' + start,
    );
    const rows = financial(a, start, day);
    insist(!last || last.total === a.total);
    const body = JSON.stringify(rows);
    const digest = Array.from(
      new Uint8Array(
        await crypto.subtle.digest('SHA-256', new TextEncoder().encode(body)),
      ),
      (x) => x.toString(16).padStart(2, '0'),
    ).join('');
    await db.batch([
      bind(db, 'INSERT OR IGNORE INTO report_block VALUES(?,?)', digest, body),
      bind(
        db,
        'INSERT OR IGNORE INTO report_page VALUES(?,?,?,?)',
        day,
        start,
        a.total,
        digest,
      ),
    ]);
    return;
  }
  const ok = await bind(
    db,
    "SELECT count(*) n, count(distinct json_extract(v.value,'$[0]')) codes FROM report_page p JOIN report_block b USING(digest),json_each(b.body) v WHERE p.day=?",
    day,
  ).first();
  insist(ok.n === last.total && ok.codes === last.total);
  await bind(
    db,
    'INSERT OR IGNORE INTO report_ready VALUES(?,?,?)',
    day,
    ok.n,
    now,
  ).run();
}
export async function feedTick(db, now) {
  const day = iso(now);
  const t = new Date(now + 32400000);
  const hhmm = t.getUTCHours() * 100 + t.getUTCMinutes();
  let task,
    stamp = day;
  if ([815, 1615, 1815, 2045, 2215].includes(hhmm)) task = 'news';
  else if (hhmm === 825 || hhmm === 2115) {
    task = 'news';
    stamp = iso(now - 86400000);
  } else if (hhmm >= 1900 && hhmm < 2155)
    task = 'financial';
  else if (t.getUTCMinutes() % 5 === 1) {
    task = 'news';
    const days = Array.from({ length: 6 }, (_, i) => iso(now - i * 86400000));
    const gap = await bind(
      db,
      'SELECT day,complete FROM notice_run WHERE day BETWEEN ? AND ?',
      days[5],
      day,
    ).all();
    // Missing historical days may retry. Do not poll today's feed every five minutes.
    stamp = days.slice(1).find((x) => !gap.results.some((r) => r.day === x));
    if (!stamp) return false;
  } else return false;
  const prior = await bind(
    db,
    'SELECT tick,result FROM update_clock WHERE task=?',
    task,
  ).first();
  if (prior && prior.result === 'failed' && now - prior.tick < 900000)
    return false;
  if (task === 'financial' && prior?.result === 'ready ' + day) return false;
  let result = 'failed';
  try {
    if (task === 'news') await notices(db, stamp, now);
    else await finances(db, day, now);
    result =
      task === 'financial' &&
      (await bind(db, 'SELECT day FROM report_ready WHERE day=?', day).first())
        ? 'ready ' + day
        : stamp;
    if (task === 'financial' && result === 'ready ' + day) {
      result = 'failed';
      await rank(db, day, now);
      result = 'ready ' + day;
    }
  } finally {
    await bind(
      db,
      'INSERT OR REPLACE INTO update_clock VALUES(?,?,?)',
      task,
      now,
      result,
    ).run();
  }
  return true;
}
