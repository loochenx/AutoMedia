-- Runtime-only state. Neither the cursor nor the provider backoff is a setting.
CREATE TABLE IF NOT EXISTS resource_refresh_cursor (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    after_id TEXT NOT NULL DEFAULT '',
    scheduled_slot TEXT NOT NULL DEFAULT '',
    job_id TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS source_poll_state (
    source_key TEXT PRIMARY KEY,
    binding TEXT NOT NULL,
    retry_after INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    fetched_at INTEGER NOT NULL DEFAULT 0,
    hits_json TEXT NOT NULL DEFAULT '[]'
);

-- Only a real, authorized Telegram indexing transaction can bind an indexed
-- resource to an account/channel. Old title-only rows are not backfilled.
CREATE TABLE IF NOT EXISTS telegram_resource_origin (
    resource_id TEXT NOT NULL REFERENCES discovered_resource(id) ON DELETE CASCADE,
    channel_key TEXT NOT NULL,
    owner TEXT NOT NULL,
    channel_identity TEXT NOT NULL,
    evidence_digest TEXT NOT NULL,
    PRIMARY KEY(resource_id,channel_key,owner)
);
CREATE INDEX IF NOT EXISTS idx_telegram_resource_origin_owner ON telegram_resource_origin(owner,channel_key);

-- The global view suppresses only exact raw/projected duplicate metadata;
-- use an indexed lookup instead of scanning the catalog for each raw row.
CREATE INDEX IF NOT EXISTS idx_resource_provider_share ON discovered_resource(provider,share_url,work_id);

-- Persisted manual episode-resolution confirmations (additive, runtime-only).
CREATE TABLE IF NOT EXISTS resource_episode_resolution (
    resource_id TEXT PRIMARY KEY REFERENCES discovered_resource(id) ON DELETE CASCADE,
    statement_id TEXT NOT NULL,
    origin_id TEXT NOT NULL,
    mode TEXT NOT NULL,
    variant_id TEXT NOT NULL DEFAULT '',
    source_tmdb_id INTEGER,
    targets_json TEXT NOT NULL DEFAULT '[]',
    revision INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'resolved',
    updated_at TEXT NOT NULL
);
