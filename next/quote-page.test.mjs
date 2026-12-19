import test from 'node:test';
import assert from 'node:assert/strict';
import {quotes} from './quote-page.mjs';
const headers={'Cache-Control':'private, no-store'};
test('only eligible quotes can leave the private handler',async()=>{
 const body=JSON.stringify([{state:'observed',code:'1234'},{state:'action',code:'4567'}]);
 const DB={prepare:()=>({first:()=>({day:'2026-12-18'}),all:()=>({results:[{day:'2026-12-18'}]}),bind:()=>({all:()=>({results:[{body,stamp:1,state:'stop'}]})})})};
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
import vm from 'node:vm';
test('intraday screen uses the open, excludes lower volume and never changes the official close',async()=>{
 const html=await (await quotes('/quotes',{},headers)).text();
 const part=html.slice(html.indexOf('function change('),html.indexOf("for(const id of ['sort'"));
 const ctx={move:'high',liquid:100000,sort:'up'};
 vm.runInNewContext(part,ctx);
 const sample={o:100,c:125,h:125,v:100000};
 assert.equal(ctx.change(sample),25);
 assert.ok(ctx.include(sample));
 assert.ok(!ctx.include({...sample,v:99999}));
 assert.ok(!ctx.include({...sample,h:126}));
 assert.ok(!ctx.include({...sample,o:126}));
 assert.ok(ctx.compare(sample,{...sample,c:120})<0);
});
test('date choice accepts only dates present in the five latest stored sessions',async()=>{
 const DB={prepare:()=>({first:()=>({day:'2026-12-18'}),all:()=>({results:[{day:'2026-12-18'}]})})};
 assert.equal((await quotes('/api/quotes',{DB},headers,'2026-12-17')).status,404);
});
