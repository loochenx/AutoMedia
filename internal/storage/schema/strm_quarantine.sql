-- A plan identifies exactly ONE local filesystem entry. No cloud authority.
CREATE TABLE IF NOT EXISTS strm_quarantine (
 id TEXT PRIMARY KEY, actor TEXT NOT NULL, principal TEXT NOT NULL,
 root TEXT NOT NULL, path TEXT NOT NULL, manifest TEXT NOT NULL CHECK(json_valid(manifest)),
 digest TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN
 ('preview','moving','held','restoring','restored','review','rejected')),
 action TEXT NOT NULL DEFAULT 'move', restore_ticket TEXT NOT NULL DEFAULT '', restore_session TEXT NOT NULL DEFAULT '', restore_until INTEGER NOT NULL DEFAULT 0, expiry INTEGER NOT NULL, updated INTEGER NOT NULL, note TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS strm_quarantine_path_held ON strm_quarantine(path)
 WHERE state IN ('moving','held','restoring','review');
CREATE TABLE IF NOT EXISTS strm_quarantine_event (
 seq INTEGER PRIMARY KEY, op TEXT NOT NULL REFERENCES strm_quarantine(id),
 state TEXT NOT NULL, at INTEGER NOT NULL);
CREATE TRIGGER IF NOT EXISTS strm_quarantine_record AFTER UPDATE OF state ON strm_quarantine
 BEGIN INSERT INTO strm_quarantine_event(op,state,at) VALUES(NEW.id,NEW.state,NEW.updated); END;
-- Fence registration and new receipts for reserved paths during a rename.
-- A crash leaves its exact reservation visible; explicit reconciliation only reads the two filesystem entries.
CREATE TRIGGER IF NOT EXISTS strmq_no_register_while_moving BEFORE INSERT ON media_asset
 WHEN EXISTS(SELECT 1 FROM strm_quarantine WHERE state IN('moving','restoring','review') AND (lower(path)=lower(NEW.strm_path) OR instr(NEW.strm_path,'/./') OR instr(NEW.strm_path,'/../') OR instr(NEW.strm_path,'//')))
 BEGIN SELECT RAISE(ABORT,'local quarantine is committing'); END;
CREATE TRIGGER IF NOT EXISTS strmq_no_update_while_moving BEFORE UPDATE ON media_asset
 WHEN EXISTS(SELECT 1 FROM strm_quarantine WHERE state IN('moving','restoring','review') AND (lower(path)=lower(NEW.strm_path) OR instr(NEW.strm_path,'/./') OR instr(NEW.strm_path,'/../') OR instr(NEW.strm_path,'//')))
 BEGIN SELECT RAISE(ABORT,'local quarantine is committing'); END;
CREATE TRIGGER IF NOT EXISTS strmq_no_receipt_while_moving BEFORE INSERT ON asset_delivery_receipt
 WHEN EXISTS(SELECT 1 FROM strm_quarantine WHERE state IN('moving','restoring','review') AND (lower(path)=lower(NEW.strm_path) OR instr(NEW.strm_path,'/./') OR instr(NEW.strm_path,'/../') OR instr(NEW.strm_path,'//')))
 BEGIN SELECT RAISE(ABORT,'local quarantine is committing'); END;

CREATE TABLE IF NOT EXISTS strm_quarantine_scan (
 scan TEXT NOT NULL REFERENCES inventory_scan(id) ON DELETE CASCADE,
 path TEXT NOT NULL, file_id TEXT NOT NULL, PRIMARY KEY(scan,path));
CREATE TRIGGER IF NOT EXISTS strmq_event_no_update BEFORE UPDATE ON strm_quarantine_event
 BEGIN SELECT RAISE(ABORT,'immutable local quarantine history'); END;
CREATE TRIGGER IF NOT EXISTS strmq_event_no_delete BEFORE DELETE ON strm_quarantine_event
 BEGIN SELECT RAISE(ABORT,'immutable local quarantine history'); END;
-- Explicit transition actors are separate from the original immutable name.
-- Historical state events without actor evidence remain untouched.
CREATE TABLE IF NOT EXISTS strm_quarantine_event_actor(
 seq INTEGER PRIMARY KEY REFERENCES strm_quarantine_event(seq),
 owner_id TEXT NOT NULL CHECK(owner_id='console/singleton/1'),
 actor TEXT NOT NULL CHECK(actor!='')
);
CREATE TRIGGER IF NOT EXISTS strmq_event_actor_no_update BEFORE UPDATE ON strm_quarantine_event_actor
 BEGIN SELECT RAISE(ABORT,'immutable local quarantine actor'); END;
CREATE TRIGGER IF NOT EXISTS strmq_event_actor_no_delete BEFORE DELETE ON strm_quarantine_event_actor
 BEGIN SELECT RAISE(ABORT,'immutable local quarantine actor'); END;
CREATE TRIGGER IF NOT EXISTS strmq_creation_actor_no_update BEFORE UPDATE OF actor,principal ON strm_quarantine
 BEGIN SELECT RAISE(ABORT,'immutable local quarantine origin'); END;
CREATE TRIGGER IF NOT EXISTS strmq_event_actor_no_replace BEFORE INSERT ON strm_quarantine_event_actor
 WHEN EXISTS(SELECT 1 FROM strm_quarantine_event_actor WHERE seq=NEW.seq)
 BEGIN SELECT RAISE(ABORT,'immutable local quarantine actor'); END;
