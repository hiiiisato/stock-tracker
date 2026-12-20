import {test} from 'node:test';
import assert from 'node:assert/strict';
import {grant,journal} from './journal.mjs';
import {DatabaseSync} from 'node:sqlite';
import {readFileSync} from 'node:fs';
test('edit history requires a current grant, matching session, origin and next sequence',async()=>{
 const d=new DatabaseSync(':memory:');d.exec(readFileSync(new URL('journal.sql',import.meta.url),'utf8'));
 const env={PERSONAL_PEPPER:'a'.repeat(64),DB:{prepare(sql){const q=d.prepare(sql);return {bind:(...a)=>({all:()=>({results:q.all(...a)}),run:()=>({meta:q.run(...a)})})}}}};
 const t=1800000000,g=await grant(env.PERSONAL_PEPPER,'owner',t);
 async function run(seq,session='owner',now=t,origin='https://example.org'){
  const body=seq?JSON.stringify({seq,payload:'A'.repeat(50)}):undefined;
  return journal(new Request('https://example.org/edits',{method:seq?'POST':'GET',body,headers:{origin,'x-owner-grant':g,'content-type':'application/json','content-length':String(body?.length||0)}}),env,session,now,{})
 }
 assert.equal((await run(1,'other')).status,403);
 assert.equal((await run(1,'owner',t+600)).status,403);
 assert.equal((await run(1,'owner',t,'https://bad.example')).status,400);
 assert.equal((await run(2)).status,409);
 assert.equal((await run(1)).status,204);
 assert.equal((await run(1)).status,409);
 assert.equal((await (await run()).json()).length,1);
 d.close();
});
