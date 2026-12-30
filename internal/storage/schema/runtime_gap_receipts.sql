-- An accepted request survives job history cleanup. No FK to volatile job_run,
-- no credentials or provider data, and not a scheduler task.
CREATE TABLE IF NOT EXISTS gap_refresh_receipt (
 request_key TEXT PRIMARY KEY,
 fingerprint TEXT NOT NULL,
 accepted_count INTEGER NOT NULL CHECK(accepted_count>0),
 job_ids_json TEXT NOT NULL CHECK(json_valid(job_ids_json)),
 created_at TEXT NOT NULL
);
