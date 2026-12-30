-- Historical schedule facts, never inventory, a transfer receipt or permission to acquire.
CREATE TABLE IF NOT EXISTS migration_episode_evidence (
 subscription_id TEXT NOT NULL, subscription_created TEXT NOT NULL,
 work_id TEXT NOT NULL, season_number INTEGER NOT NULL CHECK(season_number>0),
 episode_number INTEGER NOT NULL CHECK(episode_number>0), air_date TEXT NOT NULL,
 title TEXT NOT NULL DEFAULT '', hold INTEGER NOT NULL CHECK(hold IN(0,1)),
 PRIMARY KEY(subscription_id,subscription_created,work_id,season_number,episode_number)
);
CREATE INDEX IF NOT EXISTS idx_history_coord ON migration_episode_evidence(work_id,season_number,episode_number,hold);
