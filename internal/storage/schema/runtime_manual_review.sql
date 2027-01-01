-- Review plans freeze a single exact leaf and its canonical target; no raw provider credentials.
CREATE TABLE IF NOT EXISTS manual_import_plan(
 id TEXT PRIMARY KEY, actor TEXT NOT NULL, run_id TEXT NOT NULL, group_id TEXT NOT NULL,
 revision INTEGER NOT NULL, choice_json TEXT NOT NULL, digest TEXT NOT NULL,
 expires_at INTEGER NOT NULL, retry INTEGER NOT NULL CHECK(retry IN(0,1)),
 job_id TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS manual_import_history(
 id TEXT PRIMARY KEY, status TEXT NOT NULL, summary_json TEXT NOT NULL,
 source_digest TEXT NOT NULL
);
