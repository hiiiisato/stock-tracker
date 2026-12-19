import {observe} from './quotes.mjs';
export default {async scheduled({scheduledTime},env){
 if(scheduledTime<Number(env.START)||scheduledTime>Number(env.START)+1800000)return;
 const task='trial_yahoo_probe';
 const {meta}=await env.DB.prepare("INSERT OR IGNORE INTO update_clock VALUES(?,?,'running')").bind(task,scheduledTime).run();
 if(!meta.changes)return;
 let result='passed';
 try{
  for(const code of ['7203','1306','285A']){
   const row=await observe(code,'2026-12-18');
   if(row.state!=='observed'){result=row.state;break;}
   await new Promise(r=>setTimeout(r,500));
  }
 }catch(e){result=/^(http \d{3}|identity|duplicate)$/.test(e.message)?e.message:'unavailable';}
 await env.DB.prepare("UPDATE update_clock SET result=? WHERE task=?").bind(result,task).run();
}};
