import {valuation,rounded} from './valuation.mjs';
const bind=(db,sql,...args)=>db.prepare(sql).bind(...args);
// One row per safely traded quote. Latest annual and restored bases stay separate.
export const stageSQL=`WITH q AS MATERIALIZED (
 SELECT json_extract(j.value,'$.code') code,json_extract(j.value,'$.c') c,
 json_extract(j.value,'$.v') v FROM trial_quote_batch b CROSS JOIN json_each(b.body) j
 WHERE b.day=?1 AND b.state IN ('seed','done') AND json_extract(j.value,'$.state')='observed'
), f AS MATERIALIZED (
 SELECT json_extract(j.value,'$[0]') code,j.value raw FROM report_page p
 JOIN report_block b USING(digest) CROSS JOIN json_each(b.body) j WHERE p.day=?2
), combined AS (
 SELECT (row_number() OVER(ORDER BY q.code)-1)/100 part,q.code,q.c,q.v,b.inputs,f.raw
 FROM q LEFT JOIN trial_model_base b ON b.code=q.code LEFT JOIN f ON f.code=q.code
)
INSERT INTO trial_analysis_input(day,fin,part,body)
SELECT ?1,?2,part,json_group_array(json_array(code,c,v,json(inputs),json(raw)))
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
  original??null,cap,eps??null,bps??null,a?.[9]??null];
}
export async function prepare(db,day,fin,expectedParts){
 const run=await bind(db,`SELECT count(*) parts, sum(n) n, sum(state IN ('done','seed')) ok,
 sum(state='seed') seeds FROM trial_quote_batch WHERE day=?`,day).first();
 if(!run||run.parts!==run.ok||(!run.seeds&&run.parts!==expectedParts)||run.n<4000)return false;
 const ready=await bind(db,'SELECT total FROM report_ready WHERE day=?',fin).first();
 if(!ready||ready.total<3000||fin<day)return false;
 if(!await bind(db,'SELECT 1 FROM trial_analysis_input WHERE day=? AND fin=? LIMIT 1',day,fin).first())
  await bind(db,stageSQL,day,fin).run();
 return true;
}
export async function step(db,day,fin,tick){
 const page=await bind(db,`SELECT i.part,i.body,date(i.fin,'-18 months') cutoff
 FROM trial_analysis_input i LEFT JOIN trial_analysis_page p USING(day,fin,part)
 WHERE i.day=? AND i.fin=? AND p.part IS NULL ORDER BY i.part LIMIT 1`,day,fin).first();
 if(page){
  const rows=JSON.parse(page.body).map(row=>calculate(row,page.cutoff,fin));
  await bind(db,'INSERT OR IGNORE INTO trial_analysis_page VALUES(?,?,?,?,?,?)',
   day,fin,page.part,JSON.stringify(rows),rows.length,rows.filter(r=>r[6]).length).run();
  return 'calculating';
 }
 const {meta}=await bind(db,`INSERT OR IGNORE INTO trial_analysis_ready
 SELECT ?1,?2,?3,sum(n),sum(priced),count(*) FROM trial_analysis_page WHERE day=?1 AND fin=?2
 HAVING count(*)=(SELECT count(*) FROM trial_analysis_input WHERE day=?1 AND fin=?2)
 AND sum(n)=(SELECT sum(n) FROM trial_quote_batch WHERE day=?1) AND sum(n)>=4000 AND sum(priced)>=3000
 AND (SELECT count(DISTINCT json_extract(j.value,'$[0]')) FROM trial_analysis_page p CROSS JOIN json_each(p.body) j WHERE day=?1 AND fin=?2)=sum(n)`,day,fin,tick).run();
 return meta.changes?'ready':'held';
}
export async function nightly(db,day,stamp,parts){
 if(await bind(db,'SELECT 1 FROM trial_analysis_ready WHERE day=? AND fin=?',day,day).first())return;
 if(!await prepare(db,day,day,parts))return;
 const state=await step(db,day,day,stamp);
 if(state==='ready'){
  // Only discard the reproducible join. Both independent sources and results remain.
  await bind(db,'DELETE FROM trial_analysis_input WHERE day=? AND fin=?',day,day).run();
 }
 return state;
}
