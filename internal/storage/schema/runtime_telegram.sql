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
