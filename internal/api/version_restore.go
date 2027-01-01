package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"net/http"
	"path/filepath"
	"syscall"
	"time"

	"automedia/internal/adapter/strm"
	"automedia/internal/settings"
)

type versionOperation struct {
	ID, Actor, Owner, Principal, Digest, State, Raw, Observation, StageRaw, Ticket string
	Expiry                                                                         int64
	Manifest                                                                       versionManifest
	Stage                                                                          strm.Fingerprint
}

const versionTTL = 5 * time.Minute

func (s *Server) versionReadable(r *http.Request) bool {
	return s.v6 != nil && !s.v6.authDisabled && s.store != nil && s.store.Core != nil && consoleOwner(r) == consoleOwnerID
}
func (s *Server) registerVersionRestoreRoutes() {
	base := "/api/v1/recycle-entries/{key}"
	for route, h := range map[string]http.HandlerFunc{
		"POST " + base + "/version-preview": s.versionPreview, "POST " + base + "/version-restore": s.versionConfirm,
		"GET " + base + "/version-operations/{operation_id}":                 s.versionReceipt,
		"POST " + base + "/version-operations/{operation_id}/reconcile":      s.versionReconcile,
		"POST " + base + "/version-operations/{operation_id}/cancel":         s.versionCancel,
		"POST " + base + "/version-operations/{operation_id}/action-preview": s.versionActionPreview,
	} {
		s.mux.HandleFunc(route, s.withV6Auth(h))
	}
}
func (s *Server) versionLoad(ctx context.Context, q grantQuery, owner, id, old string) (v versionOperation, e error) {
	v.ID = id
	if owner != consoleOwnerID {
		return v, sql.ErrNoRows
	}
	e = q.QueryRowContext(ctx, `SELECT actor,owner_id,principal,digest,state,manifest,observation_json,stage_json,expiry FROM asset_restore_operation
 WHERE id=? AND owner_id=? AND old_asset=?`, id, owner, old).
		Scan(&v.Actor, &v.Owner, &v.Principal, &v.Digest, &v.State, &v.Raw, &v.Observation, &v.StageRaw, &v.Expiry)
	if e != nil {
		return
	}
	if digestString(v.Raw) != v.Digest || json.Unmarshal([]byte(v.Raw), &v.Manifest) != nil || v.Manifest.Old.ID != old {
		return v, errVersionRestore
	}
	if v.StageRaw != "" && json.Unmarshal([]byte(v.StageRaw), &v.Stage) != nil {
		return v, errVersionRestore
	}
	return
}
func versionPublic(v versionOperation) map[string]any {
	m := v.Manifest
	state := v.State
	if state == "executing" {
		state = "review"
	}
	return map[string]any{"id": v.ID, "digest": v.Digest, "state": state, "expiresAt": time.Unix(v.Expiry, 0).UTC().Format(time.RFC3339),
		"oldAssetId": m.Old.ID, "currentAssetId": m.Current.ID, "title": m.Old.Title, "season": m.Old.Season, "episode": m.Old.Episode,
		"oldPath": m.Old.RemotePath, "currentPath": m.Current.RemotePath, "assetPath": m.Path, "relation": "user_selected_verified_version", "cloudMoved": false}
}
func (s *Server) versionReply(w http.ResponseWriter, r *http.Request, v versionOperation) {
	out := versionPublic(v)
	if v.State == "restored" {
		var old, former, receiptDigest, paused, finalRaw, path, oldDigest, formerDigest, backup string
		e := s.store.Core.ReadDB().QueryRowContext(r.Context(), "SELECT old_asset,former_asset,evidence_digest,paused_rules,final_observation_json,path,old_digest,former_digest,protected_backup FROM asset_restore_receipt WHERE op=?", v.ID).Scan(&old, &former, &receiptDigest, &paused, &finalRaw, &path, &oldDigest, &formerDigest, &backup)
		if e != nil || old != v.Manifest.Old.ID || former != v.Manifest.Current.ID || path != v.Manifest.Path || oldDigest != v.Manifest.OldDigest || formerDigest != v.Manifest.CurrentStamp.SHA || backup != strm.HeldDirectory+"/restore-"+v.ID {
			grantError(w, errVersionRestore)
			return
		}
		var fact versionRemoteObservation
		if json.Unmarshal([]byte(finalRaw), &fact) != nil || grantDigest([]any{v.Digest, v.Stage, fact}) != receiptDigest {
			grantError(w, errVersionRestore)
			return
		}
		var current bool
		if e = s.store.Core.ReadDB().QueryRowContext(r.Context(), "SELECT EXISTS(SELECT 1 FROM media_asset WHERE id=? AND status='active')", old).Scan(&current); e != nil {
			grantError(w, e)
			return
		}
		var rules []string
		if json.Unmarshal([]byte(paused), &rules) != nil {
			grantError(w, errVersionRestore)
			return
		}
		out["result"] = map[string]any{"activeAssetId": old, "isCurrent": current, "preservedAssetId": former, "protectedBackup": true, "pausedRules": rules, "receiptDigest": receiptDigest}
	}
	status := 200
	if v.State == "review" || v.State == "executing" {
		status = 202
	}
	WriteJSON(w, status, out)
}
func (s *Server) versionPreview(w http.ResponseWriter, r *http.Request) {
	if !s.qAllowed(r) || !s.grantReady() {
		grantError(w, errGrantNotReady)
		return
	}
	var req struct {
		CurrentAssetID string `json:"currentAssetId"`
		Version        int    `json:"version"`
		GrantVersion   int    `json:"grantVersion"`
	}
	if !qStrict(w, r, &req) {
		return
	}
	if req.Version <= 0 || req.GrantVersion < 2 || req.CurrentAssetID == "" {
		grantError(w, errVersionRestore)
		return
	}
	ctx := r.Context()
	m, e := s.versionPreviewManifest(ctx, r.PathValue("key"), req.CurrentAssetID, req.Version, req.GrantVersion)
	if e != nil {
		grantError(w, e)
		return
	}
	raw, _ := json.Marshal(m)
	v := versionOperation{ID: randomHex(16), Actor: consolePrincipal(r).Username, Owner: consoleOwner(r), Principal: configOwner(r), Digest: digestString(string(raw)), State: "preview", Raw: string(raw), Expiry: time.Now().Add(versionTTL).Unix(), Manifest: m}
	e = s.store.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		if !consoleOwnerCurrent(c, tx) {
			return errVersionRestore
		}
		if e := s.versionManifestMatches(c, tx, m); e != nil {
			return e
		}
		var ver int
		var state string
		if e := tx.QueryRowContext(c, "SELECT version,state FROM asset_authority WHERE asset_id=?", m.Current.ID).Scan(&ver, &state); e != nil || ver != m.GrantVersion || state != "granted" {
			return errVersionRestore
		}
		var n int
		if _, e := tx.ExecContext(c, "DELETE FROM asset_restore_operation WHERE state='preview' AND expiry<?", time.Now().Unix()); e != nil {
			return e
		}
		if e := tx.QueryRowContext(c, "SELECT count(*) FROM asset_restore_operation WHERE state='preview'").Scan(&n); e != nil || n >= 128 {
			return errVersionBusy
		}
		_, e := tx.ExecContext(c, `INSERT INTO asset_restore_operation(id,actor,owner_id,principal,root,path,old_asset,current_asset,manifest,digest,state,expiry,updated)
  VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)`, v.ID, v.Actor, v.Owner, v.Principal, m.Root, m.Path, m.Old.ID, m.Current.ID, v.Raw, v.Digest, v.State, v.Expiry, time.Now().Unix())
		return e
	})
	if e != nil {
		grantError(w, e)
		return
	}
	WriteJSON(w, 200, versionPublic(v))
}

type versionCommand struct {
	OperationID string `json:"operationId"`
	Digest      string `json:"digest"`
	Confirm     bool   `json:"confirm"`
	Ticket      string `json:"ticket,omitempty"`
}

func (s *Server) versionRequest(w http.ResponseWriter, r *http.Request, requireConfirm bool) (versionOperation, bool) {
	var req versionCommand
	if !s.versionReadable(r) {
		grantError(w, errGrantNotReady)
		return versionOperation{}, false
	}
	if !qStrict(w, r, &req) {
		return versionOperation{}, false
	}
	id := r.PathValue("operation_id")
	if id == "" {
		id = req.OperationID
	}
	if id == "" || (req.OperationID != "" && req.OperationID != id) || (requireConfirm && !req.Confirm) {
		grantError(w, errVersionRestore)
		return versionOperation{}, false
	}
	v, e := s.versionLoad(r.Context(), s.store.Core.ReadDB(), consoleOwner(r), id, r.PathValue("key"))
	v.Ticket = req.Ticket
	if e != nil || req.Digest != v.Digest {
		grantError(w, errVersionRestore)
		return v, false
	}
	return v, true
}
func (s *Server) versionReceipt(w http.ResponseWriter, r *http.Request) {
	if !s.versionReadable(r) {
		grantError(w, errGrantNotReady)
		return
	}
	v, e := s.versionLoad(r.Context(), s.store.Core.ReadDB(), consoleOwner(r), r.PathValue("operation_id"), r.PathValue("key"))
	if e != nil {
		grantError(w, e)
		return
	}
	s.versionReply(w, r, v)
}
func (s *Server) versionCancel(w http.ResponseWriter, r *http.Request) {
	v, ok := s.versionRequest(w, r, false)
	if !ok {
		return
	}
	if v.State == "cancelled" {
		s.versionReply(w, r, v)
		return
	}
	if v.State != "preview" {
		grantError(w, errVersionRestore)
		return
	}
	e := s.store.Core.Write(r.Context(), func(c context.Context, tx *sql.Tx) error {
		if e := consumeVersionTicket(c, tx, v, r, "cancel"); e != nil {
			return e
		}
		x, e := tx.ExecContext(c, "UPDATE asset_restore_operation SET state='cancelled',updated=? WHERE id=? AND state='preview'", time.Now().Unix(), v.ID)
		return qCAS(e, x)
	})
	if e != nil {
		grantError(w, e)
		return
	}
	v.State = "cancelled"
	s.versionReply(w, r, v)
}
func (s *Server) versionOpen(ctx context.Context, m versionManifest) (*strm.QuarantineFS, error) {
	if _, e := s.versionRoot(ctx, m); e != nil {
		return nil, e
	}
	rel, e := filepath.Rel(m.Root, m.Path)
	if e != nil {
		return nil, e
	}
	f, e := strm.OpenQuarantine(m.Root, rel)
	if errors.Is(e, syscall.EWOULDBLOCK) || errors.Is(e, syscall.EAGAIN) {
		return nil, errVersionBusy
	}
	if e != nil {
		return nil, strm.ErrNotPrivate
	}
	return f, nil
}
func (s *Server) versionMark(ctx context.Context, id, state string) error {
	return s.store.Core.Write(context.WithoutCancel(ctx), func(c context.Context, tx *sql.Tx) error {
		x, e := tx.ExecContext(c, "UPDATE asset_restore_operation SET state=?,updated=? WHERE id=? AND state IN('executing','review')", state, time.Now().Unix(), id)
		return qCAS(e, x)
	})
}
func (s *Server) versionPreflight(ctx context.Context, q versionQuery, m versionManifest, f *strm.QuarantineFS, key string) ([]byte, error) {
	if !s.grantReady() {
		return nil, errGrantNotReady
	}
	if e := s.versionManifestMatches(ctx, q, m); e != nil {
		return nil, e
	}
	g, e := s.checkAssetAuthorityForRestore(ctx, q, m.Current.ID, m.GrantVersion)
	if e != nil || grantDigest(g) != grantDigest(m.Grant) {
		return nil, errVersionRestore
	}
	if _, e = s.versionRoot(ctx, m); e != nil {
		return nil, e
	}
	if e = s.versionAliases(ctx, q, m); e != nil {
		return nil, e
	}
	if f.VersionState(key, m.CurrentStamp, strm.Fingerprint{}) != "initial" {
		return nil, errVersionRestore
	}
	old, e := s.readVersionAsset(ctx, q, m.Old.ID)
	if e != nil {
		return nil, e
	}
	return s.versionOldBytes(old)
}
func (s *Server) versionConfirm(w http.ResponseWriter, r *http.Request) {
	if !s.qAllowed(r) {
		grantError(w, errGrantNotReady)
		return
	}
	v, ok := s.versionRequest(w, r, true)
	if !ok {
		return
	}
	if v.State != "preview" {
		s.versionReply(w, r, v)
		return
	} // exact replays only; never rerun unknown
	if v.Expiry <= time.Now().Unix() || v.Principal != configOwner(r) {
		grantError(w, errVersionRestore)
		return
	}
	ctx := r.Context()
	m := v.Manifest
	f, e := s.versionOpen(ctx, m)
	if e != nil {
		if current, err := s.versionLoad(ctx, s.store.Core.ReadDB(), v.Owner, v.ID, m.Old.ID); err == nil && current.State != "preview" {
			s.versionReply(w, r, current)
			return
		}
		grantError(w, e)
		return
	}
	defer f.Close()
	// A root-wide unresolved operation blocks external reads too.
	var busy bool
	q := s.store.Core.ReadDB()
	if e = q.QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM asset_restore_operation WHERE root=? AND state IN('executing','review')) OR EXISTS(SELECT 1 FROM strm_quarantine WHERE root=? AND state IN('moving','restoring','review'))`, m.Root, m.Root).Scan(&busy); e != nil || busy {
		grantError(w, errVersionBusy)
		return
	}
	raw, e := s.versionPreflight(ctx, q, m, f, v.ID)
	if e != nil {
		grantError(w, e)
		return
	}
	if e = s.versionInFlight(ctx, m.Old.EpisodeID); e != nil {
		grantError(w, e)
		return
	}
	// Reserve and consume the exact confirmation before any remote read.
	// A risk/transient outcome leaves a terminal not-executed receipt and
	// requires a new explicit preview; repeated clicks never query again.
	e = s.store.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		if !consoleOwnerCurrent(c, tx) {
			return errVersionRestore
		}
		if _, e := s.versionPreflight(c, tx, m, f, v.ID); e != nil {
			return e
		}
		res, e := tx.ExecContext(c, `UPDATE asset_restore_operation SET state='executing',updated=?
       WHERE id=? AND state='preview' AND expiry>? AND principal=? AND digest=?
       AND NOT EXISTS(SELECT 1 FROM asset_restore_operation other WHERE other.id<>? AND other.root=? AND other.state IN('executing','review'))
       AND NOT EXISTS(SELECT 1 FROM strm_quarantine WHERE root=? AND state IN('moving','restoring','review'))`,
			time.Now().Unix(), v.ID, time.Now().Unix(), v.Principal, v.Digest, v.ID, m.Root, m.Root)
		return qCAS(e, res)
	})
	if e != nil {
		grantError(w, e)
		return
	}
	v.State = "executing"
	stopBeforeExchange := func(reason error) {
		if mark := s.versionMark(ctx, v.ID, "not_executed"); mark != nil {
			grantError(w, mark)
			return
		}
		grantError(w, reason)
	}
	obs, e := s.versionObserve(ctx, m)
	if e != nil {
		stopBeforeExchange(e)
		return
	}
	if e = s.versionManifestMatches(ctx, q, m); e != nil {
		stopBeforeExchange(e)
		return
	}
	if _, e = s.versionRoot(ctx, m); e != nil {
		stopBeforeExchange(e)
		return
	}
	if f.VersionState(v.ID, m.CurrentStamp, strm.Fingerprint{}) != "initial" {
		stopBeforeExchange(errVersionRestore)
		return
	}
	if e = s.versionAliases(ctx, q, m); e != nil {
		stopBeforeExchange(e)
		return
	}
	ob, _ := json.Marshal(obs)
	e = s.store.Core.Write(context.WithoutCancel(ctx), func(c context.Context, tx *sql.Tx) error {
		x, e := tx.ExecContext(c, "UPDATE asset_restore_operation SET observation_json=?,updated=? WHERE id=? AND state='executing' AND observation_json=''", string(ob), time.Now().Unix(), v.ID)
		return qCAS(e, x)
	})
	if e != nil {
		stopBeforeExchange(e)
		return
	}
	v.Observation = string(ob)
	// No further cloud calls or automatic retries. Preserve any incomplete
	// stage and freeze the root if the operation's local outcome is unknown.
	stage, e := f.StageVersion(v.ID, m.CurrentStamp, raw)
	if e == nil && stage.SHA == m.OldDigest && stage.File != m.CurrentStamp.File {
		stageRaw, _ := json.Marshal(stage)
		e = s.store.Core.Write(context.WithoutCancel(ctx), func(c context.Context, tx *sql.Tx) error {
			x, e := tx.ExecContext(c, "UPDATE asset_restore_operation SET stage_json=?,updated=? WHERE id=? AND state='executing' AND stage_json=''", string(stageRaw), time.Now().Unix(), v.ID)
			return qCAS(e, x)
		})
		if e == nil {
			v.Stage = stage
			v.StageRaw = string(stageRaw)
			e = f.ExchangeVersion(v.ID, m.CurrentStamp, stage)
		}
		if e == nil {
			e = s.versionFinish(ctx, v, f, obs)
		}
		if e == nil {
			v.State = "restored"
			s.versionReply(w, r, v)
			return
		}
	}
	_ = s.versionMark(ctx, v.ID, "review")
	v.State = "review"
	s.versionReply(w, r, v)
}
func (s *Server) versionFinish(ctx context.Context, v versionOperation, f *strm.QuarantineFS, obs versionRemoteObservation) error {
	m := v.Manifest
	if obs.OldID != m.Old.RemoteID || obs.CurrentID != m.Current.RemoteID || obs.OldParent == "" || obs.CurrentParent == "" || time.Since(time.Unix(obs.SeenAt, 0)) < 0 || time.Since(time.Unix(obs.SeenAt, 0)) > versionTTL || v.Stage.SHA != m.OldDigest || f.VersionState(v.ID, m.CurrentStamp, v.Stage) != "switched" {
		return errVersionRestore
	}
	if _, e := s.versionRoot(context.WithoutCancel(ctx), m); e != nil {
		return e
	}
	return s.store.Core.Write(context.WithoutCancel(ctx), func(c context.Context, tx *sql.Tx) error {
		if e := s.versionManifestMatches(c, tx, m); e != nil {
			return e
		}
		var subject, digest string
		e := tx.QueryRowContext(c, `SELECT a.subject_json,a.evidence_digest FROM asset_authority a JOIN asset_authority_event b ON b.asset_id=a.asset_id AND b.version=a.version AND b.evidence_digest=a.evidence_digest AND b.subject_json=a.subject_json AND b.verb='grant' AND b.owner_id='console/singleton/1' WHERE a.asset_id=? AND a.version=? AND a.state='granted' AND a.scope='restore_only'`, m.Current.ID, m.GrantVersion).Scan(&subject, &digest)
		if e != nil || digestString(subject) != digest || digest != grantDigest(m.Grant) {
			return errVersionRestore
		}
		if _, e := s.versionRoot(c, m); e != nil {
			return e
		}
		if !s.grantReady() || s.assetGrant.account != m.Grant.AccountBinding || f.VersionState(v.ID, m.CurrentStamp, v.Stage) != "switched" {
			return errVersionRestore
		}
		rules, _, e := s.versionRuleSet(c, tx, m.Old)
		if e != nil {
			return e
		}
		now := time.Now().UTC().Format(time.RFC3339Nano)
		// State release and changes are one SQLite transaction; fences remain
		// visible if anything rolls back. Filesystem exchange has its own journal.
		x, e := tx.ExecContext(c, "UPDATE asset_restore_operation SET state='restored',updated=? WHERE id=? AND state IN('executing','review') AND stage_json=?", time.Now().Unix(), v.ID, v.StageRaw)
		if e = qCAS(e, x); e != nil {
			return e
		}
		x, e = tx.ExecContext(c, "UPDATE media_asset SET status='replaced',updated_at=? WHERE id=? AND status='active'", now, m.Current.ID)
		if e = qCAS(e, x); e != nil {
			return e
		}
		x, e = tx.ExecContext(c, "UPDATE media_asset SET status='active',updated_at=? WHERE id=? AND status='replaced'", now, m.Old.ID)
		if e = qCAS(e, x); e != nil {
			return e
		}
		// Grant evidence refers to the previous active identity. Neither old
		// authority follows the new active version automatically. Record an
		// immutable revocation caused by this exact confirmed switch.
		for _, id := range []string{m.Old.ID, m.Current.ID} {
			if e := revokeSwitchedGrant(c, tx, v, id, obs.VerifiedBy, now); e != nil {
				return e
			}
		}
		// Former current version becomes a new protected restore choice. No fake
		// transfer or delivery receipt is inserted or altered.
		var prev string
		if e = tx.QueryRowContext(c, "SELECT COALESCE((SELECT value_json FROM app_config WHERE section='recycle_state' AND key=?),'')", m.Current.ID).Scan(&prev); e != nil {
			return e
		}
		_, ver := recycleState("replaced", prev)
		if ver < 1 {
			ver = 1
		}
		meta, _ := json.Marshal(persistedRecycleMeta{State: "protected", Version: ver + 1, UpdatedAt: now})
		if _, e = tx.ExecContext(c, `INSERT INTO app_config(section,key,value_json,updated_at) VALUES('recycle_state',?,?,?) ON CONFLICT(section,key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at`, m.Current.ID, string(meta), now); e != nil {
			return e
		}
		paused := []string{}
		for _, r := range rules {
			var rule persistedUpgradeRule
			if json.Unmarshal([]byte(r.Raw), &rule) != nil {
				return errVersionRestore
			}
			if rule.Enabled == 0 {
				continue
			}
			rule.Enabled = 0
			rule.Version++
			rule.UpdatedAt = now
			rr, _ := json.Marshal(rule)
			x, e = tx.ExecContext(c, "UPDATE app_config SET value_json=?,updated_at=? WHERE section='upgrade_rules' AND key=? AND value_json=?", string(rr), now, r.ID, r.Raw)
			if e = qCAS(e, x); e != nil {
				return e
			}
			paused = append(paused, r.ID)
		}
		if _, e = tx.ExecContext(c, "UPDATE subscription SET auto_upgrade=0,updated_at=? WHERE work_id=? AND (season_number IS NULL OR season_number=?) AND auto_upgrade<>0", now, m.Old.WorkID, m.Old.Season); e != nil {
			return e
		}
		pausedRaw, _ := json.Marshal(paused)
		proof := grantDigest([]any{v.Digest, v.Stage, obs})
		finalObs, _ := json.Marshal(obs)
		_, e = tx.ExecContext(c, `INSERT INTO asset_restore_receipt(op,old_asset,former_asset,work_id,episode_id,path,old_digest,former_digest,evidence_digest,protected_backup,paused_rules,final_observation_json,created_at,relation)
   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?, 'user_selected_verified_version')`, v.ID, m.Old.ID, m.Current.ID, m.Old.WorkID, m.Old.EpisodeID, m.Path, m.OldDigest, m.CurrentStamp.SHA, proof, strm.HeldDirectory+"/restore-"+v.ID, string(pausedRaw), string(finalObs), now)
		if e != nil {
			return e
		}
		// Never let a pre-exchange scan claim fresh file inventory after the change.
		_, e = tx.ExecContext(c, `INSERT INTO inventory_scan(id,root_id,root_path,binding,started_at,completed_at,status,reason,directory_id,files,present,missing,issues_json)
   VALUES(?,?,?,?,?,?,'invalidated','version restored; rescan required',?,0,0,0,'[]')`, "restore_"+v.ID, m.RootID, m.Root, m.RootBinding, now, now, m.CurrentStamp.Root)
		return e
	})
}
func (s *Server) versionReconcile(w http.ResponseWriter, r *http.Request) {
	v, ok := s.versionRequest(w, r, true)
	if !ok {
		return
	}
	if !consoleOwnerCurrent(r.Context(), s.store.Core.ReadDB()) {
		grantError(w, errVersionRestore)
		return
	}
	if v.State != "review" && v.State != "executing" {
		s.versionReply(w, r, v)
		return
	}
	ctx := r.Context()
	m := v.Manifest
	f, e := s.versionOpen(ctx, m)
	if e != nil {
		grantError(w, e)
		return
	}
	defer f.Close()
	if e = s.store.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error { return consumeVersionTicket(c, tx, v, r, "reconcile") }); e != nil {
		grantError(w, e)
		return
	}
	state := f.VersionState(v.ID, m.CurrentStamp, v.Stage)
	if e = f.SyncDirs(); e != nil {
		grantError(w, e)
		return
	}
	if state != f.VersionState(v.ID, m.CurrentStamp, v.Stage) {
		grantError(w, errVersionRestore)
		return
	}
	switch state {
	case "initial", "staged", "uncommitted_stage":
		if e = s.versionMark(ctx, v.ID, "not_executed"); e != nil {
			grantError(w, e)
			return
		}
		v.State = "not_executed"
	case "switched":
		if e = s.versionManifestMatches(ctx, s.store.Core.ReadDB(), m); e != nil {
			grantError(w, e)
			return
		}
		obs, e := s.versionObserve(ctx, m)
		if e != nil {
			grantError(w, e)
			return
		}
		if e = s.versionFinish(ctx, v, f, obs); e != nil {
			grantError(w, e)
			return
		}
		v.State = "restored"
	default:
		grantError(w, errVersionRestore)
		return
	}
	s.versionReply(w, r, v)
}

// Existing cold configuration tools deliberately reject all app_config
// triggers. Fence the live application writers in their existing core write
// transaction instead, leaving the offline schema guard intact.
func rejectPendingVersionRestore(ctx context.Context, tx *sql.Tx) error {
	e := settings.CheckVersionRestoreIdleTx(ctx, tx)
	if errors.Is(e, settings.ErrConflict) {
		return errVersionBusy
	}
	return e
}

func revokeSwitchedGrant(ctx context.Context, tx *sql.Tx, v versionOperation, id, verifiedBy, now string) error {
	version, state, digest, subject, _, e := grantVersion(ctx, tx, id)
	if e != nil {
		return e
	}
	if state != "granted" {
		return nil
	}
	res, e := tx.ExecContext(ctx, "UPDATE asset_authority SET version=?,state='revoked',updated_at=? WHERE asset_id=? AND version=? AND state='granted'", version+1, now, id, version)
	if e = qCAS(e, res); e != nil {
		return e
	}
	if verifiedBy == "" {
		verifiedBy = v.Actor
	}
	why := grantDigest([]any{"invalidated_by_confirmed_version_switch", v.ID, v.Digest, id, version})
	// Prefix marks a consequence of a version switch, rather than a fictitious
	// stand-alone user revoke command. Original grant and its evidence survive.
	actor := "version_restore:" + verifiedBy
	op := "restore_" + v.ID + "_" + digestString(id)[:12]
	_, e = tx.ExecContext(ctx, `INSERT INTO asset_authority_event(actor,owner_id,operation_id,asset_id,verb,request_digest,version,state,scope,evidence_digest,subject_json,created_at)
   VALUES(?,?,?,?,'revoke',?,?,'revoked','restore_only',?,?,?)`, actor, v.Owner, op, id, why, version+1, digest, subject, now)
	return e
}
