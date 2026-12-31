-- Read-only TMDB observations. Never an acquisition input or an asset receipt.
-- season=-1 is the show's season manifest; >=0 is an individual season.
CREATE TABLE IF NOT EXISTS airing_observation (
 work_id TEXT NOT NULL REFERENCES media_work(id) ON DELETE CASCADE,
 season INTEGER NOT NULL CHECK(season>=-1),
 tmdb_id INTEGER NOT NULL CHECK(tmdb_id>0),
 payload TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(payload)),
 observed INTEGER NOT NULL DEFAULT 0, attempted INTEGER NOT NULL DEFAULT 0,
 due INTEGER NOT NULL DEFAULT 0, leased_until INTEGER NOT NULL DEFAULT 0,
 token TEXT NOT NULL DEFAULT '', failures INTEGER NOT NULL DEFAULT 0,
 outcome TEXT NOT NULL DEFAULT 'unknown', PRIMARY KEY(work_id,season)
);
