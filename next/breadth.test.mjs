import test from 'node:test';
import assert from 'node:assert/strict';
import {DatabaseSync} from 'node:sqlite';
import {readFileSync} from 'node:fs';
import {priorClose,breadthSQL} from './breadth.mjs';
test('require exact previous trading date and valid prices',()=>{
 assert.equal(priorClose([[0],[20]],0),20);
 assert.equal(priorClose([[-1],[20]],0),null);
 assert.equal(priorClose([[0],[0]],0),null);
});
test('reject partial, stale and duplicate rows, count flat and exclude outliers from leaders',()=>{
 const db=new DatabaseSync(':memory:');
 for(const file of ['analysis','breadth'])db.exec(readFileSync(new URL(file+'.sql',import.meta.url),'utf8'));
 const day='2026-12-21';
 const run=()=>db.prepare(breadthSQL).run({'?1':day,'?2':day,'?3':'2026-12-18','?4':4}).changes;
 const rows=[100,110,91,220,120].map((p,i)=>{const r=[String(1000+i),'name',p];r[27]=i===4?null:100;return r});
 const put=a=>db.prepare('INSERT OR REPLACE INTO trial_analysis_page VALUES(?,?,0,?,?,0)').run(day,day,JSON.stringify(a),a.length);
 put(rows);assert.equal(run(),0);
 db.prepare('INSERT INTO trial_analysis_ready VALUES(?,?,0,5,0,1)').run(day,day);
 put(rows.slice(0,3));assert.equal(run(),0);
 put([...rows,rows[0]]);assert.equal(run(),0);
 put(rows);assert.equal(run(),1);assert.equal(run(),0);
 const r=db.prepare('SELECT * FROM trial_breadth').get();
 assert.deepEqual([r.up,r.down,r.flat],[2,1,1]);
 assert.equal(JSON.parse(r.gainers)[0][0],'1001');assert.equal(JSON.parse(r.losers)[0][0],'1002');
});
