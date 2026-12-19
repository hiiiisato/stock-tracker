import test from 'node:test';
import assert from 'node:assert/strict';
import {DatabaseSync} from 'node:sqlite';
import {readFileSync} from 'node:fs';
import {valuation,rounded} from './valuation.mjs';
import {nightly,calculate} from './analysis.mjs';
test('rounding, missing fundamentals, PER cap, historical growth',()=>{
 assert.equal(rounded(3.125),3.12);
 assert.equal(rounded(-3.375),-3.38);
 assert.equal(valuation(500,100,null,0,.5),null);
 assert.equal(valuation(30,1,null,501,.5),null);
 assert.deepEqual(valuation(500,100,20,450,.5),valuation(500,null,20,450,.5));
 assert.equal(valuation(500,12,20,450,.5,.1,.05).years.length,6);
});
test('no cross-source overwrite or stale fiscal data',()=>{
 const base=['a',[500,12,20,450,.5,.1,.05,null],5e9,10];
 const stale=['1234','a','2020-01-01'];
 const x=calculate(['1234',500,1,base,stale],'2025-01-01','2026-12-18');
 assert.equal(x[4],null);assert.equal(x[9],null);assert.equal(x[19],2);
 assert.ok(x[6]);assert.throws(()=>calculate(['1234',500,1,null,['4321']]));
});
test('publish only a full, unique version and allow replay after a partial run',async()=>{
 const d=new DatabaseSync(':memory:');
 for(const name of ['schema','analysis'])d.exec(readFileSync(new URL(name+'.sql',import.meta.url),'utf8'));
 d.exec('CREATE TABLE report_ready(day TEXT PRIMARY KEY,total INTEGER);CREATE TABLE report_block(digest TEXT PRIMARY KEY,body TEXT);CREATE TABLE report_page(day TEXT,digest TEXT)');
 const db={batch:async a=>a.map(q=>q.run()),prepare(sql){const q=d.prepare(sql);return {bind(...v){
  const a=/\?1/.test(sql)?[Object.fromEntries(v.map((x,i)=>['?'+(i+1),x]))]:v;
  return {first:()=>q.get(...a),all:()=>({results:q.all(...a)}),run:()=>({meta:q.run(...a)})}
 }}}};
 const day='2026-12-21',run=()=>nightly(db,day,1,200);
 const b=d.prepare('INSERT INTO trial_model_base VALUES(?,?,?)');
 const ready=()=>d.prepare('SELECT * FROM trial_analysis_ready').get();
 for(let i=0;i<200;i++){
  const rows=Array.from({length:20},(_,j)=>({code:String(1000+i*20+j),state:'observed',c:500,v:1,h:510}));
  for(const r of rows)d.prepare("INSERT INTO trial_series VALUES(?,'2026-12-18',?)").run(r.code,JSON.stringify([[-4,-3,-2,-1,0],[490,480,510,500,490],[500,500,520,510,510],[1,1,1,1,1],[1,1,1,1,1],{market_cap:3e10,close:490}]));
  for(const r of rows)b.run(r.code,day,JSON.stringify(['name',[500,12,20,450,.5,null,null,null],3e10,10]));
  d.prepare("INSERT INTO trial_quote_batch VALUES(?,?,1,'done',1,20,?)").run(day,i,JSON.stringify(rows));
  const finance=rows.map(r=>[r.code,'name','2026-03-31','doc','GAAP','consolidated',.1,.1,.2,.6,20,400,.1,.1,'2026-06-01']);
  d.prepare('INSERT INTO report_block VALUES(?,?)').run(String(i),JSON.stringify(finance));
  d.prepare('INSERT INTO report_page VALUES(?,?)').run(day,String(i));
 }
 assert.equal(await run(),undefined);
 d.prepare('INSERT INTO report_ready VALUES(?,4000)').run(day);
 d.exec("UPDATE trial_quote_batch SET state='running' WHERE part=1");
 assert.equal(await run(),undefined);
 d.exec("UPDATE trial_quote_batch SET state='done' WHERE part=1");
 for(let i=0;i<200;i++){assert.equal(await run(),'calculating');assert.equal(ready(),undefined)}
 assert.equal(await run(),'ready');assert.equal(ready().n,4000);
 assert.equal(await run(),undefined);
 assert.equal(d.prepare('SELECT count(*) n FROM trial_analysis_input').get().n,0);
 assert.equal(d.prepare('SELECT count(*) n FROM trial_quote_batch').get().n,200);
});
