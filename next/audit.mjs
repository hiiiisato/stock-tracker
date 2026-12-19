// One completed JPX report per run. Never change the original observations.
export async function audit(db,stamp){
 const pending=await db.prepare(`SELECT j.day FROM daily_job j
 WHERE j.state='observed' AND EXISTS(SELECT 1 FROM trial_quote_batch b WHERE b.day=j.day)
 AND NOT EXISTS(SELECT 1 FROM trial_quote_audit a WHERE a.day=j.day)
 AND j.day < date(?/1000, 'unixepoch','+9 hours') ORDER BY j.day LIMIT 1`).bind(stamp).first();
 if(!pending)return;
 await db.prepare(`INSERT OR IGNORE INTO trial_quote_audit
 SELECT ?,?,COUNT(p.close),SUM(CASE WHEN p.close IS NOT NULL AND
 round(p.close,2)=round(json_extract(x.value,'$.c'),2) THEN 1 ELSE 0 END),
 SUM(CASE WHEN p.close IS NULL AND json_extract(x.value,'$.state')='observed' THEN 1 ELSE 0 END),
 SUM(CASE WHEN json_extract(x.value,'$.state')!='observed' THEN 1 ELSE 0 END)
 FROM trial_quote_batch b CROSS JOIN json_each(b.body) x
 LEFT JOIN observed_close p ON p.day=b.day AND p.code=json_extract(x.value,'$.code')
 AND json_extract(x.value,'$.state')='observed'
 WHERE b.day=? HAVING count(*)>0`).bind(pending.day,stamp,pending.day).run();
}
