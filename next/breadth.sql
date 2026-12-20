CREATE TABLE IF NOT EXISTS trial_breadth(
 day TEXT NOT NULL,fin TEXT NOT NULL,prior TEXT NOT NULL,
 up INTEGER NOT NULL,down INTEGER NOT NULL,flat INTEGER NOT NULL,
 gainers TEXT NOT NULL CHECK(json_valid(gainers)),losers TEXT NOT NULL CHECK(json_valid(losers)),
 PRIMARY KEY(day,fin),CHECK(prior<day)
) WITHOUT ROWID;
