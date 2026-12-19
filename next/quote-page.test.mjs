import test from 'node:test';
import assert from 'node:assert/strict';
import {quotes} from './quote-page.mjs';
const headers={'Cache-Control':'private, no-store'};
test('only eligible quotes can leave the private handler',async()=>{
 const body=JSON.stringify([{state:'observed',code:'1234'},{state:'action',code:'4567'}]);
 const DB={prepare:()=>({first:()=>({day:'2026-12-18'}),bind:()=>({all:()=>({results:[{body,stamp:1,state:'stop'}]})})})};
 const r=await quotes('/api/quotes',{DB},headers);
 const d=await r.json();
 assert.equal(d.rows.length,1);assert.equal(d.stop,true);
 assert.equal(r.headers.get('cache-control'),headers['Cache-Control']);
});
test('render with no published data',async()=>{
 const DB={prepare:()=>({first:()=>null})};
 const r=await quotes('/api/quotes',{DB},headers);
 assert.deepEqual(await r.json(),{rows:[]});
 const page=await (await quotes('/quotes',{DB},headers)).text();
 assert.ok(page.includes('終値の確認'));
 new Function(page.split('<script>')[1].split('</script>')[0]);
});
