import {rules} from './rules.mjs';
import {rounded as round} from './valuation.mjs';
const sum=a=>a.reduce((x,y)=>x+y,0);
function ema(a,n){
 if(a.length<n)return [];
 const k=2/(n+1),result=[sum(a.slice(0,n))/n];
 for(let i=n;i<a.length;i++)result.push(a[i]*k+result.at(-1)*(1-k));
 return result;
}
function cross(a){
 if(a.length<35)return 0;
 const fast=ema(a,12),macd=ema(a,26).map((v,i)=>fast[i+14]-v),signal=ema(macd,9);
 for(let j=1;j<=Math.min(5,signal.length-1);j++)
  if(macd.at(-j-1)<signal.at(-j-1)&&macd.at(-j)>=signal.at(-j))return 1;
 return 0;
}
function rsi(a){
 if(a.length<15)return null;
 let g=0,l=0;
 for(let i=1;i<a.length;i++){
  const diff=a[i]-a[i-1],up=Math.max(0,diff),down=Math.max(0,-diff);
  if(i<=14){g+=up;l+=down;if(i===14){g/=14;l/=14}}
  else{g=(13*g+up)/14;l=(13*l+down)/14}
 }
 return round(l===0?100:100-100/(1+g/l));
}
function volatility(a){
 if(a.length<62)return null;
 const changes=a.slice(-61).map((v,i)=>Math.log(v/a.at(i-62))),m=sum(changes)/61;
 return round(Math.sqrt(sum(changes.map(v=>(v-m)**2))/60*252)*100);
}
export function mask(fields){
 return rules.reduce((bits,[,conds],i)=>bits|(conds.every(([key,op,t])=>{
  const v=fields[key];return v!=null&&(op==='>='?v>=t:op==='<='?v<=t:op==='='?v===t:false);
 })?1<<i:0),0);
}
export const dayNumber=day=>Math.round((Date.parse(day)-Date.parse('2026-12-18'))/86400000);
export function append(series,d,p,h,v){
 const [dates,closes,highs,vols,turnover]=series;
 if(d<=dates.at(-1)||![p,h,v].every(x=>Number.isFinite(x)&&x>0)||round(h)<round(p))throw Error('untrusted bar');
 dates.push(d);closes.push(p);highs.push(Math.max(h,p));vols.push(v);turnover.push(p*v/1e8);
 while(dates[0]<d-500){dates.shift();closes.shift()}
 highs.splice(0,Math.max(0,highs.length-Math.min(66,dates.length)));
 for(const a of [vols,turnover])a.splice(0,Math.max(0,a.length-Math.min(20,dates.length)));
}
export function metrics([dates,a,h,v,t,base],d){
 const n=a.length,p=a.at(-1);
 if(n<5||dates.at(-1)<d-10)return null;
 const ma=k=>n>=k?sum(a.slice(-k))/k:null;
 const m25=ma(25),m75=ma(75),highest=Math.max(...a.slice(dates.findIndex(x=>x>=d-380)));
 const turnover=t.filter(x=>x!=null);
 const fields={...base,close:p,
  chg25d:n>25?round((p/a.at(-26)-1)*100):null,
  dev_ma25:m25?round((p-m25)/m25*100):null,
  dev_ma75:m75?round((p-m75)/m75*100):null,
  ma25_vs_ma75:m75?round(m25,4)-round(m75,4):null,
  dev_high52w:round((p/highest-1)*100),
  vol20_ratio:n>=20&&v.at(-1)>0?round(v.at(-1)/(sum(v)/20)):null,
  turnover_20d:n>=20&&turnover.length?round(sum(turnover)/turnover.length):null,
  break_20d:Number(n>=21&&h.at(-1)>=Math.max(...h.slice(-21,-1))),
  break_65d:Number(n>=66&&h.at(-1)>=Math.max(...h.slice(-66,-1))),
  volatility_60d:volatility(a),rsi14:rsi(a),macd_gc:cross(a)};
 if(d>0){
  fields.market_cap=base.market_cap!=null?Math.trunc(base.market_cap*(p/base.close)):null;
  // Do not extrapolate rounded valuation multiples to new dates.
  fields.pbr=base.bps>0?round(p/base.bps):null;
  fields.div_yield=base.dps>0?round(base.dps/p*100):null;
 }
 return fields;
}
export function signals(series,d,annual){
 const fields=metrics(series,d);
 if(!fields)return null;
 // Never silently substitute annual financials for the legacy inputs.
 const recent={...fields,roe:annual[11]==null?null:round(annual[11]*100),
  rev_growth:annual[10]==null?null:round(annual[10]*100),
  op_margin:annual[12]==null?null:round(annual[12]*100),
  pbr:annual[5],eps_growth:annual[26]==null?null:round(annual[26]*100)};
 return [mask(fields),fields.rsi14,fields.chg25d,fields.dev_ma25,fields.vol20_ratio,
  fields.turnover_20d,fields.dev_high52w,mask(recent),fields.pbr,fields.div_yield];
}
