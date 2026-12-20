import {unzipSync} from 'fflate';
const requireValid=ok=>{if(!ok)throw Error('unverified statement')};
const clean=s=>s.replace(/<[^>]*>/g,'').trim();
export function listing(text,day){
 const total=Number(/全([0-9,]+)件/.exec(text)?.[1]?.replaceAll(',',''));
 requireValid(Number.isInteger(total)&&total>=0&&total<=5000);
 const entries=[];
 for(const row of text.split(/<tr\b/i)){
  if(!row.includes('決算短信')||!row.includes('kjXbrl'))continue;
  const zip=/href="(\d{18})\.zip"/.exec(row)?.[1];
  if(!zip)continue;
  const pdf=/href="(\d{18})\.pdf"/.exec(row)?.[1];
  const code=/kjCode"[^>]*>\s*(\d[0-9A-Z]{3})0?\s*</.exec(row)?.[1];
  const time=/kjTime"[^>]*>\s*([0-2]\d:[0-5]\d)\s*</.exec(row)?.[1];
  if(!code||!time||!pdf||zip.slice(4)!==pdf.slice(4))continue;
  entries.push({day,code,time,pdf,zip});
 }
 return {pages:Math.max(1,Math.ceil(total/100)),entries};
}
function summary(raw){
 let n=0;
 const files=unzipSync(raw,{filter:f=>{
  if(!/\/Summary\/[^/]+-ixbrl\.htm$/.test(f.name))return false;
  requireValid(++n===1&&f.originalSize<1500000);
  return true;
 }});
 requireValid(n===1);
 return new TextDecoder('utf-8',{fatal:true}).decode(Object.values(files)[0]);
}
const attr=(tag,key)=>new RegExp('\\s'+key+'="([^"]*)"','i').exec(tag)?.[1];
const elements={
 revenue:['NetSales','OperatingRevenues','Revenue','NetSalesIFRS','RevenueIFRS','SalesIFRS'],
 operating_income:['OperatingIncome','OperatingIncomeIFRS','OperatingProfitIFRS'],
 ordinary_income:['OrdinaryIncome'],
 net_income:['ProfitAttributableToOwnersOfParent','NetIncome','ProfitAttributableToOwnersOfParentIFRS','NetIncomeIFRS']
};
const wanted=new Set([...Object.values(elements).flat(),'DividendPerShare']);
function amount(tag,text){
 const s=clean(text).replaceAll(',','').replace(/[△▲]/g,'-');
 if(!s||/^[-―－]$/.test(s))return null;
 const scale=Number(attr(tag,'scale')||0);
 requireValid(/^-?\d+(?:\.\d+)?$/.test(s)&&Number.isInteger(scale)&&Math.abs(scale)<=12);
 const value=Number(s)*10**scale*(attr(tag,'sign')==='-'?-1:1);
 requireValid(Math.abs(value)<=Number.MAX_SAFE_INTEGER);
 return value;
}
export function parseSummary(raw,{code,day}){
 const text=summary(raw),meta=new Map(),contexts=new Map(),facts=new Map();
 for(const [,id,inner] of text.matchAll(/<xbrli:context\s+id="([^"]+)"[^>]*>([\s\S]*?)<\/xbrli:context>/gi)){
  const start=/<xbrli:startDate>([\d-]+)</i.exec(inner)?.[1];
  const end=/<xbrli:endDate>([\d-]+)</i.exec(inner)?.[1];
  if(start&&end)contexts.set(id,{start,end});
 }
 for(const [,kind,tag,inner] of text.matchAll(/<ix:(nonNumeric|nonFraction)\b([^>]*?)(?:\/>|>([\s\S]*?)<\/ix:\1>)/gi)){
  if(!inner)continue;
  const name=attr(tag,'name')?.split(':').at(-1);
  if(kind.toLowerCase()==='nonnumeric'||name==='QuarterlyPeriod'){
   if(['SecuritiesCode','DocumentName','QuarterlyPeriod'].includes(name))meta.set(name,clean(inner));
  }else if(wanted.has(name)){
   const id=attr(tag,'contextRef');
   if(!contexts.has(id))continue;
   const key=id+':'+name,value=amount(tag,inner);
   if(value===null)continue;
   requireValid(!facts.has(key)||facts.get(key)===value);
   facts.set(key,value);
  }
 }
 const title=meta.get('DocumentName')||'',q=meta.get('QuarterlyPeriod')||'';
 requireValid(meta.get('SecuritiesCode')?.slice(0,4)===code&&title.includes('決算短信')&&/^[1234]?$/.test(q));
 const interim=/^[123]$/.test(q),year=interim?'CurrentYearDuration':'NextYearDuration';
 const entries=[];
 for(const [kind,prefix,member] of [
  [interim?'cumulative':'annual',interim?'CurrentAccumulatedQ'+q+'Duration':'CurrentYearDuration','ResultMember'],
  ['forecast_annual',year,'ForecastMember'],
  ['forecast_half',interim?'CurrentAccumulatedQ2Duration':'NextAccumulatedQ2Duration','ForecastMember']
 ]){
  const context=[prefix+'_ConsolidatedMember_'+member,prefix+'_NonConsolidatedMember_'+member,...(member==='ResultMember'?[prefix]:[])].find(id=>contexts.has(id));
  if(!context)continue;
  const {start,end}=contexts.get(context);
  const days=(Date.parse(end)-Date.parse(start))/86400000+1;
  requireValid(days>0&&(member==='ForecastMember'||end<=day));
  const values={};
  for(const [k,names] of Object.entries(elements))values[k]=names.map(n=>facts.get(context+':'+n)).find(x=>x!=null)??null;
  if(kind==='forecast_annual'){
   const ids=[...contexts.keys()].filter(id=>id.startsWith(year)&&id.includes('AnnualMember')&&id.includes('ForecastMember'));
   values.dps=ids.map(id=>facts.get(id+':DividendPerShare')).find(x=>x!=null)??null;
  }
  const held=/REIT/i.test(title.normalize('NFKC'))||(kind.endsWith('annual')&&(days<360||days>371));
  if(Object.values(values).some(x=>x!=null))entries.push({kind,context,start,end,values,held});
 }
 requireValid(entries.length);
 return {title,entries};
}
