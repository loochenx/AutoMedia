-- Keep progress next to discovered_resource and job_run. core.db owns the whitelist.
CREATE TABLE IF NOT EXISTS telegram_checkpoint (
    channel_key TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    scoped INTEGER NOT NULL DEFAULT 0,
    last_id INTEGER NOT NULL,
    last_sync TEXT NOT NULL,
    messages INTEGER NOT NULL,
    resources INTEGER NOT NULL,
    access_state TEXT NOT NULL,
    failure_code TEXT NOT NULL,
    retry_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS telegram_throttle (
    owner TEXT PRIMARY KEY,
    flood_until INTEGER NOT NULL DEFAULT 0,
    recovery_after INTEGER NOT NULL DEFAULT 0
);

-- The channel page keeps its latest snapshot even when task history is cleared.
CREATE TABLE IF NOT EXISTS telegram_recent_status (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
    job_id TEXT NOT NULL,
    state TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS telegram_recent_started AFTER INSERT ON job_run
WHEN NEW.job_kind='telegram_index_recent'
BEGIN
    INSERT INTO telegram_recent_status(singleton,job_id,state,payload_json)
    VALUES(1,NEW.id,NEW.status,NEW.payload_json)
    ON CONFLICT(singleton) DO UPDATE SET
        job_id=excluded.job_id,state=excluded.state,payload_json=excluded.payload_json;
END;
CREATE TRIGGER IF NOT EXISTS telegram_recent_finished AFTER UPDATE OF status ON job_run
WHEN NEW.job_kind='telegram_index_recent'
BEGIN
    UPDATE telegram_recent_status SET state=NEW.status,payload_json=NEW.payload_json
    WHERE job_id=NEW.id;
END;
