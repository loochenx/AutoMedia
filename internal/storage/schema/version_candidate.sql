-- A new operator-selected, individually observed cloud file is not an old
-- transfer or delivery receipt. Its signed pointer digest describes the
-- authorized potential local representation, not a past write.
CREATE TABLE IF NOT EXISTS version_candidate (
 asset_id TEXT PRIMARY KEY,
 op_id TEXT NOT NULL UNIQUE, owner_id TEXT NOT NULL, actor TEXT NOT NULL,
 work_id TEXT NOT NULL, episode_id TEXT NOT NULL, current_asset TEXT NOT NULL, grant_version INTEGER NOT NULL,
 provider TEXT NOT NULL, account_binding TEXT NOT NULL, remote_id TEXT NOT NULL, remote_path TEXT NOT NULL,
 parent_id TEXT NOT NULL, file_size INTEGER NOT NULL CHECK(file_size>0), pickcode_digest TEXT NOT NULL CHECK(length(pickcode_digest)=64),
 strm_path TEXT NOT NULL, strm_digest TEXT NOT NULL CHECK(length(strm_digest)=64),
 evidence_digest TEXT NOT NULL CHECK(length(evidence_digest)=64), observed_at INTEGER NOT NULL, created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS version_candidate_remote ON version_candidate(provider,account_binding,remote_id);
CREATE TRIGGER IF NOT EXISTS version_candidate_no_update BEFORE UPDATE ON version_candidate
 BEGIN SELECT RAISE(ABORT,'candidate observation immutable'); END;
CREATE TRIGGER IF NOT EXISTS version_candidate_no_delete BEFORE DELETE ON version_candidate
 BEGIN SELECT RAISE(ABORT,'candidate observation immutable'); END;
CREATE TRIGGER IF NOT EXISTS version_candidate_no_replace BEFORE INSERT ON version_candidate
 WHEN EXISTS(SELECT 1 FROM version_candidate WHERE asset_id=NEW.asset_id OR op_id=NEW.op_id OR (provider=NEW.provider AND account_binding=NEW.account_binding AND remote_id=NEW.remote_id))
 BEGIN SELECT RAISE(ABORT,'candidate observation already exists'); END;
CREATE TABLE IF NOT EXISTS version_candidate_plan (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, actor TEXT NOT NULL, principal TEXT NOT NULL,
 current_asset TEXT NOT NULL, remote_id TEXT NOT NULL, grant_version INTEGER NOT NULL,
 manifest TEXT NOT NULL CHECK(json_valid(manifest)), digest TEXT NOT NULL CHECK(length(digest)=64), pickcode TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN('preview','registered','cancelled')), expiry INTEGER NOT NULL, updated INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS version_candidate_plans ON version_candidate_plan(owner_id,current_asset,remote_id,expiry);
CREATE TRIGGER IF NOT EXISTS version_candidate_plan_fixed BEFORE UPDATE OF owner_id,actor,principal,current_asset,remote_id,grant_version,manifest,digest,pickcode,expiry ON version_candidate_plan
 BEGIN SELECT RAISE(ABORT,'candidate plan evidence immutable'); END;
CREATE TRIGGER IF NOT EXISTS version_candidate_plan_no_delete_registered BEFORE DELETE ON version_candidate_plan
 WHEN OLD.state='registered' BEGIN SELECT RAISE(ABORT,'candidate registration retained'); END;
CREATE TRIGGER IF NOT EXISTS version_candidate_no_quarantine_pending BEFORE INSERT ON version_candidate
 WHEN EXISTS(SELECT 1 FROM strm_quarantine WHERE state IN('moving','restoring','review') AND (lower(path)=lower(NEW.strm_path) OR instr(NEW.strm_path,'/./') OR instr(NEW.strm_path,'/../') OR instr(NEW.strm_path,'//')))
 BEGIN SELECT RAISE(ABORT,'local quarantine is committing'); END;
CREATE TRIGGER IF NOT EXISTS version_candidate_no_restore_pending BEFORE INSERT ON version_candidate
 WHEN EXISTS(SELECT 1 FROM asset_restore_operation WHERE state IN('executing','review') AND (lower(path)=lower(NEW.strm_path) OR instr(NEW.strm_path,'/./') OR instr(NEW.strm_path,'/../') OR instr(NEW.strm_path,'//')))
 BEGIN SELECT RAISE(ABORT,'version restore in progress'); END;
