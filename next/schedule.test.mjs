import test from 'node:test';
import assert from 'node:assert/strict';
import {DatabaseSync} from 'node:sqlite';
import {readFileSync} from 'node:fs';
import {windowFor,tick} from './schedule.mjs';
const day='2026-12-21', t=Date.parse(day+'T16:05:00+09:00');
const u={days:[day],codes:Array.from({length:4001},(_,i)=>String(i+1000))};
function db(){
 const sqlite=new DatabaseSync(':memory:');
 sqlite.exec(readFileSync(new URL('schema.sql',import.meta.url),'utf8'));
 return {prepare(sql){
  const q=sqlite.prepare(sql);
  return {bind:(...a)=>({run:()=>({meta:q.run(...a)}),all:()=>({results:q.all(...a)}),first:()=>q.get(...a)})};
 },sqlite};
}
test('only within the known open session',()=>{
 assert.equal(windowFor(t-60000,u.days),null);
 assert.equal(windowFor(t,u.days),day);
 assert.equal(windowFor(t+295*60000,u.days),null);
 assert.equal(windowFor(t+86400000,u.days),null);
});
test('no duplicate parts, missing part resumes, partial response survives',async()=>{
 const d=db(),seen=new Set();
 const get=async code=>{
  if(code==='1002'&&seen.size===2)throw Error('timeout');
  assert.ok(!seen.has(code));seen.add(code);return {code,state:'observed'};
 };
 for(let i=0;i<202;i++)await tick(d,u,t+i*60000,get,()=>{});
 assert.equal(seen.size,4001);
 assert.equal(d.sqlite.prepare("SELECT sum(n) AS n FROM trial_quote_batch WHERE state='done'").get().n,4001);
});
test('stop on access denial',async()=>{
 let n=0;const d=db();
 for(let i=0;i<3;i++)await tick(d,u,t+i*60000,async()=>{n++;throw Error('http 429')});
 assert.equal(n,1);
});
import {audit} from './audit.mjs';
test('JPX check is idempotent and excludes held, missing and unconfirmed values',async()=>{
 const d=db();
 d.sqlite.exec(`CREATE TABLE daily_job(day TEXT PRIMARY KEY,state TEXT);
 CREATE TABLE observed_close(day TEXT,code TEXT,close REAL,PRIMARY KEY(day,code));
 INSERT INTO daily_job VALUES('2026-12-18','reading');
 INSERT INTO observed_close VALUES('2026-12-18','1234',11),('2026-12-18','1235',10),('2026-12-18','1236',9);`);
 d.sqlite.prepare("INSERT INTO trial_quote_batch VALUES('2026-12-18',0,1,'done',1,3,?)").run(JSON.stringify(
 ['1234','1235','1236','1237'].map(code=>({code,state:code==='1236'?'action':'observed',c:11}))));
 const read=()=>d.sqlite.prepare('SELECT * FROM trial_quote_audit').all();
 await audit(d,t);assert.equal(read().length,0);
 d.sqlite.exec("UPDATE daily_job SET state='observed'");
 await audit(d,t);await audit(d,t+1);
 assert.equal(read().length,1);
 assert.deepEqual({...read()[0]},{day:'2026-12-18',stamp:t,compared:2,matched:1,no_reference:1,withheld:1});
});
test('three transient failures cool down before recovery without losing partial quotes',async()=>{
 const d=db(), seen=new Set();
 let errors=0;
 const get=async code=>{
  if(errors<3&&code.endsWith('1')){errors++;throw Error('timeout')}
  if(seen.has(code))throw Error('duplicate');
  seen.add(code);return {code,state:'observed'};
 };
 const run=i=>tick(d,u,t+i*60000,get,()=>{});
 for(let i=0;i<17;i++)await run(i);
 assert.equal(errors,3);assert.equal(seen.size,3);
 await run(17);assert.equal(seen.size,22);assert.ok(seen.has('1001'));
 for(let i=18;i<225;i++)await run(i);
 assert.equal(seen.size,4001);
 assert.equal(d.sqlite.prepare("SELECT count(*) n FROM trial_quote_batch WHERE attempt=2 AND state='done'").get().n,3);
});
test('persistent outage cannot create a retry loop',async()=>{
 const d=db();let calls=0;
 for(let i=0;i<295;i++)await tick(d,u,t+i*60000,async()=>{calls++;throw Error('http 503')});
 assert.equal(calls,4);
});
