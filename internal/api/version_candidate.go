package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"net/http"
	"path/filepath"
	"regexp"
	"sync"
	"time"

	"automedia/internal/adapter/strm"
)

type candidatePlan struct {
	ID, Owner, Actor, Principal, Raw, Digest, Pickcode, State string
	Expiry                                                    int64
	Manifest                                                  candidateManifest
}

var candidateFID = regexp.MustCompile("^[0-9]{1,24}$")
var candidatePreviewGate sync.Mutex

func (s *Server) registerVersionCandidateRoutes() {
	base := "/api/v1/upgrade-assets/{key}/version-candidates"
	s.mux.HandleFunc("POST "+base+"/preview", s.withV6Auth(s.candidatePreview))
	s.mux.HandleFunc("POST "+base+"/register", s.withV6Auth(s.candidateRegister))
	s.mux.HandleFunc("GET "+base+"/operations/{operation_id}", s.withV6Auth(s.candidateReceipt))
	s.mux.HandleFunc("POST "+base+"/operations/{operation_id}/cancel", s.withV6Auth(s.candidateCancel))
}
func (s *Server) candidateUnused(ctx context.Context, q grantQuery, fid, path string) error {
	var used bool
	e := q.QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM media_asset WHERE provider='pan115' AND (remote_id=? OR (?<>'' AND lower(remote_path)=lower(?))))
 OR EXISTS(SELECT 1 FROM asset_delivery_receipt WHERE provider='pan115' AND (remote_id=? OR (?<>'' AND lower(remote_path)=lower(?))))
 OR EXISTS(SELECT 1 FROM version_candidate WHERE provider='pan115' AND (remote_id=? OR (?<>'' AND lower(remote_path)=lower(?))))`,
		fid, path, path, fid, path, path, fid, path, path).Scan(&used)
	if e != nil {
		return e
	}
	if used {
		return errVersionRestore
	}
	return nil
}
func (s *Server) candidateIdle(ctx context.Context, q grantQuery, root string) error {
	var busy bool
	e := q.QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM asset_restore_operation WHERE root=? AND state IN('executing','review'))
 OR EXISTS(SELECT 1 FROM strm_quarantine WHERE root=? AND state IN('moving','restoring','review'))`, root, root).Scan(&busy)
	if e != nil {
		return e
	}
	if busy {
		return errVersionBusy
	}
	return nil
}
func (s *Server) candidateCurrent(ctx context.Context, q versionQuery, id string, ver int) (grantAsset, grantSubject, error) {
	cur, e := s.readVersionAsset(ctx, q, id)
	if e != nil {
		return cur, grantSubject{}, e
	}
	g, e := s.checkAssetAuthorityForRestore(ctx, q, id, ver)
	if e != nil {
		return cur, g, e
	}
	if e = s.candidateIdle(ctx, q, g.RootPath); e != nil {
		return cur, g, e
	}
	if e = s.versionInFlight(ctx, cur.EpisodeID); e != nil {
		return cur, g, e
	}
	return cur, g, nil
}
func (s *Server) candidateAsset(m candidateManifest, pc, id string) grantAsset {
	meta, _ := json.Marshal(map[string]string{"delivery_account_binding": m.Account, "pickcode": pc, "version_candidate_op": id})
	return grantAsset{ID: "candidate_" + id, WorkID: m.WorkID, EpisodeID: m.EpisodeID, Provider: m.Provider, RemoteID: m.RemoteID, RemotePath: m.RemotePath, LocalPath: m.LocalPath,
		Meta: string(meta), Status: "replaced", Kind: func() string {
			if m.Episode > 0 {
				return "tv"
			}
			return "movie"
		}(), TMDB: m.TMDB, Season: m.Season, Episode: m.Episode, Size: m.Size}
}
func (s *Server) candidatePlanLoad(ctx context.Context, q grantQuery, owner, current, id string) (p candidatePlan, e error) {
	if owner != consoleOwnerID {
		return p, sql.ErrNoRows
	}
	p.ID = id
	e = q.QueryRowContext(ctx, `SELECT owner_id,actor,principal,manifest,digest,pickcode,state,expiry FROM version_candidate_plan WHERE id=? AND owner_id=? AND current_asset=?`, id, owner, current).
		Scan(&p.Owner, &p.Actor, &p.Principal, &p.Raw, &p.Digest, &p.Pickcode, &p.State, &p.Expiry)
	if e != nil {
		return
	}
	if digestString(p.Raw) != p.Digest || json.Unmarshal([]byte(p.Raw), &p.Manifest) != nil || p.Manifest.CurrentID != current || digestString(p.Pickcode) != p.Manifest.PickcodeDigest {
		return p, errVersionRestore
	}
	return
}
func candidatePublic(p candidatePlan) map[string]any {
	m := p.Manifest
	return map[string]any{"id": p.ID, "digest": p.Digest, "state": p.State, "currentAssetId": m.CurrentID, "candidateAssetId": "candidate_" + p.ID, "remoteId": m.RemoteID, "remotePath": m.RemotePath,
		"size": m.Size, "season": m.Season, "episode": m.Episode, "grantVersion": m.GrantVersion, "expiresAt": time.Unix(p.Expiry, 0).UTC().Format(time.RFC3339), "evidenceSource": "operator_selected_file", "cloudMoved": false}
}
func (s *Server) candidateReply(w http.ResponseWriter, r *http.Request, p candidatePlan) {
	if p.State == "registered" {
		m := p.Manifest
		var valid bool
		e := s.store.Core.ReadDB().QueryRowContext(r.Context(), `SELECT EXISTS(SELECT 1 FROM version_candidate WHERE asset_id=? AND op_id=? AND owner_id=? AND work_id=? AND episode_id=? AND provider=? AND account_binding=? AND remote_id=? AND remote_path=? AND parent_id=? AND file_size=? AND pickcode_digest=? AND strm_path=? AND strm_digest=? AND evidence_digest=? AND observed_at=?)`,
			"candidate_"+p.ID, p.ID, p.Owner, m.WorkID, m.EpisodeID, m.Provider, m.Account, m.RemoteID, m.RemotePath, m.ParentID, m.Size, m.PickcodeDigest, m.LocalPath, m.STRMDigest, p.Digest, m.ObservedAt).Scan(&valid)
		if e != nil || !valid {
			grantError(w, errVersionRestore)
			return
		}
	}
	WriteJSON(w, 200, candidatePublic(p))
}

func (s *Server) candidatePreview(w http.ResponseWriter, r *http.Request) {
	if !s.versionReadable(r) || !s.grantReady() || s.assetGrant.verifier == nil {
		grantError(w, errGrantNotReady)
		return
	}
	var req struct {
		FileID       string `json:"fileId"`
		GrantVersion int    `json:"grantVersion"`
	}
	if !qStrict(w, r, &req) {
		return
	}
	if !candidateFID.MatchString(req.FileID) || req.GrantVersion < 2 {
		grantError(w, errVersionRestore)
		return
	}
	ctx := r.Context()
	q := s.store.Core.ReadDB()
	id := r.PathValue("key")
	owner := consoleOwner(r)
	cur, g, e := s.candidateCurrent(ctx, q, id, req.GrantVersion)
	if e != nil {
		grantError(w, e)
		return
	}
	if e = s.candidateUnused(ctx, q, req.FileID, ""); e != nil {
		grantError(w, e)
		return
	}
	// One deliberate candidate observation at a time, never queue a batch.
	// Repeat requests after a completed observation reuse the prior plan.
	if !candidatePreviewGate.TryLock() {
		grantError(w, errVersionBusy)
		return
	}
	defer candidatePreviewGate.Unlock()
	// An exact repeat of an unexpired preview in the same current session
	// reuses the existing evidence; it is not another provider request.
	var existing string
	e = q.QueryRowContext(ctx, `SELECT id FROM version_candidate_plan WHERE owner_id=? AND principal=? AND current_asset=? AND remote_id=? AND grant_version=? AND state='preview' AND expiry>? ORDER BY updated DESC LIMIT 1`,
		owner, configOwner(r), id, req.FileID, req.GrantVersion, time.Now().Unix()).Scan(&existing)
	if e == nil {
		p, e := s.candidatePlanLoad(ctx, q, owner, id, existing)
		if e == nil && p.Manifest.CurrentStamp == grantStamp(cur) && grantDigest(p.Manifest.Grant) == grantDigest(g) {
			s.candidateReply(w, r, p)
			return
		}
		grantError(w, errVersionRestore)
		return
	} else if !errors.Is(e, sql.ErrNoRows) {
		grantError(w, e)
		return
	}
	// Same root shared descriptor prevents concurrent exchange while the
	// current identity is checked. No cloud/file writes occur in registration.
	pin, e := strm.OpenPinnedRoot(g.RootPath)
	if e != nil {
		grantError(w, errVersionRestore)
		return
	}
	defer pin.Close()
	if !consoleOwnerCurrent(ctx, q) {
		grantError(w, errVersionRestore)
		return
	}
	rf, e := s.assetGrant.verifier.VerifySingleFile(ctx, req.FileID)
	if e != nil {
		grantError(w, e)
		return
	}
	if rf.IsDir || rf.Provider != "pan115" || rf.RemoteID != req.FileID || rf.ParentID == "" || rf.SizeBytes <= 0 || rf.Name != filepath.Base(rf.Path) || rf.ProviderMeta["pickcode"] == "" {
		grantError(w, errVersionRestore)
		return
	}
	pc := rf.ProviderMeta["pickcode"]
	plan := candidatePlan{ID: randomHex(16), Owner: owner, Actor: consolePrincipal(r).Username, Principal: configOwner(r), Pickcode: pc, State: "preview", Expiry: time.Now().Add(versionTTL).Unix()}
	m := candidateManifest{CurrentID: id, CurrentStamp: grantStamp(cur), WorkID: cur.WorkID, EpisodeID: cur.EpisodeID, TMDB: cur.TMDB, Season: cur.Season, Episode: cur.Episode,
		Provider: "pan115", Account: g.AccountBinding, RemoteID: rf.RemoteID, RemotePath: rf.Path, ParentID: rf.ParentID, LocalPath: cur.LocalPath, Size: rf.SizeBytes, PickcodeDigest: digestString(pc), GrantVersion: req.GrantVersion, ObservedAt: time.Now().Unix(), Grant: g}
	candidate := s.candidateAsset(m, pc, plan.ID)
	potential, e := s.potentialVersionBytes(candidate) // validates strict canonical work/season/episode/path
	if e != nil {
		grantError(w, e)
		return
	}
	m.STRMDigest = digestString(string(potential))
	if m.STRMDigest == versionProofDigest(cur) || rf.RemoteID == cur.RemoteID {
		grantError(w, errVersionRestore)
		return
	}
	plan.Manifest = m
	raw, _ := json.Marshal(m)
	plan.Raw = string(raw)
	plan.Digest = digestString(plan.Raw)
	if e = pin.CheckIdentity(); e != nil {
		grantError(w, errVersionRestore)
		return
	}
	e = s.store.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		if !consoleOwnerCurrent(c, tx) {
			return errVersionRestore
		}
		a, g2, e := s.candidateCurrent(c, tx, id, m.GrantVersion)
		if e != nil {
			return e
		}
		if grantStamp(a) != m.CurrentStamp || grantDigest(g2) != grantDigest(m.Grant) || pin.CheckIdentity() != nil {
			return errVersionRestore
		}
		if e = s.candidateUnused(c, tx, m.RemoteID, m.RemotePath); e != nil {
			return e
		}
		if _, e = tx.ExecContext(c, "DELETE FROM version_candidate_plan WHERE state IN('preview','cancelled') AND expiry<?", time.Now().Unix()); e != nil {
			return e
		}
		var n int
		if e = tx.QueryRowContext(c, "SELECT count(*) FROM version_candidate_plan WHERE state='preview'").Scan(&n); e != nil || n >= 128 {
			return errVersionBusy
		}
		_, e = tx.ExecContext(c, `INSERT INTO version_candidate_plan(id,owner_id,actor,principal,current_asset,remote_id,grant_version,manifest,digest,pickcode,state,expiry,updated)VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)`, plan.ID, plan.Owner, plan.Actor, plan.Principal, id, m.RemoteID, m.GrantVersion, plan.Raw, plan.Digest, pc, plan.State, plan.Expiry, time.Now().Unix())
		return e
	})
	if e != nil {
		grantError(w, e)
		return
	}
	s.candidateReply(w, r, plan)
}

type candidateCommand struct {
	OperationID string `json:"operationId"`
	Digest      string `json:"digest"`
	Confirm     bool   `json:"confirm"`
}

func (s *Server) candidateRequest(w http.ResponseWriter, r *http.Request, confirm bool) (candidatePlan, bool) {
	var req candidateCommand
	if !s.versionReadable(r) {
		grantError(w, errGrantNotReady)
		return candidatePlan{}, false
	}
	if !qStrict(w, r, &req) {
		return candidatePlan{}, false
	}
	id := r.PathValue("operation_id")
	if id == "" {
		id = req.OperationID
	}
	if id == "" || req.OperationID != "" && req.OperationID != id || confirm && !req.Confirm {
		grantError(w, errVersionRestore)
		return candidatePlan{}, false
	}
	p, e := s.candidatePlanLoad(r.Context(), s.store.Core.ReadDB(), consoleOwner(r), r.PathValue("key"), id)
	if e != nil || req.Digest != p.Digest {
		grantError(w, errVersionRestore)
		return p, false
	}
	return p, true
}
func (s *Server) candidateReceipt(w http.ResponseWriter, r *http.Request) {
	if !s.versionReadable(r) {
		grantError(w, errGrantNotReady)
		return
	}
	p, e := s.candidatePlanLoad(r.Context(), s.store.Core.ReadDB(), consoleOwner(r), r.PathValue("key"), r.PathValue("operation_id"))
	if e != nil {
		grantError(w, e)
		return
	}
	s.candidateReply(w, r, p)
}
func (s *Server) candidateCancel(w http.ResponseWriter, r *http.Request) {
	p, ok := s.candidateRequest(w, r, false)
	if !ok {
		return
	}
	if p.State != "preview" {
		s.candidateReply(w, r, p)
		return
	}
	e := s.store.Core.Write(r.Context(), func(c context.Context, tx *sql.Tx) error {
		if !consoleOwnerCurrent(c, tx) {
			return errVersionRestore
		}
		x, e := tx.ExecContext(c, "UPDATE version_candidate_plan SET state='cancelled',updated=? WHERE id=? AND owner_id=? AND state='preview'", time.Now().Unix(), p.ID, p.Owner)
		return qCAS(e, x)
	})
	if e != nil {
		grantError(w, e)
		return
	}
	p.State = "cancelled"
	s.candidateReply(w, r, p)
}
func (s *Server) candidateRegister(w http.ResponseWriter, r *http.Request) {
	p, ok := s.candidateRequest(w, r, true)
	if !ok {
		return
	}
	if p.State != "preview" {
		s.candidateReply(w, r, p)
		return
	}
	if !s.grantReady() || p.Principal != configOwner(r) || p.Expiry <= time.Now().Unix() {
		grantError(w, errVersionRestore)
		return
	}
	ctx := r.Context()
	m := p.Manifest
	pin, e := strm.OpenPinnedRoot(m.Grant.RootPath)
	if e != nil {
		grantError(w, errVersionRestore)
		return
	}
	defer pin.Close()
	candidate := s.candidateAsset(m, p.Pickcode, p.ID)
	e = s.store.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		if !consoleOwnerCurrent(c, tx) {
			return errVersionRestore
		}
		curPlan, e := s.candidatePlanLoad(c, tx, p.Owner, m.CurrentID, p.ID)
		if e != nil {
			return e
		}
		if curPlan.State == "registered" {
			return nil
		}
		if curPlan.State != "preview" || curPlan.Principal != p.Principal || curPlan.Digest != p.Digest || curPlan.Expiry <= time.Now().Unix() {
			return errVersionRestore
		}
		a, g, e := s.candidateCurrent(c, tx, m.CurrentID, m.GrantVersion)
		if e != nil {
			return e
		}
		if grantStamp(a) != m.CurrentStamp || grantDigest(g) != grantDigest(m.Grant) || pin.CheckIdentity() != nil {
			return errVersionRestore
		}
		if e = s.candidateUnused(c, tx, m.RemoteID, m.RemotePath); e != nil {
			return e
		}
		bytes, e := s.potentialVersionBytes(candidate)
		if e != nil || digestString(string(bytes)) != m.STRMDigest {
			return errVersionRestore
		}
		now := time.Now().UTC().Format(time.RFC3339Nano)
		// The candidate has a distinct immutable observation, not a historical
		// acquisition order, transfer, or delivery; an ordinary active entry is unchanged.
		if _, e = tx.ExecContext(c, `INSERT INTO media_asset(id,work_id,episode_id,provider,remote_id,remote_path,strm_path,provider_meta_json,file_size_bytes,status,created_at,updated_at)
    VALUES(?,?,?,?,?,?,?,?,?,'replaced',?,?)`, candidate.ID, m.WorkID, m.EpisodeID, m.Provider, m.RemoteID, m.RemotePath, m.LocalPath, candidate.Meta, m.Size, now, now); e != nil {
			return e
		}
		if _, e = tx.ExecContext(c, `INSERT INTO version_candidate(asset_id,op_id,owner_id,actor,work_id,episode_id,current_asset,grant_version,provider,account_binding,remote_id,remote_path,parent_id,file_size,pickcode_digest,strm_path,strm_digest,evidence_digest,observed_at,created_at)
    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)`, candidate.ID, p.ID, p.Owner, p.Actor, m.WorkID, m.EpisodeID, m.CurrentID, m.GrantVersion, m.Provider, m.Account, m.RemoteID, m.RemotePath, m.ParentID, m.Size, m.PickcodeDigest, m.LocalPath, m.STRMDigest, p.Digest, m.ObservedAt, now); e != nil {
			return e
		}
		x, e := tx.ExecContext(c, "UPDATE version_candidate_plan SET state='registered',updated=? WHERE id=? AND state='preview'", time.Now().Unix(), p.ID)
		return qCAS(e, x)
	})
	if e != nil {
		grantError(w, e)
		return
	}
	p.State = "registered"
	s.candidateReply(w, r, p)
}
