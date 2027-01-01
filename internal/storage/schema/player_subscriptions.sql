-- Player credentials, ownership and command history are durable control-plane
-- state. No imported legacy preference or credential creates a principal.
CREATE TABLE IF NOT EXISTS player_principal (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    salt BLOB NOT NULL,
    verifier BLOB NOT NULL,
    generation INTEGER NOT NULL DEFAULT 1,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS player_session (
    token_sha256 TEXT PRIMARY KEY,
    principal_id TEXT NOT NULL REFERENCES player_principal(id),
    generation INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_player_session_principal ON player_session(principal_id);
CREATE TABLE IF NOT EXISTS player_subscription_id (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subscription_id TEXT NOT NULL UNIQUE REFERENCES subscription(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS player_subscription_origin (
    subscription_id TEXT PRIMARY KEY REFERENCES subscription(id) ON DELETE CASCADE,
    principal_id TEXT NOT NULL REFERENCES player_principal(id),
    -- An existing subscription is never acquired by a player. An operator edit
    -- adopts the player-created subscription permanently into management.
    managed INTEGER NOT NULL DEFAULT 0 CHECK(managed IN (0,1)),
    player_write INTEGER NOT NULL DEFAULT 0 CHECK(player_write IN (0,1)),
    self_cancelled INTEGER NOT NULL DEFAULT 0 CHECK(self_cancelled IN (0,1))
);
CREATE TRIGGER IF NOT EXISTS player_subscription_adopt
AFTER UPDATE ON subscription
WHEN EXISTS(SELECT 1 FROM player_subscription_origin WHERE subscription_id=NEW.id AND player_write=0)
BEGIN
    UPDATE player_subscription_origin SET managed=1,self_cancelled=0 WHERE subscription_id=NEW.id;
END;
CREATE TABLE IF NOT EXISTS player_command (
    id TEXT PRIMARY KEY,
    principal_id TEXT NOT NULL REFERENCES player_principal(id),
    subscription_id TEXT NOT NULL REFERENCES subscription(id),
    verb TEXT NOT NULL CHECK(verb IN ('create','restore','cancel')),
    subscription_status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    projected INTEGER NOT NULL DEFAULT 0 CHECK(projected IN (0,1))
);
CREATE INDEX IF NOT EXISTS idx_player_command_pending ON player_command(projected,created_at);
CREATE TABLE IF NOT EXISTS player_login_limit (
    window TEXT PRIMARY KEY,
    count INTEGER NOT NULL
);
