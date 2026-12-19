import test from 'node:test';
import assert from 'node:assert/strict';
import {bar,observe} from './quotes.mjs';
const day='2026-12-18';
const data=(v=22)=>({chart:{result:[{meta:{symbol:'1234.T',currency:'JPY'},timestamp:[Date.parse(day)/1000],indicators:{quote:[{open:[1],high:[3],low:[1],close:[2],volume:[v]}]}}]}});
test('date, volume, identity and validity',()=>{
 assert.equal(bar(data(),'1234',day).c,2);
 assert.equal(bar(data(0),'1234',day).state,'hold');
 assert.equal(bar(data(),'1234','2026-12-17').state,'missing');
 assert.throws(()=>bar(data(),'5678',day));
 const x=data();x.chart.result[0].events={splits:{x:{}}};
 assert.equal(bar(x,'1234',day).state,'action');
});
test('no retries on throttling',async()=>{
 let n=0;
 await assert.rejects(observe('1234',day,async()=>{n++;return new Response(null,{status:429})}),/429/);
 assert.equal(n,1);
});
