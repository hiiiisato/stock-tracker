import test from 'node:test';
import assert from 'node:assert/strict';
import {append,dayNumber,mask,metrics,signals} from './technical.mjs';
import {rules} from './rules.mjs';
const tape=()=>[Array.from({length:80},(_,i)=>i-79),Array.from({length:80},(_,i)=>100+i),Array(66).fill(185),Array(20).fill(1e6),Array(20).fill(1.5),{close:179,bps:200,shares:500,dps:6,roe:20,cf_positive:1,market_cap:1e11}];
test('indicator formulae, threshold boundaries and 16 legacy rules',()=>{
 assert.equal(rules.length,16);
 assert.deepEqual([...new Set(rules.flatMap(([,a])=>a.map(c=>c[1])))].sort(),['<=','=','>=']);
 const a=tape();append(a,dayNumber('2026-12-21'),200,201,2e6);
 const x=metrics(a,3);
 assert.equal(x.rsi14,100);assert.equal(x.break_20d,1);assert.equal(x.break_65d,1);
 assert.equal(x.vol20_ratio,1.9);assert.equal(x.div_yield,3);assert.equal(mask(x)&1,1);
 assert.equal(signals(a,3,[])[7]&1,0);
 assert.throws(()=>append(a,3,199,200,1));
 assert.throws(()=>append(a,4,199,198,1));
});
test('a binary float below the high by less than a displayed tick does not corrupt series',()=>{
 const a=tape();append(a,3,447.9,447.8999938964844,1);
 assert.equal(a[2].at(-1),447.9);
});
