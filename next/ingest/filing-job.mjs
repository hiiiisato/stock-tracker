import {listing,parseSummary} from './statements.mjs';
const bind=(db,s,...a)=>db.prepare(s).bind(...a);
const base='https://www.release.tdnet.info/inbs/';
const pageKey=n=>'page-'+String(n).padStart(3,'0');
async function download(url,request,max){
 const r=await request(url,{redirect:'manual',signal:AbortSignal.timeout(15000)});
 if(!r.ok)throw Error('http '+r.status);
 const reader=r.body.getReader(),parts=[];let n=0;
 for(;;){
  const {value,done}=await reader.read();
  if(done)break;
  if((n+=value.length)>max){await reader.cancel();throw Error('too large')}
  parts.push(value);
 }
 const all=new Uint8Array(n);let offset=0;
 for(const part of parts){all.set(part,offset);offset+=part.length}
 return all;
}
export async function filingTick(db,stamp,request=fetch){
 const local=new Date(stamp+32400000),date=local.toISOString().slice(0,10);
 const minute=60*local.getUTCHours()+local.getUTCMinutes();
 // Once after the evening notice sweep, with catch-up for a missed trigger.
 if(minute>=1340&&minute<1400&&minute%10===0){
  await bind(db,`INSERT OR IGNORE INTO trial_filing_job(day,item)
   SELECT DISTINCT day,'page-001' FROM notice_item
   WHERE day BETWEEN date(?1,'-2 days') AND ?1 AND title LIKE '%決算短信%'`,date).run();
 }
 const job=await bind(db,`SELECT day,item,code,attempts FROM trial_filing_job
 WHERE state='queued' AND due<=? ORDER BY due,day,item LIMIT 1`,stamp).first();
 if(!job)return;
 const {day,item,attempts}=job;
 const changed=await bind(db,`UPDATE trial_filing_job SET attempts=attempts+1,due=?,state=CASE WHEN attempts>=2 THEN 'held' ELSE 'queued' END
  WHERE day=? AND item=? AND state='queued' AND attempts=? AND due<=?`,stamp+900000,day,item,attempts,stamp).run();
 if(!changed.meta.changes)return;
 try{
  if(!/^\d{4}-\d\d-\d\d$/.test(day))throw Error('bad date');
  if(/^page-\d{3}$/.test(item)){
   const raw=await download(base+'I_list_'+item.slice(-3)+'_'+day.replaceAll('-','')+'.html',request,1000000);
   const {pages,entries}=listing(new TextDecoder('utf8',{fatal:true}).decode(raw),day);
   const writes=[];
   if(item==='page-001'){
    const ids=Array.from({length:pages-1},(_,i)=>pageKey(i+2));
    if(ids.length)writes.push(bind(db,"INSERT OR IGNORE INTO trial_filing_job(day,item) SELECT ?,value FROM json_each(?)",day,JSON.stringify(ids)));
   }
   if(entries.length)writes.push(bind(db,`INSERT OR IGNORE INTO trial_filing_job(day,item,code,published,pdf)
    SELECT ?,json_extract(value,'$.zip'),json_extract(value,'$.code'),json_extract(value,'$.time'),json_extract(value,'$.pdf') FROM json_each(?)`,day,JSON.stringify(entries)));
   writes.push(bind(db,"UPDATE trial_filing_job SET state='done' WHERE day=? AND item=? AND attempts=?",day,item,attempts+1));
   await db.batch(writes);
  }else{
   if(!/^\d{18}$/.test(item))throw Error('bad id');
   const raw=await download(base+item+'.zip',request,3000000);
   const parsed=parseSummary(raw,job);
   const digest=Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',raw)),v=>v.toString(16).padStart(2,'0')).join('');
   await bind(db,"UPDATE trial_filing_job SET state='done',body=?,digest=? WHERE day=? AND item=? AND attempts=?",JSON.stringify(parsed),digest,day,item,attempts+1).run();
  }
 }catch(e){
  if(/^http (403|429)/.test(e.message)){
   await bind(db,"UPDATE trial_filing_job SET state='held' WHERE state='queued' AND day=?",day).run();
  }
 }
}
