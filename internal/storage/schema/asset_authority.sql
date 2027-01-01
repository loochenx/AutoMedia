-- An operator's narrowly scoped authorization is not proof of original delivery.
CREATE TABLE IF NOT EXISTS asset_authority (
    asset_id TEXT PRIMARY KEY, version INTEGER NOT NULL CHECK(version>=2),
    state TEXT NOT NULL CHECK(state IN ('granted','revoked')),
    scope TEXT NOT NULL CHECK(scope='restore_only'),
    evidence_digest TEXT NOT NULL CHECK(length(evidence_digest)=64),
    subject_json TEXT NOT NULL,
    granted_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS asset_authority_preview (
    id TEXT PRIMARY KEY, asset_id TEXT NOT NULL, actor TEXT NOT NULL, session_digest TEXT NOT NULL,
    version INTEGER NOT NULL, evidence_digest TEXT NOT NULL,
    subject_json TEXT NOT NULL, expires_at INTEGER NOT NULL,
    consumed INTEGER NOT NULL DEFAULT 0 CHECK(consumed IN (0,1))
);
CREATE INDEX IF NOT EXISTS asset_authority_preview_expiry ON asset_authority_preview(expires_at);
CREATE TABLE IF NOT EXISTS asset_authority_event (
    actor TEXT NOT NULL, operation_id TEXT NOT NULL, asset_id TEXT NOT NULL,
    verb TEXT NOT NULL CHECK(verb IN ('grant','revoke')),
    request_digest TEXT NOT NULL, version INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('granted','revoked')),
    scope TEXT NOT NULL CHECK(scope='restore_only'),
    evidence_digest TEXT NOT NULL, subject_json TEXT NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY(actor,operation_id), UNIQUE(asset_id,version)
);
CREATE TRIGGER IF NOT EXISTS asset_authority_event_no_update BEFORE UPDATE ON asset_authority_event
 BEGIN SELECT RAISE(ABORT,'asset authority event is immutable'); END;
CREATE TRIGGER IF NOT EXISTS asset_authority_event_no_delete BEFORE DELETE ON asset_authority_event
 BEGIN SELECT RAISE(ABORT,'asset authority event is immutable'); END;
CREATE TRIGGER IF NOT EXISTS asset_authority_event_no_replace BEFORE INSERT ON asset_authority_event
 WHEN EXISTS (SELECT 1 FROM asset_authority_event WHERE actor=NEW.actor AND operation_id=NEW.operation_id OR asset_id=NEW.asset_id AND version=NEW.version)
 BEGIN SELECT RAISE(ABORT,'asset authority event already recorded'); END;
