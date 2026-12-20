// Raw observations only. No route, no owner credentials, no writes to published prices.
import {observe} from './quotes.mjs';
export const size=20;
export function windowFor(stamp,days){
 const iso=new Date(stamp+9*3600000).toISOString(), day=iso.slice(0,10);
 const minute=Number(iso.slice(11,13))*60+Number(iso.slice(14,16));
 return days.includes(day)&&minute>=965&&minute<1260?day:null;
}
export async function tick(db,universe,stamp,get=observe,delay=ms=>new Promise(r=>setTimeout(r,ms))){
 const day=windowFor(stamp,universe.days);
 if(!day)return;
 const codes=universe.codes;
 if(codes.length<4000||codes.length>5000)throw Error('unexpected size');
 const prior=await db.prepare('SELECT part,stamp,state,attempt FROM trial_quote_batch WHERE day=? ORDER BY part').bind(day).all();
 const rows=prior.results;
 const failed=rows.filter(r=>r.state==='error');
 // A failed second attempt cannot be published. Do not spend the remaining calls.
 if(failed.some(r=>r.attempt>=2))return;
 const cooling=failed.length>=3;
 if(cooling&&stamp-Math.max(...failed.map(r=>r.stamp))<900000)return;
 if(rows.some(r=>r.state==='stop'||(r.state==='running'&&stamp-r.stamp<180000)))return;
 const parts=Math.ceil(codes.length/size);
 const done=new Map(rows.map(r=>[r.part,r]));
 let part=0;
 while(part<parts&&done.has(part))part++;
 if(cooling)part=failed[0].part;
 else if(part===parts){
  const retry=rows.find(r=>['running','error'].includes(r.state)&&r.attempt<2&&stamp-r.stamp>=300000);
  if(!retry)return;
  part=retry.part;
 }
 const lease=await db.prepare(`INSERT INTO trial_quote_batch VALUES(?,?,?,'running',1,0,'[]')
 ON CONFLICT(day,part) DO UPDATE SET attempt=attempt+1,stamp=excluded.stamp,state='running'
 WHERE state IN ('error','running') AND attempt<2 AND stamp<=excluded.stamp-300000`).bind(day,part,stamp).run();
 if(!lease.meta.changes)return;
 let state='done';
 const pack=done.has(part)?JSON.parse((await db.prepare('SELECT body FROM trial_quote_batch WHERE day=? AND part=?').bind(day,part).first()).body):[];
 const saved=new Set(pack.map(r=>r.code));
 try{
  for(const code of codes.slice(part*size,(part+1)*size)){
   if(saved.has(code))continue;
   if(pack.length)await delay(350);
   pack.push(await get(code,day));
  }
 }catch(e){
  state=/^http (4\d\d|3\d\d)|^identity/.test(e.message)?'stop':'error';
 }
 const n=pack.filter(x=>x.state==='observed').length;
 await db.prepare("UPDATE trial_quote_batch SET state=?,n=?,body=? WHERE day=? AND part=? AND stamp=? AND state='running'")
 .bind(state,n,JSON.stringify(pack),day,part,stamp).run();
}
