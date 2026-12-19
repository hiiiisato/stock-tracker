import {rules} from './rules.js';
import {valuation} from './valuation.js';
const el=id=>document.getElementById(id);
const node=(tag,label)=>{const x=document.createElement(tag);x.textContent=label;return x};
const num=(x,suffix='',precision=2)=>Number.isFinite(x)?x.toLocaleString('ja-JP',{maximumFractionDigits:precision})+suffix:'—';
const pct=v=>num(v==null?null:v*100,'%');
const norm=v=>v.normalize('NFKC').toUpperCase().trim();
const state={preset:'all',source:'legacy',signals:{},rows:[],order:'size',filter:'all',q:'',offset:0,active:null,meta:null,version:0};
const pageSize=35;
const filters={all:()=>true,growth:r=>r[13],legacy:r=>r[8]===1,both:r=>r[13]&&r[8]===1,low:r=>r[5]!=null&&r[5]<1};
const sorts={size:r=>r[21],up:r=>r[7],roe:r=>r[11],pbr:r=>r[5]==null?null:-r[5],code:()=>0};
function passes(r,i){
 const sig=state.signals[r[0]];
 return Boolean(sig&&(sig[state.source==='annual'?7:0]&(1<<i)));
}
function recount(){
 const counts=rules.map((_,i)=>state.rows.filter(r=>passes(r,i)).length);
 el('preset').replaceChildren(new Option('日次16条件 ・ 指定なし','all'),...rules.map(([name],i)=>new Option(name+'（'+counts[i]+'）',String(i))));
 el('preset').value=state.preset;
 const n=Object.keys(state.signals).length;
 el('coverage').textContent='日次16条件の対象 '+n.toLocaleString()+'銘柄 ｜ '+(state.source==='annual'?'年次実績5指標を反映・その他の財務は固定':'財務は復元時点・価格指標を日次更新')+'。下の条件と組み合わせられます。';
}
function render(){
 const key=sorts[state.order];
 const items=state.rows.filter(r=>(state.preset==='all'||passes(r,+state.preset))&&filters[state.filter](r)&&norm(r[0]+r[1]).includes(state.q));
 items.sort((a,b)=>((key(b)??-Infinity)-(key(a)??-Infinity))||a[0].localeCompare(b[0]));
 const start=state.offset,body=el('list');body.replaceChildren();
 for(const r of items.slice(start,start+pageSize)){
  const row=body.insertRow(),link=node('button',r[1]);
  link.onclick=()=>show(r);row.insertCell().append(link,node('small',r[0]));
  [num(r[2]),num(r[6]?.[0],'',0),num(r[9],'',0),num(r[7],'%',1),num(r[4]),num(r[5]),pct(r[11])].forEach((x,i)=>{
   const td=row.insertCell();td.textContent=x;
   if(i>=4)td.className='desktop';
   if(i===3&&r[7]!=null)td.style.color=r[7]>=0?'#ff938a':'#79c0ff';
  });
 }
 el('note').textContent=items.length?items.length.toLocaleString()+'銘柄 ｜ 銘柄名で試算・開示を表示':'該当する銘柄がありません';
 el('position').textContent=items.length?(start+1)+'〜'+Math.min(items.length,start+pageSize)+' / '+items.length:'0件';
 el('prev').disabled=!start;el('next').disabled=start+pageSize>=items.length;
}
function simulate(){
 const r=state.active,box=el('forecast'),p=el('price').valueAsNumber,g=el('growth').valueAsNumber;
 box.replaceChildren();el('scenario').textContent='旧式の試算に必要な財務値が不足しています。';
 if(!r?.[20]||!r[6])return;
 if(!(p>0&&p<=1e9)||el('growth').validity.badInput||Math.abs(g)>50){el('scenario').textContent='正の株価と、−50〜50%の増益率を指定してください。';return}
 const [old,fwd,eps,bps,eq,a,b,c]=r[20];
 const v=valuation(p,fwd,eps,bps,eq,...(Number.isFinite(g)?[null,null,g/100]:[a,b,c]),r[21]==null?null:r[21]*(p/r[2]));
 if(!v){el('scenario').textContent='試算範囲外です。';return}
 v.years.forEach((value,i)=>{
  const d=node('div',num(value,'',0)),bar=node('i','');
  bar.style.height=100*value/Math.max(...v.years)+'px';d.append(bar,node('small',i?i+'年後':'現在'));box.append(d);
 });
 el('scenario').textContent='旧式 '+num(v.years[0],'円')+' ｜ 3年後 '+num(v.years[3],'円')+'（'+num(v.up,'%')+'）';
}
function reset(){el('price').value=state.active[2];el('growth').value='';simulate()}
async function get(path){
 const r=await fetch(path);
 if(!r.ok)throw Error('unavailable');
 return r.json();
}
function key(){return '?day='+state.meta.day+'&fin='+state.meta.fin}
async function show(r){
 const version=++state.version;state.active=r;
 el('name').textContent=r[0]+'　'+r[1];el('detail').href='/?ticker='+encodeURIComponent(r[0]);
 const boxes=el('stats');boxes.replaceChildren();
 for(const [k,v] of [['終値',num(r[2])],['旧式',num(r[6]?.[0])],['年次試算',num(r[9])],['PER',num(r[4],'倍')],['PBR',num(r[5],'倍')],['ROE',pct(r[11])],['増収率',pct(r[10])],['営業利益率',pct(r[12])],['自己資本比率',pct(r[24])],['実績EPS',num(r[22])],['実績BPS',num(r[23])],['成長条件',r[13]?'合致':'対象外']]){
  const d=node('div','');d.append(node('small',k),node('b',v));boxes.append(d);
 }
 const sig=state.signals[r[0]];
 el('technical').replaceChildren();
 if(sig){
  const matches=rules.filter((_,i)=>passes(r,i)).map(x=>x[0]);
  el('technical').append(node('p','RSI '+num(sig[1])+' ｜ 25日騰落 '+num(sig[2],'%')+' ｜ 25日線乖離 '+num(sig[3],'%')+' ｜ 出来高 '+num(sig[4],'倍')+' ｜ 20日平均売買代金 '+num(sig[5],'億円')));
  el('technical').append(node('p','日次条件 ｜ '+(matches.join('、')||'該当なし')));
 }else el('technical').textContent='価格履歴不足または権利確認待ち';
 el('basis').textContent=r[14]?[r[14]+'期末',r[17],r[18]==='consolidated'?'連結':'単体',r[16]+' 提出',r[15]].join(' ｜ '):'対象となる年次実績なし';
 el('news').textContent='読込中…';reset();el('panel').showModal();el('panel').scrollTop=0;
 try{
  const items=await get('/model/news'+key()+'&code='+encodeURIComponent(r[0]));
  if(version!==state.version)return;
  el('news').textContent=items.length?'':'直近の取得分に該当なし';
  for(const n of items){
   if(!/^\d{12,25}$/.test(n.pdf))continue;
   const a=node('a',n.day+'　'+n.title);
   a.href='https://www.release.tdnet.info/inbs/'+n.pdf+'.pdf';a.target='_blank';a.rel='noopener noreferrer';el('news').append(a);
  }
 }catch{if(version===state.version)el('news').textContent='開示を取得できませんでした。'}
}
async function load(){
 const meta=state.meta=await get('/model/latest');
 const pages=await Promise.all(Array.from({length:Math.ceil(meta.parts/8)},(_,i)=>get('/model/rows'+key()+'&part='+i*8)));
 const rows=pages.flat(2);
 if(rows.length!==meta.n||new Set(rows.map(r=>r[0])).size!==meta.n||rows.filter(r=>r[6]).length!==meta.priced)throw Error('incomplete');
 const signals=Object.assign({},...await get('/model/signals'+key()+'&part=0'));
 const covered=rows.filter(r=>signals[r[0]]?.length===10).length;
 if(covered<3800||covered!==Object.keys(signals).length)throw Error('signal coverage');
 state.signals=signals;state.rows=rows;
 recount();
 el('status').textContent='終値 '+meta.day+' ｜ 年次財務の取得 '+meta.fin+' ｜ 旧式 '+meta.priced.toLocaleString()+'銘柄（試算）';
 restore();
 const code=new URLSearchParams(location.search).get('code');
 const hit=rows.find(r=>r[0]===code);if(hit)show(hit);
}
function restore(){for(const id of ['q','filter','order','preset','source'])el(id).value=state[id];render()}
for(const id of ['q','filter','order','preset','source'])el(id).oninput=e=>{state[id]=id==='q'?norm(e.target.value):e.target.value;state.offset=0;if(id==='source')recount();render()};
for(const [id,step] of [['prev',-1],['next',1]])el(id).onclick=()=>{state.offset+=pageSize*step;render();scrollTo(0,0)};
el('reset').onclick=reset;el('price').oninput=el('growth').oninput=simulate;
el('close').onclick=()=>el('panel').close();
window.onpageshow=()=>{if(state.rows.length)restore()};
load().catch(()=>{el('status').textContent='集計を読み込めませんでした。ホームから再認証してください。'});
