-- Trial only. The raw quote and financial observations remain immutable.
CREATE TABLE IF NOT EXISTS trial_model_base(
 code TEXT PRIMARY KEY, asof TEXT NOT NULL, inputs TEXT NOT NULL CHECK(json_valid(inputs))
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS trial_analysis_input(
 day TEXT NOT NULL, fin TEXT NOT NULL, part INTEGER NOT NULL, body TEXT NOT NULL CHECK(json_valid(body)),
 PRIMARY KEY(day,fin,part)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS trial_analysis_page(
 day TEXT NOT NULL, fin TEXT NOT NULL, part INTEGER NOT NULL,
 body TEXT NOT NULL CHECK(json_valid(body)), n INTEGER NOT NULL, priced INTEGER NOT NULL,
 PRIMARY KEY(day,fin,part)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS trial_analysis_ready(
 day TEXT NOT NULL, fin TEXT NOT NULL, tick INTEGER NOT NULL,
 n INTEGER NOT NULL, priced INTEGER NOT NULL, parts INTEGER NOT NULL,
 PRIMARY KEY(day,fin)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS trial_series(
 code TEXT PRIMARY KEY, day TEXT NOT NULL, tape TEXT NOT NULL CHECK(json_valid(tape))
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS trial_series_hold(
 code TEXT PRIMARY KEY, day TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS trial_signal_page(
 day TEXT NOT NULL, fin TEXT NOT NULL, part INTEGER NOT NULL,
 body TEXT NOT NULL CHECK(json_valid(body)), n INTEGER NOT NULL,
 PRIMARY KEY(day,fin,part)
) WITHOUT ROWID;
