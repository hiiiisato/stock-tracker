import {filingTick} from './filing-job.mjs';
import { feedTick } from './feeds.mjs';
import { reports } from './report.mjs';
import { parsePage } from './parse.mjs';
// Keep each chunk small. Overlap permits decoding a page crossing a chunk boundary.
const width = 256 * 1024,
  overlap = 65536;
const stmt = (db, sql, ...args) => db.prepare(sql).bind(...args);
const note = (db, task, now, result) =>
  stmt(
    db,
    'INSERT INTO update_clock VALUES(?,?,?) ON CONFLICT(task) DO UPDATE SET tick=excluded.tick,result=excluded.result WHERE tick<excluded.tick',
    task,
    now,
    result,
  ).run();
export function slot(now) {
  const jst = new Date(now + 32400000);
  const hm = jst.getUTCHours() * 100 + jst.getUTCMinutes();
  return (
    [835, 905, 1105, 1605, 1800, 2030].includes(hm) &&
    ![0, 6].includes(jst.getUTCDay())
  );
}
async function discover(db, now) {
  const days = await reports(fetch, now);
  await db.batch(
    days
      .filter((d) => d.date >= '2026-12-14')
      .map((d) =>
        stmt(
          db,
          'INSERT OR IGNORE INTO daily_job(day,source,updated) VALUES(?,?,?)',
          d.date,
          d.url,
          now,
        ),
      ),
  );
  await note(db, 'listing', now, days[0].date);
}
async function stage(env, j, now) {
  const d = j.day.replaceAll('-', '');
  const expected =
    'https://www.jpx.co.jp/automation/markets/statistics-equities/daily/files/' +
    d.slice(0, 6) +
    '/stq_' +
    d +
    '.pdf';
  if (j.source !== expected) throw Error('origin');
  const response = await fetch(expected, {
    redirect: 'manual',
    signal: AbortSignal.timeout(25000),
  });
  if (response.status !== 200) throw Error('http ' + response.status);
  const data = new Uint8Array(await response.arrayBuffer());
  if (
    data.length < 2000000 ||
    data.length > 10000000 ||
    data[0] !== 37 ||
    data[1] !== 80
  )
    throw Error('pdf size');
  const version = crypto.randomUUID();
  // Each read contains enough overlap for a complete compressed page.
  for (let i = 0; i < Math.min(data.length, 4 * 1024 * 1024); i += width) {
    await env.STAGE.put(
      version + ':' + i,
      data.subarray(i, i + width + overlap),
      { expirationTtl: 172800 },
    );
  }
  await stmt(
    env.DB,
    "UPDATE daily_job SET state='reading', version=?, bytes=?, updated=?, due=?,fault=NULL,attempt=0 WHERE day=? AND state='queued' AND updated=?",
    version,
    data.length,
    now,
    now + 60000,
    j.day,
    j.updated,
  ).run();
}
async function read(env, j, now) {
  const start = Math.floor(j.pos / width) * width;
  const bytes = await env.STAGE.get(j.version + ':' + start, 'arrayBuffer');
  if (!bytes) throw Error('stage unavailable');
  let page = j.page,
    pos = j.pos,
    done = false;
  const rows = [];
  for (let i = 0; i < 3 && pos < start + width; i++) {
    const item = parsePage(new Uint8Array(bytes), pos - start, j.day, page);
    if (!item) {
      done = true;
      break;
    }
    for (const [code, c] of item.rows) rows.push([code, c, page]);
    page++;
    pos = item.offset + start;
  }
  const db = env.DB;
  // Never advance the cursor separately from inserting the page. A stale tick inserts zero rows.
  const sql = [
    stmt(
      db,
      `INSERT INTO observed_close(day,code,close,page)
 SELECT ?,json_extract(value,'$[0]'),json_extract(value,'$[1]'),json_extract(value,'$[2]') FROM json_each(?)
 WHERE EXISTS(SELECT 1 FROM daily_job WHERE day=? AND version=? AND page=? AND state='reading')`,
      j.day,
      JSON.stringify(rows),
      j.day,
      j.version,
      j.page,
    ),
    stmt(
      db,
      `UPDATE daily_job SET state=?,pos=?,page=?,attempt=0,updated=?,due=0,fault=NULL
 WHERE day=? AND version=? AND page=? AND state='reading'`,
      done ? 'checking' : 'reading',
      pos,
      page,
      now,
      j.day,
      j.version,
      j.page,
    ),
  ];
  await db.batch(sql);
}
async function check(db, j, now) {
  const { n, t } = await stmt(
    db,
    'SELECT count(*) n,count(close) t FROM observed_close WHERE day=?',
    j.day,
  ).first();
  const ok = n >= 4000 && n < 6000 && t >= n * 0.85;
  await stmt(
    db,
    "UPDATE daily_job SET state=?,total=?,trades=?,updated=?,fault=? WHERE day=? AND state='checking'",
    ok ? 'observed' : 'held',
    n,
    t,
    now,
    ok ? null : 'coverage',
    j.day,
  ).run();
}
export async function tick(env, now) {
  const db = env.DB;
  const clock = await db
    .prepare("SELECT tick,result FROM update_clock WHERE task='listing'")
    .first();
  if (
    !clock ||
    slot(now) ||
    (clock.result === 'failed' && now - clock.tick >= 3600000) ||
    now - clock.tick >= 3 * 86400000
  ) {
    try {
      await discover(db, now);
    } catch (e) {
      await note(db, 'listing', now, 'failed');
      throw e;
    }
    return;
  }
  const job = await stmt(
    db,
    `SELECT * FROM daily_job WHERE state IN ('queued','reading','checking') AND due<=? ORDER BY day DESC LIMIT 1`,
    now,
  ).first();
  if (!job) return 'idle';
  // A killed invocation leaves a durable attempt and does not restart endlessly.
  const claim = await stmt(
    db,
    `UPDATE daily_job SET attempt=attempt+1,due=?,updated=?,fault='interrupted'
 WHERE day=? AND updated=? AND due<=? AND attempt<4`,
    now + 120000,
    now,
    job.day,
    job.updated,
    now,
  ).run();
  if (!claim.meta.changes) {
    await stmt(
      db,
      "UPDATE daily_job SET state='held' WHERE day=? AND attempt>=4 AND due<=?",
      job.day,
      now,
    ).run();
    return;
  }
  job.updated = now;
  try {
    if (job.state === 'queued') await stage(env, job, now);
    else if (job.state === 'reading') await read(env, job, now);
    else await check(db, job, now);
  } catch (e) {
    const fault = String(e.message).slice(0, 80);
    await stmt(
      db,
      'UPDATE daily_job SET fault=?,due=? WHERE day=? AND updated=?',
      fault,
      now + (fault === 'http 429' ? 3600000 : 300000),
      job.day,
      now,
    ).run();
    throw e;
  }
}
export default {
  async scheduled(event, env) {
    if (
      !slot(event.scheduledTime) &&
      (await feedTick(env.DB, event.scheduledTime))
    )
      return;
    if(await tick(env,event.scheduledTime)==='idle')await filingTick(env.DB,event.scheduledTime);
  },
};
