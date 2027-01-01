-- Preferences/legacy recycle flags are not version edges. An explicit
-- operator-selected version has its own evidence-bound plan and receipt.
CREATE TABLE IF NOT EXISTS asset_restore_operation (
 id TEXT PRIMARY KEY, actor TEXT NOT NULL, principal TEXT NOT NULL,
 root TEXT NOT NULL, path TEXT NOT NULL, old_asset TEXT NOT NULL, current_asset TEXT NOT NULL,
 manifest TEXT NOT NULL CHECK(json_valid(manifest)), digest TEXT NOT NULL CHECK(length(digest)=64),
 state TEXT NOT NULL CHECK(state IN('preview','executing','review','restored','not_executed','cancelled')),
 stage_json TEXT NOT NULL DEFAULT '', observation_json TEXT NOT NULL DEFAULT '', expiry INTEGER NOT NULL, updated INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS asset_restore_actor_history ON asset_restore_operation(actor,updated DESC);
CREATE UNIQUE INDEX IF NOT EXISTS asset_restore_pending_root ON asset_restore_operation(root)
 WHERE state IN('executing','review');
CREATE TABLE IF NOT EXISTS asset_restore_receipt (
 op TEXT PRIMARY KEY REFERENCES asset_restore_operation(id),
 old_asset TEXT NOT NULL, former_asset TEXT NOT NULL, work_id TEXT NOT NULL, episode_id TEXT NOT NULL,
 path TEXT NOT NULL, old_digest TEXT NOT NULL, former_digest TEXT NOT NULL,
 evidence_digest TEXT NOT NULL, protected_backup TEXT NOT NULL,
 paused_rules TEXT NOT NULL CHECK(json_valid(paused_rules)), final_observation_json TEXT NOT NULL CHECK(json_valid(final_observation_json)), created_at TEXT NOT NULL,
 relation TEXT NOT NULL CHECK(relation='user_selected_verified_version')
);
CREATE TRIGGER IF NOT EXISTS asset_restore_receipt_no_update BEFORE UPDATE ON asset_restore_receipt
 BEGIN SELECT RAISE(ABORT,'restore receipt immutable'); END;
CREATE TRIGGER IF NOT EXISTS asset_restore_receipt_no_delete BEFORE DELETE ON asset_restore_receipt
 BEGIN SELECT RAISE(ABORT,'restore receipt immutable'); END;
CREATE TRIGGER IF NOT EXISTS asset_restore_receipt_no_replace BEFORE INSERT ON asset_restore_receipt
 WHEN EXISTS(SELECT 1 FROM asset_restore_receipt WHERE op=NEW.op)
 BEGIN SELECT RAISE(ABORT,'restore receipt exists'); END;
-- Prevent new core registrations for the reserved path. Exact state changes
-- for this pair are made by the final transaction, after a verified swap.
CREATE TRIGGER IF NOT EXISTS restore_no_register_pending BEFORE INSERT ON media_asset
 WHEN EXISTS(SELECT 1 FROM asset_restore_operation WHERE state IN('executing','review') AND (lower(path)=lower(NEW.strm_path) OR instr(NEW.strm_path,'/./') OR instr(NEW.strm_path,'/../') OR instr(NEW.strm_path,'//')))
 BEGIN SELECT RAISE(ABORT,'version restore in progress'); END;
CREATE TRIGGER IF NOT EXISTS restore_no_delivery_pending BEFORE INSERT ON asset_delivery_receipt
 WHEN EXISTS(SELECT 1 FROM asset_restore_operation WHERE state IN('executing','review') AND (lower(path)=lower(NEW.strm_path) OR instr(NEW.strm_path,'/./') OR instr(NEW.strm_path,'/../') OR instr(NEW.strm_path,'//')))
 BEGIN SELECT RAISE(ABORT,'version restore in progress'); END;

CREATE TRIGGER IF NOT EXISTS restore_no_asset_edit_pending BEFORE UPDATE ON media_asset
 WHEN EXISTS(SELECT 1 FROM asset_restore_operation WHERE state IN('executing','review') AND (OLD.id=old_asset OR OLD.id=current_asset OR lower(path)=lower(NEW.strm_path)))
 BEGIN SELECT RAISE(ABORT,'version restore in progress'); END;
CREATE TRIGGER IF NOT EXISTS restore_no_asset_delete_pending BEFORE DELETE ON media_asset
 WHEN EXISTS(SELECT 1 FROM asset_restore_operation WHERE state IN('executing','review') AND (OLD.id=old_asset OR OLD.id=current_asset))
 BEGIN SELECT RAISE(ABORT,'version restore in progress'); END;
CREATE TRIGGER IF NOT EXISTS restore_no_sub_edit_pending BEFORE UPDATE OF auto_upgrade,work_id,season_number ON subscription
 WHEN EXISTS(SELECT 1 FROM asset_restore_operation o JOIN media_asset a ON a.id=o.old_asset WHERE o.state IN('executing','review') AND a.work_id=OLD.work_id)
 BEGIN SELECT RAISE(ABORT,'version restore in progress'); END;
CREATE TRIGGER IF NOT EXISTS restore_no_sub_insert_pending BEFORE INSERT ON subscription
 WHEN EXISTS(SELECT 1 FROM asset_restore_operation o JOIN media_asset a ON a.id=o.old_asset WHERE o.state IN('executing','review') AND a.work_id=NEW.work_id)
 BEGIN SELECT RAISE(ABORT,'version restore in progress'); END;
CREATE TRIGGER IF NOT EXISTS restore_no_sub_delete_pending BEFORE DELETE ON subscription
 WHEN EXISTS(SELECT 1 FROM asset_restore_operation o JOIN media_asset a ON a.id=o.old_asset WHERE o.state IN('executing','review') AND a.work_id=OLD.work_id)
 BEGIN SELECT RAISE(ABORT,'version restore in progress'); END;

CREATE TRIGGER IF NOT EXISTS restore_no_grant_update_pending BEFORE UPDATE ON asset_authority
 WHEN EXISTS(SELECT 1 FROM asset_restore_operation WHERE state IN('executing','review') AND OLD.asset_id IN(old_asset,current_asset))
 BEGIN SELECT RAISE(ABORT,'version restore in progress'); END;
CREATE TRIGGER IF NOT EXISTS restore_no_grant_delete_pending BEFORE DELETE ON asset_authority
 WHEN EXISTS(SELECT 1 FROM asset_restore_operation WHERE state IN('executing','review') AND OLD.asset_id IN(old_asset,current_asset))
 BEGIN SELECT RAISE(ABORT,'version restore in progress'); END;

CREATE TABLE IF NOT EXISTS asset_restore_event(
 seq INTEGER PRIMARY KEY, op TEXT NOT NULL REFERENCES asset_restore_operation(id), state TEXT NOT NULL, at INTEGER NOT NULL
);
CREATE TRIGGER IF NOT EXISTS asset_restore_record AFTER UPDATE OF state ON asset_restore_operation
 WHEN NEW.state<>OLD.state BEGIN INSERT INTO asset_restore_event(op,state,at) VALUES(NEW.id,NEW.state,NEW.updated); END;
CREATE TRIGGER IF NOT EXISTS asset_restore_event_no_update BEFORE UPDATE ON asset_restore_event
 BEGIN SELECT RAISE(ABORT,'restore event immutable'); END;
CREATE TRIGGER IF NOT EXISTS asset_restore_event_no_delete BEFORE DELETE ON asset_restore_event
 BEGIN SELECT RAISE(ABORT,'restore event immutable'); END;
CREATE TRIGGER IF NOT EXISTS asset_restore_manifest_no_update BEFORE UPDATE OF actor,principal,root,path,old_asset,current_asset,manifest,digest,expiry ON asset_restore_operation
 BEGIN SELECT RAISE(ABORT,'restore manifest immutable'); END;
CREATE TRIGGER IF NOT EXISTS asset_restore_no_remove_admitted BEFORE DELETE ON asset_restore_operation
 WHEN OLD.state<>'preview' BEGIN SELECT RAISE(ABORT,'restore history retained'); END;
CREATE TABLE IF NOT EXISTS asset_restore_action_ticket(
 id TEXT PRIMARY KEY, op TEXT NOT NULL REFERENCES asset_restore_operation(id),
 owner_id TEXT NOT NULL, actor TEXT NOT NULL, principal TEXT NOT NULL,
 action TEXT NOT NULL CHECK(action IN('cancel','reconcile')), expected_state TEXT NOT NULL,
 digest TEXT NOT NULL CHECK(length(digest)=64), expiry INTEGER NOT NULL, consumed_at INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS asset_restore_action_expiry ON asset_restore_action_ticket(op,expiry);
CREATE TRIGGER IF NOT EXISTS asset_restore_action_fixed BEFORE UPDATE OF op,owner_id,actor,principal,action,expected_state,digest,expiry ON asset_restore_action_ticket
 BEGIN SELECT RAISE(ABORT,'immutable version action ticket'); END;
CREATE TRIGGER IF NOT EXISTS asset_restore_action_no_delete_used BEFORE DELETE ON asset_restore_action_ticket
 WHEN OLD.consumed_at<>0 BEGIN SELECT RAISE(ABORT,'version action audit retained'); END;
