CREATE TABLE IF NOT EXISTS trial_personal_edits(
 seq INTEGER PRIMARY KEY CHECK(seq>0),
 payload TEXT NOT NULL CHECK(length(payload) BETWEEN 40 AND 94000)
);
