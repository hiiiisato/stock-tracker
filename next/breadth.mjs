// Only use the immediately preceding open session, never a stale quote.
export function priorClose(tape,prior){
 const [dates,prices]=tape;
 const p=prices.at(-1);
 return dates.at(-1)===prior&&Number.isFinite(p)&&p>0?p:null;
}
export const breadthSQL=`WITH prices AS MATERIALIZED (
 SELECT json_extract(j.value,'$[0]') code,json_extract(j.value,'$[1]') name,
 json_extract(j.value,'$[2]') price,json_extract(j.value,'$[27]') prev
 FROM trial_analysis_page p JOIN trial_analysis_ready r USING(day,fin)
 CROSS JOIN json_each(p.body) j WHERE p.day=?1 AND p.fin=?2
), moves AS MATERIALIZED (
 SELECT code,name,price,round((price-prev)*100.0/prev,4) change
 FROM prices WHERE prev>0 AND price>0
), ranks AS MATERIALIZED (
 SELECT * FROM moves WHERE abs(change)<=50
)
INSERT OR IGNORE INTO trial_breadth
SELECT ?1,?2,?3,sum(change>0),sum(change<0),sum(change=0),
 (SELECT json_group_array(json_array(code,name,price,change)) FROM (SELECT * FROM ranks ORDER BY change DESC,code LIMIT 5)),
 (SELECT json_group_array(json_array(code,name,price,change)) FROM (SELECT * FROM ranks ORDER BY change,code LIMIT 5))
FROM moves HAVING count(*)>=?4 AND count(DISTINCT code)=count(*)`;
export async function publishBreadth(db,day,prior){
 const run=await db.prepare('SELECT fin FROM trial_analysis_ready r WHERE r.day=? AND NOT EXISTS(SELECT 1 FROM trial_breadth b WHERE b.day=r.day AND b.fin=r.fin) ORDER BY fin DESC LIMIT 1').bind(day).first();
 if(run)await db.prepare(breadthSQL).bind(day,run.fin,prior,3800).run();
}
