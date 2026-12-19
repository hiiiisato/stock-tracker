export async function quotes(path,env,headers,selected=null){
 if(path==='/quotes')return new Response(page,{headers:{...headers,'Content-Type':'text/html;charset=utf-8','Content-Security-Policy':"default-src 'none'; connect-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'"}});
 const db=env.DB;
 const last=await db.prepare("SELECT day FROM trial_quote_batch ORDER BY day DESC LIMIT 1").first();
 if(!last)return Response.json({rows:[]},{headers});
 const days=(await db.prepare("SELECT DISTINCT day FROM trial_quote_batch ORDER BY day DESC LIMIT 5").all()).results.map(x=>x.day);
 if(selected&&!days.includes(selected))return new Response(null,{status:404,headers});
 const target=selected||last.day;
 const {results}=await db.prepare('SELECT part,stamp,state,body FROM trial_quote_batch WHERE day=? ORDER BY part').bind(target).all();
 const audit=await db.prepare("SELECT * FROM trial_quote_audit ORDER BY day DESC LIMIT 1").first();
 const rows=results.flatMap(r=>JSON.parse(r.body).filter(x=>x.state==='observed'));
 return Response.json({day:target,days,rows,audit,pages:results.filter(r=>r.state==="done").length,seed:results.some(r=>r.state==="seed"),stamp:Math.max(...results.map(r=>r.stamp)),stop:results.some(r=>r.state==='stop'),failed:results.filter(r=>r.state==='error').length},{headers});
}
const page=`<!doctype html><html lang="ja"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>終値の確認｜株式分析</title>
<style>body{background:#0d1117;color:#e6edf3;font:15px/1.6 system-ui;margin:auto;max-width:780px;padding:18px}a{color:#79c0ff;text-decoration:none}nav{display:flex;gap:20px;flex-wrap:wrap}h1{font-size:23px;margin-bottom:6px}small,p{color:#9faeba}strong{color:#68d8bd}select,input,button{font-size:16px;background:#161b22;color:inherit;border:1px solid #30363d;border-radius:8px;padding:10px}input{width:60%}section{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}select{max-width:100%;flex:auto}summary{cursor:pointer}td small{font-size:11px}@media(max-width:480px){body{padding:10px}td,th{font-size:12px}select{font-size:16px}}table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}th,td{text-align:right;padding:12px 4px;border-bottom:1px solid #30363d}th:first-child,td:first-child{text-align:left}small{display:block}button{cursor:pointer}footer{display:flex;justify-content:space-between;margin:18px 0}</style>
<nav><a href="/">ホーム</a><a href="/screen">16条件の試算</a><a href="/daily">財務・開示</a></nav>
<h1>終値の確認</h1><section><select aria-label="取得日" id="day"></select><select aria-label="並び順" id="sort"><option value="code">コード順</option><option value="up">始値から上昇</option><option value="down">始値から下落</option><option value="volume">出来高順</option></select></section><strong id="status">取得状況を確認中…</strong>
<p>Yahoo の当日取得分（公式照合前）。取得中は一部のみ表示します。分割検出・出来高ゼロ・欠損行は除外しています。騰落は同日の始値比です。銘柄コードから開く詳細は別日の保存版です。</p>
<p id="comparison"></p><input type="search" id="search" placeholder="銘柄コード・会社名" aria-label="銘柄検索"> <button id="reload">更新</button>
<section><select id="move" aria-label="値動き"><option value="all">すべての値動き</option><option value="positive">陽線</option><option value="negative">陰線</option><option value="high">高値引けの陽線</option></select>
<select id="liquid" aria-label="最低出来高"><option value="0">出来高指定なし</option><option value="100000">10万株以上</option><option value="1000000">100万株以上</option></select></section>
<table><thead><tr><th>銘柄</th><th>終値（円）</th><th>始値比</th><th>出来高</th></tr></thead><tbody id="list"></tbody></table>
<footer><button id="prev">前へ</button><span id="count"></span><button id="next">次へ</button></footer>
<script>
const el=id=>document.getElementById(id), names=new Map();
let rows=[], q='', start=0,sort='code',move='all',liquid=0,day='',requestId=0;
function change(x){return (x.c/x.o-1)*100}
function include(x){
 return x.v>=liquid&&(move==='all'||(move==='positive'&&x.c>x.o)||(move==='negative'&&x.c<x.o)||(move==='high'&&x.c===x.h&&x.c>x.o));
}
function compare(a,b){
 const diff=sort==='up'?change(b)-change(a):sort==='down'?change(a)-change(b):sort==='volume'?b.v-a.v:0;
 return diff||a.code.localeCompare(b.code);
}
for(const id of ['sort','move','liquid'])el(id).onchange=e=>{
 const v=e.target.value;
 if(id==='sort')sort=v;
 if(id==='move')move=v;
 if(id==='liquid')liquid=Number(v);
 start=0;show();
};
function show(){
 const items=rows.filter(x=>include(x)&&(x.code+' '+(names.get(x.code)||'')).toUpperCase().includes(q)).sort(compare);
 el('list').replaceChildren();
 for(const x of items.slice(start,start+40)){
  const tr=el('list').insertRow(),a=document.createElement('a');
  a.textContent=x.code;a.href='/?ticker='+encodeURIComponent(x.code);
  const sub=document.createElement('small');sub.textContent=names.get(x.code)||'';
  tr.insertCell().append(a,sub);
  tr.insertCell().textContent=x.c.toLocaleString('ja-JP',{maximumFractionDigits:4});
  const pct=tr.insertCell(),delta=change(x);
  pct.textContent=(delta>0?'+':'')+delta.toFixed(2)+'%';
  pct.style.color=delta>0?'#ff938a':delta<0?'#79c0ff':'inherit';
  tr.insertCell().textContent=x.v.toLocaleString('ja-JP');
 }
 el('count').textContent=items.length?(start+1)+'〜'+Math.min(start+40,items.length)+' / '+items.length:'0件';
 el('prev').disabled=start===0;el('next').disabled=start+40>=items.length;
}
el('search').oninput=e=>{q=e.target.value.normalize('NFKC').trim().toUpperCase();start=0;show()};
el('prev').onclick=()=>{start-=40;show();scrollTo(0,0)};
el('next').onclick=()=>{start+=40;show();scrollTo(0,0)};
el('reload').onclick=()=>{day='';refresh()};
el('day').onchange=e=>{day=e.target.value;refresh()};
async function load(){
 const generation=++requestId;
 el('status').textContent='取得状況を確認中…';el('comparison').textContent='';rows=[];start=0;show();
 const r=await fetch('/api/quotes'+(day?'?day='+encodeURIComponent(day):''));if(!r.ok)throw Error();
 const d=await r.json();if(generation!==requestId)return;rows=d.rows;
 el('day').replaceChildren(...(d.days||[]).map(t=>new Option(t,t,false,d.day===t)));
 el('status').textContent=d.day?d.day+'　'+rows.length+'銘柄　取得 '+new Date(d.stamp).toLocaleString('ja-JP',{timeZone:'Asia/Tokyo'})+(d.seed?' 初期登録':' 取得済 '+d.pages+' 組')+(d.stop?' 取得停止':d.failed?' 一部失敗':''):'初回の取引日を待っています';
 if(d.audit){
  const a=d.audit;
  el('comparison').textContent='JPX照合 '+a.day+' ｜ 一致 '+a.matched+' / '+a.compared+' 件 ・ 差異 '+(a.compared-a.matched)+' 件 ・ 参照値なし '+a.no_reference+' 件 ・ 保留等 '+a.withheld+' 件';
 }else el('comparison').textContent='JPX日報の照合待ち';
 show();
}
function refresh(){load().catch(()=>{el('status').textContent='取得できませんでした。ホームで認証を確認してください。';})}
refresh();
fetch('/names.json').then(r=>r.json()).then(data=>{for(const pair of data)names.set(...pair);show()}).catch(()=>{});
</script></html>`;
