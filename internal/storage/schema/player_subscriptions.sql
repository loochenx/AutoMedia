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

-- A monotonically increasing declaration revision prevents ABA even when a
-- subscription is cancelled/restored before the old worker observes a pause.
CREATE TABLE IF NOT EXISTS player_authorization_revision (
    subscription_id TEXT PRIMARY KEY REFERENCES player_subscription_origin(subscription_id) ON DELETE CASCADE,
    generation INTEGER NOT NULL CHECK(generation>0),
    incarnation TEXT NOT NULL DEFAULT (lower(hex(randomblob(16))))
);
INSERT OR IGNORE INTO player_authorization_revision(subscription_id,generation)
 SELECT subscription_id,1 FROM player_subscription_origin;
CREATE TRIGGER IF NOT EXISTS player_origin_epoch_insert AFTER INSERT ON player_subscription_origin
BEGIN
 INSERT INTO player_authorization_revision(subscription_id,generation) VALUES(NEW.subscription_id,1);
END;
CREATE TRIGGER IF NOT EXISTS player_origin_epoch_update AFTER UPDATE OF principal_id,managed,self_cancelled ON player_subscription_origin
WHEN OLD.principal_id IS NOT NEW.principal_id OR OLD.managed IS NOT NEW.managed OR OLD.self_cancelled IS NOT NEW.self_cancelled
BEGIN
 UPDATE player_authorization_revision SET generation=generation+1 WHERE subscription_id=NEW.subscription_id;
END;
CREATE TRIGGER IF NOT EXISTS player_subscription_epoch AFTER UPDATE ON subscription
WHEN EXISTS(SELECT 1 FROM player_subscription_origin WHERE subscription_id=NEW.id)
BEGIN
 UPDATE player_authorization_revision SET generation=generation+1 WHERE subscription_id=NEW.id;
END;
CREATE TRIGGER IF NOT EXISTS player_principal_epoch AFTER UPDATE OF generation,enabled ON player_principal
WHEN OLD.generation IS NOT NEW.generation OR OLD.enabled IS NOT NEW.enabled
BEGIN
 UPDATE player_authorization_revision SET generation=generation+1 WHERE subscription_id IN(SELECT subscription_id FROM player_subscription_origin WHERE principal_id=NEW.id AND managed=0);
END;
-- The protocol configuration API advances affected revisions in its own
-- app_config transaction; no app_config triggers (the old cold projection
-- deliberately rejects that trigger surface).

-- One-shot external-write admission is an audit fact, not a receive/move
-- outcome. Cancelling a declaration marks an admitted request as revoked in
-- flight. The transfer intent/ledger remains the remote truth authority.
CREATE TABLE IF NOT EXISTS player_operation_admission (
    id TEXT PRIMARY KEY,
    subscription_id TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    incarnation TEXT NOT NULL,
    principal_generation INTEGER NOT NULL,
    protocol_binding TEXT NOT NULL,
    operation_kind TEXT NOT NULL,
    job_id TEXT NOT NULL DEFAULT '',
    transfer_id TEXT NOT NULL DEFAULT '',
    admitted_at TEXT NOT NULL,
    returned_at TEXT,
    revoked INTEGER NOT NULL DEFAULT 0 CHECK(revoked IN (0,1))
);
CREATE INDEX IF NOT EXISTS player_admission_active ON player_operation_admission(subscription_id,returned_at,revoked);
CREATE TRIGGER IF NOT EXISTS player_epoch_revoke_inflight AFTER UPDATE OF generation ON player_authorization_revision
WHEN OLD.generation IS NOT NEW.generation
BEGIN
 UPDATE player_operation_admission SET revoked=1 WHERE subscription_id=NEW.subscription_id AND returned_at IS NULL;
END;
CREATE TRIGGER IF NOT EXISTS player_epoch_delete_inflight AFTER DELETE ON player_authorization_revision
BEGIN
 UPDATE player_operation_admission SET revoked=1 WHERE subscription_id=OLD.subscription_id AND returned_at IS NULL;
END;
