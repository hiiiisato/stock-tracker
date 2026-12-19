const dayOf = t => new Date(t+32400000).toISOString().slice(0,10);
export function bar(payload,code,day) {
 const result=payload?.chart?.result?.[0];
 if(result?.meta?.symbol!==code+'.T'||result.meta.currency!=='JPY')throw Error('identity');
 const indexes=(result.timestamp||[]).flatMap((t,i)=>dayOf(t*1000)===day?[i]:[]);
 if(!indexes.length)return {code,state:'missing'};
 if(indexes.length!==1)throw Error('duplicate');
 const q=result.indicators.quote[0];
 const [o,h,l,c,v]=['open','high','low','close','volume'].map(k=>q[k]?.[indexes[0]]);
 if(![o,h,l,c,v].every(Number.isFinite)||!Number.isSafeInteger(v)||v<=0||l<=0||
     l>Math.min(o,c)||h<Math.max(o,c))return {code,state:'hold'};
 return {code,state:result.events?.splits?'action':'observed',o,h,l,c,v};
}
export async function observe(code,day,request=fetch) {
 if(!/^[0-9][0-9A-Z]{3}$/.test(code))throw Error('code');
 const t=Date.parse(day+'T00:00:00+09:00')/1000;
 const url='https://query1.finance.yahoo.com/v8/finance/chart/'+code+'.T?interval=1d&period1='+(t-13*86400)+'&period2='+(t+86400)+'&events=splits';
 const res=await request(url,{redirect:'manual',signal:AbortSignal.timeout(7500),headers:{'User-Agent':'Mozilla/5.0 (compatible; stock-tracker/1.0)'}});
 if(res.status===404)return {code,state:'not_found'};
 if(res.status!==200)throw Error('http '+res.status);
 return bar(await res.json(),code,day);
}
