CREATE TABLE IF NOT EXISTS trial_filing_job(
 day TEXT NOT NULL, item TEXT NOT NULL, code TEXT, published TEXT, pdf TEXT,
 state TEXT NOT NULL DEFAULT 'queued', due INTEGER NOT NULL DEFAULT 0,
 attempts INTEGER NOT NULL DEFAULT 0, digest TEXT, body TEXT CHECK(body IS NULL OR json_valid(body)),
 PRIMARY KEY(day,item)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS trial_filing_due ON trial_filing_job(state,due,day);
