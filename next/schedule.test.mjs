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
