import { inflateSync } from 'node:zlib';
import { Buffer } from 'node:buffer';

const requireValue = (ok, reason) => {
  if (!ok) throw Error(reason);
};
function glyphs(text) {
  let result = '';
  for (let i = text.indexOf('\x00'); i >= 0; i = text.indexOf('\x00', i + 1)) {
    const c =
      text.charCodeAt(i + 1) === 92
        ? text.charCodeAt(i + 2)
        : text.charCodeAt(i + 1);
    result += String.fromCharCode(c + 29);
  }
  return result;
}
export function parsePage(bytes, offset, day, page) {
  const pdf = Buffer.from(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const start = pdf.indexOf('\nstream\n', offset);
  const end = pdf.indexOf('endstream', start + 8);
  requireValue(
    start >= offset &&
      start - offset < 1200 &&
      end > start &&
      end - start < 60000,
    'stream',
  );
  const body = inflateSync(pdf.subarray(start + 8, end), {
    maxOutputLength: 300000,
  }).toString('latin1');
  const head = /1 0 0 1 8\d(?:\.\d+)? 761\.2 Tm\n(.*?)\nET/s.exec(body);
  requireValue(head, 'header');
  const stamp = glyphs(head[1]);
  const date = day.split('-').map(Number).join('');
  const [year, month, dom] = head[1]
    .split('\n')[0]
    .split(/\x0b\xfb|\x06Z/)
    .map(glyphs);
  requireValue(
    year +
      '-' +
      month.padStart(2, '0') +
      '-' +
      dom.split('(')[0].padStart(2, '0') ===
      day,
    'wrong date',
  );
  if (stamp === date + '()2-1') return null;
  requireValue(stamp === date + '()1-' + page, 'date/page ' + stamp);
  const lines = new Map();
  for (const m of body.matchAll(
    /1 0 0 1 ([\d.]+) ([\d.]+) Tm\n(?:2 Tr\n)?[^\n]*\n(?:\/R9 6 Tf\n)?(-[\d.]+) (-[\d.]+) Td\n(?:0 Tr\n)?([^\n]+)/g,
  )) {
    if (Math.abs(+m[1] + Number(m[3]) - 74) > 0.01) continue;
    const code = glyphs(m[5]);
    requireValue(/^\d{3}[A-Z0-9]\d?$/.test(code), 'shifted code');
    lines.set((+m[2] + Number(m[4])).toFixed(2), { code });
  }
  for (const match of body.matchAll(
    /1 0 0 1 (74|(?:4[6789]|5[01]|7[0123456])\d(?:\.\d+)?) ([\d.]+) Tm\n([^\n]+)/g,
  )) {
    const [, x, y, block] = match;
    if (x === '74') {
      const code = glyphs(block);
      requireValue(
        /^\d{3}[A-Z0-9]\d?$/.test(code) && !lines.has(y),
        'code ' + code,
      );
      lines.set(y, { code });
    } else if (
      Number(x) >= 703.25 &&
      Number(x) < 763.25 &&
      !lines.has(y) &&
      x !== '723.25' &&
      x !== '724.05'
    ) {
      throw Error('missing code ' + x);
    } else if (lines.has(y)) {
      const row = lines.get(y);
      const key = Number(x) > 700 ? 'pm' : 'am';
      if (
        Number(x) < 463.25 ||
        Number(x) >= 763.25 ||
        (Number(x) >= 523.25 && Number(x) < 703.25)
      )
        continue;
      const v = glyphs(block).replaceAll(',', '');
      requireValue(
        row[key] === undefined &&
          (block.includes('\x01\xcb') || (/^\d+\.\d{2}$/.test(v) && +v > 0)),
        'price ' + row.code + ' ' + x + ' ' + v,
      );
      row[key] = v ? Number(v) : null;
    }
  }
  const rows = [];
  for (const { code, am, pm } of lines.values()) {
    requireValue(am !== undefined && pm !== undefined, 'session ' + code);
    rows.push([code, pm ?? am]);
  }
  return { offset: end + 9, rows };
}
