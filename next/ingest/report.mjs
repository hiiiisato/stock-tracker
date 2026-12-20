// Only accept the exchange's dated PDF links. Never follow an arbitrary URL.
const base =
  'https://www.jpx.co.jp/automation/markets/statistics-equities/daily/';
export async function reports(fetcher, now) {
  const today = new Date(now + 9 * 3600000)
    .toISOString()
    .slice(0, 10)
    .replaceAll('-', '');
  const latest = Number(today.slice(0, 6));
  const prior = latest % 100 === 1 ? latest - 89 : latest - 1;
  const available = [];
  for (const month of [latest, prior]) {
    const url = base + 'json/tsedaily_report_' + month + '.json';
    const r = await fetcher(url, {
      redirect: 'manual',
      signal: AbortSignal.timeout(6500),
      cf: {
        cacheEverything: true,
        cacheTtlByStatus: { '200-299': 3600, '400-599': 60 },
      },
    });
    if (r.status === 404) continue;
    if (!r.ok) throw Error('source ' + r.status);
    const rows = (await r.json()).TableDatas;
    if (!Array.isArray(rows)) throw Error('schema');
    const days = [];
    for (const { TradeDate: d, Stocks: s } of rows) {
      if (
        typeof d !== 'string' ||
        !/^\d{8}$/.test(d) ||
        !d.startsWith(String(month)) ||
        d >= today
      )
        continue;
      const iso = d.slice(0, 4) + '-' + d.slice(4, 6) + '-' + d.slice(6);
      if (new Date(iso).toISOString().slice(0, 10) !== iso) continue;
      const path = base + 'files/' + month + '/stq_' + d + '.pdf';
      if (s === new URL(path).pathname) days.push({ date: iso, url: path });
    }
    available.push(...days);
    if (available.length >= 5) break;
  }
  if (!available.length) throw Error('no report');
  return available.sort((a, b) => (a.date < b.date ? 1 : -1)).slice(0, 5);
}
