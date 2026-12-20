// Percentiles over a fixed complete observation set. Ties share a rank.
export const rankSQL = `WITH raw AS MATERIALIZED (
 SELECT p.day, json_extract(j.value,'$[0]') AS code,
 json_extract(j.value,'$[6]') AS growth,
 json_extract(j.value,'$[7]') AS roe,
 json_extract(j.value,'$[8]') AS margin
 FROM report_page p JOIN report_block b USING(digest) JOIN report_ready r USING(day), json_each(b.body) j
 WHERE p.day=?1 AND json_extract(j.value,'$[2]') BETWEEN date(p.day,'-18 months') AND p.day
), ranked AS (
 SELECT code,growth,roe,margin,
 round(100*percent_rank() OVER (ORDER BY growth),1) AS gr,
 round(100*percent_rank() OVER (ORDER BY roe),1) AS rr,
 round(100*percent_rank() OVER (ORDER BY margin),1) AS mr
 FROM raw WHERE growth IS NOT NULL AND roe IS NOT NULL AND margin IS NOT NULL
), selected AS (
 SELECT code,gr,rr,mr FROM ranked WHERE growth>=0.10 AND roe>=0.10 AND margin>=0.10 ORDER BY code
)
INSERT OR IGNORE INTO daily_screen(day,tick,candidates,eligible,matches)
SELECT ?1,?2,json_group_array(json_array(code,gr,rr,mr)),(SELECT count(*) FROM ranked),count(*) FROM selected
HAVING (SELECT count(*) FROM ranked)>=3000`;
export async function rank(db, day, now) {
  const status = await db
    .prepare('SELECT day FROM daily_screen WHERE day=?')
    .bind(day)
    .first();
  if (status) return;
  await db.prepare(rankSQL).bind(day, now).run();
  if (
    !(await db
      .prepare('SELECT day FROM daily_screen WHERE day=?')
      .bind(day)
      .first())
  )
    throw Error('screen incomplete');
}
