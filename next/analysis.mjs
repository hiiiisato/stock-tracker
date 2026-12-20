import {priorClose} from './breadth.mjs';
import {signals,append,dayNumber} from './technical.mjs';
import {valuation,rounded} from './valuation.mjs';
const bind=(db,sql,...args)=>db.prepare(sql).bind(...args);
// One row per safely traded quote. Latest annual and restored bases stay separate.
export const stageSQL=`WITH q AS MATERIALIZED (
 SELECT json_extract(j.value,'$.code') code,json_extract(j.value,'$.c') c,
 json_extract(j.value,'$.v') v,json_extract(j.value,'$.h') h FROM trial_quote_batch b CROSS JOIN json_each(b.body) j
 WHERE b.day=?1 AND b.state IN ('seed','done') AND json_extract(j.value,'$.state')='observed'
), f AS MATERIALIZED (
 SELECT json_extract(j.value,'$[0]') code,j.value raw FROM report_page p
 JOIN report_block b USING(digest) CROSS JOIN json_each(b.body) j WHERE p.day=?2
), combined AS (
 SELECT (row_number() OVER(ORDER BY q.code)-1)/20 part,q.code,q.c,q.v,q.h,b.inputs,f.raw
 FROM q LEFT JOIN trial_model_base b ON b.code=q.code LEFT JOIN f ON f.code=q.code
)
INSERT INTO trial_analysis_input(day,fin,part,body)
SELECT ?1,?2,part,json_group_array(json_array(code,c,v,json(inputs),json(raw),h))
FROM combined GROUP BY part`;
export function calculate([code,price,volume,base,annual],cutoff,fin){
 if(!/^[0-9][0-9A-Z]{3}$/.test(code)||!(price>0&&volume>0)||!Number.isFinite(price))throw Error('invalid quote');
 if(annual&&annual[0]!==code)throw Error('fiscal identity');
 const [name,original,capital,dividend]=base||[];
 let legacy=null,cap=null;
 if(original){
  const [old,...args]=original;
  cap=capital>0&&old>0?capital*(price/old):null;
  legacy=valuation(price,...args,cap);
 }
 const recent=!!(annual&&annual[2]>=cutoff&&annual[2]<=fin&&annual[14]<=fin);
 const a=recent?annual:null;
 const eps=a?.[10],bps=a?.[11];
 // No forecast or annual growth extrapolation from an unverified financial feed.
 const simple=a&&eps!=null&&bps>0&&a[9]>0&&a[9]<=1?valuation(price,null,eps,bps,a[9]):null;
 const growth=a&&[a[6],a[7],a[8]].every(x=>Number.isFinite(x)&&x>=.10);
 return [code,name||annual?.[1]||code,price,volume,
  eps>0?rounded(price/eps):null,bps>0?rounded(price/bps):null,
  legacy?.years??null,legacy?.up??null,legacy?.pass??null,simple?.years[0]??null,
  a?.[6]??null,a?.[7]??null,a?.[8]??null,Boolean(growth),a?.[2]??null,a?.[3]??null,
  a?.[14]??null,a?.[4]??null,a?.[5]??null,dividend>=0&&dividend!=null?rounded(dividend/price*100):null,
  original??null,cap,eps??null,bps??null,a?.[9]??null,null,a?.[12]??null];
}
export async function prepare(db,day,fin,expectedParts){
 const run=await bind(db,`SELECT count(*) parts, sum(n) n, sum(state IN ('done','seed')) ok,
 sum(state='seed') seeds FROM trial_quote_batch WHERE day=?`,day).first();
 if(!run||run.parts!==run.ok||(!run.seeds&&run.parts!==expectedParts)||run.n<4000)return false;
 const ready=await bind(db,'SELECT total FROM report_ready WHERE day=?',fin).first();
 if(!ready||ready.total<3000||fin<day)return false;
 if(!await bind(db,'SELECT 1 FROM trial_analysis_input WHERE day=? AND fin=? LIMIT 1',day,fin).first())
  await db.batch([
   bind(db,`INSERT OR IGNORE INTO trial_series_hold SELECT json_extract(j.value,'$.code'),b.day
   FROM trial_quote_batch b CROSS JOIN json_each(b.body) j WHERE b.day=? AND json_extract(j.value,'$.state')='action'`,day),
   bind(db,stageSQL,day,fin)
  ]);
 return true;
}
export async function step(db,day,fin,tick,prior){
 const page=await bind(db,`SELECT i.part,i.body,date(i.fin,'-18 months') cutoff
 FROM trial_analysis_input i LEFT JOIN trial_analysis_page p USING(day,fin,part)
 WHERE i.day=? AND i.fin=? AND p.part IS NULL ORDER BY i.part LIMIT 1`,day,fin).first();
 if(page){
  const source=JSON.parse(page.body);
  const codes=JSON.stringify(source.map(x=>x[0]));
  const {results}=await bind(db,`SELECT s.code,s.day,s.tape FROM trial_series s
   WHERE s.code IN (SELECT value FROM json_each(?)) AND NOT EXISTS
   (SELECT 1 FROM trial_series_hold h WHERE h.code=s.code)`,codes).all();
  const lookup=new Map(results.map(s=>[s.code,s])),updated={},features={};
  const d=dayNumber(day);
  const rows=source.map(entry=>{
   const [code,price,volume,,,high]=entry;
   const stored=lookup.get(code);
   const row=calculate(entry,page.cutoff,fin);
   if(!stored)return row;
   const tape=JSON.parse(stored.tape);
   if(stored.day>=day)throw Error('conflicting version');
   if(prior)row[27]=priorClose(tape,dayNumber(prior));
   append(tape,d,price,high,volume);
   updated[code]=tape;
   const sig=signals(tape,d,row);
   if(sig)features[code]=sig;
   return row;
  });
  const n=Object.keys(features).length;
  await db.batch([
   bind(db,`INSERT INTO trial_series SELECT key,?,value FROM json_each(?) WHERE true
    ON CONFLICT(code) DO UPDATE SET day=excluded.day,tape=excluded.tape WHERE excluded.day>trial_series.day`,
    day,JSON.stringify(updated)),
   bind(db,'INSERT OR IGNORE INTO trial_signal_page VALUES(?,?,?,?,?)',day,fin,page.part,JSON.stringify(features),n),
   bind(db,'INSERT OR IGNORE INTO trial_analysis_page VALUES(?,?,?,?,?,?)',
    day,fin,page.part,JSON.stringify(rows),rows.length,rows.filter(r=>r[6]).length)
  ]);
  return 'calculating';
 }
 const {meta}=await bind(db,`INSERT OR IGNORE INTO trial_analysis_ready
 SELECT ?1,?2,?3,sum(n),sum(priced),count(*) FROM trial_analysis_page WHERE day=?1 AND fin=?2
 HAVING count(*)=(SELECT count(*) FROM trial_analysis_input WHERE day=?1 AND fin=?2)
 AND sum(n)=(SELECT sum(n) FROM trial_quote_batch WHERE day=?1) AND sum(n)>=4000 AND sum(priced)>=3000
 AND (SELECT sum(n) FROM trial_signal_page WHERE day=?1 AND fin=?2)>=3800
 AND (SELECT count(DISTINCT json_extract(j.value,'$[0]')) FROM trial_analysis_page p CROSS JOIN json_each(p.body) j WHERE day=?1 AND fin=?2)=sum(n)`,day,fin,tick).run();
 return meta.changes?'ready':'held';
}
export async function nightly(db,day,stamp,parts,prior){
 if(await bind(db,'SELECT 1 FROM trial_analysis_ready WHERE day=? AND fin=?',day,day).first())return;
 if(!await bind(db,'SELECT 1 FROM trial_analysis_input WHERE day=? AND fin=? LIMIT 1',day,day).first()
    && !await prepare(db,day,day,parts))return;
 const state=await step(db,day,day,stamp,prior);
 if(state==='ready'){
  // Only discard the reproducible join. Both independent sources and results remain.
  await bind(db,'DELETE FROM trial_analysis_input WHERE day=? AND fin=?',day,day).run();
 }
 return state;
}
