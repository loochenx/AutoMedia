-- UI projection only. Domain receipts, deduplication and job lookup never join this table.
CREATE TABLE IF NOT EXISTS job_history_hidden (
    job_id TEXT PRIMARY KEY NOT NULL REFERENCES job_run(id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('succeeded','failed','cancelled')),
    updated_at TEXT NOT NULL
);
-- A retried job can reach the same terminal status within the same clock tick.
CREATE TRIGGER IF NOT EXISTS reveal_new_job_attempt
AFTER UPDATE OF status ON job_run WHEN NEW.status <> OLD.status
BEGIN
    DELETE FROM job_history_hidden WHERE job_id = NEW.id;
END;
