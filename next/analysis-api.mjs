export async function analysisApi(db,url,headers){
 const json=value=>new Response(value,{headers:{...headers,'content-type':'application/json; charset=utf-8'}});
 const deny=status=>new Response(null,{status,headers});
 if(url.pathname==='/model/latest'){
  const row=await db.prepare('SELECT * FROM trial_analysis_ready ORDER BY day DESC,fin DESC LIMIT 1').first();
  return row?json(JSON.stringify(row)):deny(503);
 }
 const params=url.searchParams,day=params.get('day'),fin=params.get('fin');
 if(![day,fin].every(x=>/^\d{4}-\d{2}-\d{2}$/.test(x)))return deny(400);
 if(url.pathname==='/model/news'){
  const code=params.get('code');
  if(!/^[0-9][0-9A-Z]{3}$/.test(code))return deny(400);
  const {results}=await db.prepare(`SELECT i.day,i.pub,i.title,i.pdf FROM notice_item i WHERE i.code=?
  AND i.day BETWEEN date(?,'-7 days') AND date('now','+9 hours') ORDER BY i.day DESC,i.pub DESC LIMIT 20`).bind(code,day).all();
  return json(JSON.stringify(results));
 }
 if(!['/model/rows','/model/signals'].includes(url.pathname))return deny(404);
 const part=params.get('part');
 if(!/^\d{1,3}$/.test(part)||+part%8!==0)return deny(400);
 if(url.pathname==='/model/signals'){
  const row=await db.prepare(`SELECT '['||group_concat(body,',')||']' content FROM
   (SELECT p.body FROM trial_signal_page p JOIN trial_analysis_ready r USING(day,fin)
    WHERE p.day=? AND p.fin=? ORDER BY p.part)`).bind(day,fin).first();
  return row?.content?json(row.content):deny(404);
 }
 const row=await db.prepare(`SELECT '['||group_concat(body,',')||']' content FROM
 (SELECT p.body FROM trial_analysis_page p JOIN trial_analysis_ready r USING(day,fin)
 WHERE p.day=? AND p.fin=? AND p.part>=? AND p.part<? ORDER BY p.part)`).bind(day,fin,+part,+part+8).first();
 return row?.content?json(row.content):deny(404);
}
