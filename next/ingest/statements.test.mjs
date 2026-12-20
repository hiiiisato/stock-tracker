import {test} from 'node:test';
import assert from 'node:assert/strict';
import {DatabaseSync} from 'node:sqlite';
import {zipSync,strToU8} from 'fflate';
import {readFileSync} from 'node:fs';
import {filingTick} from './filing-job.mjs';
import {parseSummary,listing} from './statements.mjs';
const day='2026-12-18',code='123A',ctx='CurrentAccumulatedQ2Duration_ConsolidatedMember_ResultMember';
const doc=`<xbrli:context id="${ctx}"><xbrli:startDate>2026-04-01</xbrli:startDate><xbrli:endDate>2026-09-30</xbrli:endDate></xbrli:context>
<ix:nonNumeric name="t:SecuritiesCode">123A0</ix:nonNumeric><ix:nonNumeric name="t:DocumentName">決算短信</ix:nonNumeric>
<ix:nonFraction name="t:QuarterlyPeriod">2</ix:nonFraction>
<ix:nonFraction name="t:NetSales" scale="6" contextRef="${ctx}">1,234</ix:nonFraction>
<ix:nonFraction name="t:OperatingIncome" contextRef="${ctx}" sign="-">45</ix:nonFraction>`;
const zip=zipSync({'XBRLData/Summary/test-ixbrl.htm':strToU8(doc)});
const html='<div>全101件</div><tr><td class="kjCode">123A0</td><td class="kjTime">15:30</td><a href="140120261218123456.pdf">決算短信</a><td class="kjXbrl"><a href="081220261218123456.zip"></a></td></tr>';
test('numeric quarterly marker, negative, scale and absent facts',()=>{
 const {entries:[r]}=parseSummary(zip,{day,code});
 assert.equal(r.kind,'cumulative');assert.equal(r.values.revenue,1234000000);
 assert.equal(r.values.operating_income,-45);assert.equal(r.values.net_income,null);
 assert.throws(()=>parseSummary(zip,{day,code:'0000'}));
 assert.throws(()=>parseSummary(zip,{day:'2026-05-01',code}));
 assert.equal(listing(html.replace('140120','140110'),day).entries.length,0);
});
test('discover, resume, deduplicate, stop on throttling',async()=>{
 const d=new DatabaseSync(':memory:');
 for(const name of ['feeds','statements'])d.exec(readFileSync(new URL(name+'.sql',import.meta.url),'utf8'));
 const db={prepare(sql){const q=d.prepare(sql);return{bind(...a){
  const args=sql.includes('?1')?[{'?1':a[0]}]:a;
  return {run:()=>({meta:q.run(...args)}),first:()=>q.get(...args)}
 }}},batch:a=>a.map(x=>x.run())};
 d.exec("INSERT INTO notice_item VALUES('2026-12-18','1','t','123A','決算短信','1')");
 const t=Date.parse(day+'T22:20:00+09:00');let seen=0;
 for(let i=0;i<12;i++)await filingTick(db,t+i*60000,async url=>{seen++;return new Response(url.endsWith('.zip')?zip:html)});
 assert.equal(seen,3);
 assert.equal(d.prepare("SELECT count(*) n FROM trial_filing_job WHERE body IS NOT NULL AND state='done'").get().n,1);
 d.exec("INSERT INTO trial_filing_job(day,item) VALUES('2026-12-18','page-003')");
 await filingTick(db,t+720000,async()=>new Response('',{status:429}));
 assert.equal(d.prepare("SELECT count(*) n FROM trial_filing_job WHERE state='held'").get().n,1);
});
