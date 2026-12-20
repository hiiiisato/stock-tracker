import test from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { readFileSync } from 'node:fs';
import { slot, tick } from './worker.mjs';
import { reports } from './report.mjs';
import { parsePage } from './parse.mjs';

const time = Date.parse('2026-12-21T00:05:00Z');
function env() {
  const sql = new DatabaseSync(':memory:');
  sql.exec(readFileSync(new URL('schema.sql', import.meta.url), 'utf8'));
  const DB = {
    prepare(q) {
      const s = sql.prepare(q);
      function bind(...args) {
        return {
          first: () => s.get(...args),
          run: () => ({ meta: s.run(...args) }),
        };
      }
      return { ...bind(), bind };
    },
    batch(statements) {
      sql.exec('begin');
      try {
        const res = statements.map((s) => s.run());
        sql.exec('commit');
        return res;
      } catch (e) {
        sql.exec('rollback');
        throw e;
      }
    },
  };
  return { DB, sql, STAGE: { get: async () => null } };
}
const entry = {
  TradeDate: '20261218',
  Stocks:
    '/automation/markets/statistics-equities/daily/files/202612/stq_20261218.pdf',
};
test('no public route, one independent clock', () => {
  const c = JSON.parse(
    readFileSync(new URL('wrangler.example.json', import.meta.url)),
  );
  assert.equal(c.workers_dev, false);
  assert.equal(c.preview_urls, false);
  assert.deepEqual(c.triggers.crons, ['* * * * *']);
  assert.equal(c.d1_databases[0].database_name, 'stock-review-daily');
});
test('Japan schedule incl weekend and evening', () => {
  for (const h of ['08:35', '09:05', '11:05', '16:05', '18:00', '20:30']) {
    assert.ok(slot(Date.parse('2026-12-21T' + h + ':00+09:00')));
    assert.equal(slot(Date.parse('2026-12-19T' + h + ':00+09:00')), false);
  }
});
test('fixed origin and published date only', async () => {
  const data = [
    entry,
    { ...entry, Stocks: 'https://invalid.test/' },
    { ...entry, TradeDate: '20261221' },
  ];
  const days = await reports(
    async (u) =>
      Response.json({ TableDatas: u.includes('202612') ? data : [] }),
    time,
  );
  assert.deepEqual(days, [
    { date: '2026-12-18', url: 'https://www.jpx.co.jp' + entry.Stocks },
  ]);
});
test('listing retry, repeated dates do not replace work', async (t) => {
  const e = env();
  const mock = t.mock.method(
    globalThis,
    'fetch',
    async () => new Response(null, { status: 429 }),
  );
  await assert.rejects(tick(e, time));
  await tick(e, time + 60000);
  assert.equal(mock.mock.callCount(), 1);
  mock.mock.mockImplementation(async (u) =>
    Response.json({ TableDatas: u.includes('202612') ? [entry] : [] }),
  );
  await tick(e, time + 3600000);
  e.sql.exec("UPDATE daily_job SET page=8,state='reading'");
  await tick(e, Date.parse('2026-12-21T02:05:00Z'));
  assert.equal(e.sql.prepare('SELECT page FROM daily_job').get().page, 8);
});
test('missing scratch data pauses only the affected day; no zero close inserted', async () => {
  const e = env();
  e.sql.exec(
    "INSERT INTO update_clock VALUES('listing',1797811500000,'ok'); INSERT INTO daily_job(day,source,state,updated) VALUES('2026-12-18','x','reading',1)",
  );
  for (let i = 1; i <= 4; i++)
    await assert.rejects(tick(e, time + i * 300000), /stage unavailable/);
  await tick(e, time + 1500000);
  assert.equal(
    e.sql.prepare('SELECT state FROM daily_job').get().state,
    'held',
  );
  assert.equal(
    e.sql.prepare('SELECT count(*) n FROM observed_close').get().n,
    0,
  );
});
test('coverage check rejects partial day', async () => {
  const e = env();
  e.sql.exec(
    "INSERT INTO update_clock VALUES('listing',1797811500000,'ok'); INSERT INTO daily_job(day,source,state,updated) VALUES('2026-12-18','x','checking',1)",
  );
  await tick(e, time + 60000);
  assert.equal(
    e.sql.prepare('SELECT state FROM daily_job').get().state,
    'held',
  );
  assert.throws(
    () => parsePage(new Uint8Array(80), 0, '2026-12-18', 1),
    /stream/,
  );
});

import { financial, finances, news, notices, feedTick } from './feeds.mjs';
import { rank } from './rank.mjs';
const annual = (i) => ({
  ticker: String(1000 + i),
  span: 'FY',
  filing_status: 'filing',
  period_end: '2026-03-31',
  latest_filing_date: '2026-05-05',
  name_ja: 'test',
  source_doc_id: 'S1001234',
  currency: 'JPY',
  metrics: {
    roe: 0.1,
    operating_margin: 0.2,
    revenue_growth: i % 2 ? 0.1 : 0.09,
    eps: 0,
  },
});
const sample = (start) => ({
  offset: start,
  total: 3000,
  results: Array.from({ length: 200 }, (_, i) => annual(start + i)),
});
function financialEnv() {
  const e = env();
  e.sql.exec(readFileSync(new URL('feeds.sql', import.meta.url), 'utf8'));
  return e;
}
test('currency guards, missing inputs, genuine zero and duplicate-page checks', () => {
  const a = sample(0);
  a.results[1].currency = 'USD';
  const rows = financial(a, 0, '2026-12-18');
  assert.equal(rows[0][10], 0);
  assert.equal(rows[0][11], null);
  assert.equal(rows[1][10], null);
  assert.throws(() => financial(a, 200, '2026-12-18'));
  a.results[0].span = 'H1';
  assert.throws(() => financial(a, 0, '2026-12-18'));
});
test('daily complete snapshot only, ranking and tied percentiles, idempotence', async () => {
  const e = financialEnv(),
    day = '2026-12-21';
  const getter = async (url) =>
    sample(+new URL(url).searchParams.get('offset'));
  for (let i = 0; i < 15; i++) await finances(e.DB, day, time, getter);
  assert.equal(e.sql.prepare('SELECT count(*) n FROM report_ready').get().n, 0);
  await finances(e.DB, day, time, getter);
  await rank(e.DB, day, time);
  await rank(e.DB, day, time + 60000);
  const row = e.sql.prepare('SELECT * FROM daily_screen').get();
  assert.equal(row.eligible, 3000);
  assert.equal(row.matches, 1500);
  assert.equal(row.tick, time);
  assert.deepEqual(JSON.parse(row.candidates)[0], ['1001', 50, 0, 0]);
});
test('mid-stream quota failure retains previous values and same offset', async () => {
  const e = financialEnv();
  const day = '2026-12-21';
  await finances(e.DB, day, time, async () => sample(0));
  await assert.rejects(
    finances(e.DB, day, time, async () => {
      throw Error('429');
    }),
  );
  assert.equal(
    e.sql.prepare('SELECT max(start) n FROM report_page').get().n,
    0,
  );
  assert.equal(e.sql.prepare('SELECT count(*) n FROM report_ready').get().n, 0);
});
test('TDnet origin, date, duplicates and incomplete list', async () => {
  const e = financialEnv();
  const obj = {
    total_count: 2,
    items: [
      {
        Tdnet: {
          id: '9',
          pubdate: '2026-12-18 15:32:00',
          company_code: '130A0',
          title: '<test>',
          document_url:
            'https://www.release.tdnet.info/inbs/140120261218599674.pdf',
        },
      },
    ],
  };
  for (let i = 0; i < 2; i++)
    await notices(e.DB, '2026-12-18', time + i, async () => obj);
  assert.equal(e.sql.prepare('SELECT count(*) n FROM notice_item').get().n, 1);
  assert.equal(
    e.sql.prepare('SELECT code FROM notice_item').get().code,
    '130A',
  );
  assert.equal(
    e.sql.prepare('SELECT complete FROM notice_run').get().complete,
    0,
  );
  assert.throws(() => news(obj, '2026-12-17'));
  obj.items[0].Tdnet.document_url = 'https://example.org/12345.pdf';
  assert.throws(() => news(obj, '2026-12-18'));
});
test('automatic evening completion commits screen before marking ready', async (t) => {
  const e = financialEnv();
  t.mock.method(globalThis, 'fetch', async (url) =>
    Response.json(sample(+new URL(url).searchParams.get('offset'))),
  );
  const start = Date.parse('2026-12-22T19:00:00+09:00');
  for (let i = 0; i <= 15; i++) await feedTick(e.DB, start + i * 60000);
  assert.equal(
    e.sql.prepare('SELECT result FROM update_clock').get().result,
    'ready 2026-12-22',
  );
  assert.equal(
    e.sql.prepare('SELECT matches FROM daily_screen').get().matches,
    1500,
  );
});
test('fresh finance after market close, no second download, notices still run', async(t)=>{
 const e=financialEnv();
 let financeCalls=0,noticeCalls=0;
 t.mock.method(globalThis,'fetch',async url=>{
  if(url.includes('yanoshin')){noticeCalls++;return Response.json({total_count:0,items:[]})}
  financeCalls++;
  return Response.json(sample(Number(new URL(url).searchParams.get('offset'))));
 });
 const at=h=>Date.parse('2026-12-22T'+h+':00+09:00');
 for(const h of ['01:00','08:15','16:15','18:15'])await feedTick(e.DB,at(h));
 assert.equal(financeCalls,0);assert.equal(noticeCalls,3);
 for(let i=0;i<30;i++)await feedTick(e.DB,at('19:00')+i*60000);
 assert.equal(financeCalls,15);
 await feedTick(e.DB,at('20:45'));await feedTick(e.DB,at('21:00'));
 assert.equal(financeCalls,15);assert.equal(noticeCalls,4);
});
