// Frozen parity model. Prices in JPY; growth and equity inputs as fractions.
const clip=(x,min,max)=>Math.max(min,Math.min(max,x));
const lookup=(table,x)=>table.findLast(([cut])=>x>=cut)?.[1]??table[0][1];
const discount=[[0,.5],[.1,.6],[.33,.65],[.5,.7],[.67,.75],[.8,.8]];
const risk=[[0,.33],[.25,.5],[.34,.66],[.41,.8],[.5,1]];
export function rounded(x,d=2){
 if(!Number.isFinite(x))return null;
 if(Number.isSafeInteger(x*2**(d+1))&&Math.abs(x*2**(d+1))%2===1){
  const lo=Math.floor(x*10**d);
  return (lo%2===0?lo:lo+1)/10**d;
 }
 return Number(x.toFixed(d));
}
export function valuation(p,fwd,actual,bps,equity,short,long,ordinary,cap=null){
 if(![p,bps,equity].every(v=>Number.isFinite(v)&&v>0)||p/bps<.1||p/bps>100)return null;
 let eps=fwd>0&&actual>0&&fwd>2*actual?actual:
  fwd>0&&p/fwd>=3?fwd:actual>0&&p/actual>=3?actual:Math.max(0,fwd??0,actual??0);
 eps=Math.min(eps,p/3);
 const first=clip(short??long??ordinary??0,-.5,.5),last=clip(long??short??ordinary??0,-.2,.2);
 const years=[];
 let now,bizRatio,upper;
 for(let y=0;y<=5;y++){
  if(y){
   const retained=eps*.7,assets=bps/equity+retained;
   bps+=retained;
   equity=clip((bps/assets+equity)/2,.01,1);
   eps*=1+clip(last+(first-last)*.6**(y-1),-.5,.5);
  }
  const asset=bps*lookup(discount,equity);
  const biz=eps*clip(eps/bps*equity,0,.2)*150*clip(1/equity/3+.5,1,1.5);
  const value=(asset+biz)*lookup(risk,p/bps);
  if(!y){now=value;bizRatio=biz/(asset+biz);upper=asset+2*biz}
  years.push(rounded(value));
 }
 const mult=(years[3]+now)/2/p;
 return {years,ratio:rounded(now/p,4),up:rounded((years[3]/p-1)*100),
  pass:Number(bizRatio<=.9&&upper>p&&years[3]>p&&mult>=1.7&&(cap==null||(cap>=3e9&&cap<=2e11)))};
}
