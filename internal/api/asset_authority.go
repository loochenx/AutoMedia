package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"regexp"
	"time"

	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/strm"
)

func (s *Server) registerAssetGrantRoutes() {
	s.mux.HandleFunc("POST /api/v1/upgrade-assets/{key}/binding-preview", s.withV6Auth(s.handleAssetGrantPreview))
	s.mux.HandleFunc("POST /api/v1/upgrade-assets/{key}/revoke", s.withV6Auth(s.handleAssetGrantRevoke))
	s.mux.HandleFunc("GET /api/v1/upgrade-assets/{key}/binding-operations/{operation_id}", s.withV6Auth(s.handleAssetGrantReceipt))
}
func (s *Server) addAssetAuthorityView(item map[string]any, account string, version int, state string) {
	if version > 0 {
		item["bindingVersion"] = version
		item["grantState"] = state
		item["grantScope"] = assetGrantScope
		item["canRevoke"] = state == "granted"
	}
	if !s.grantReady() || account == "" || account != s.assetGrant.account {
		item["bindingReason"] = "原账户或可信文件凭据缺失，保留只读"
		return
	}
	if version == 0 {
		item["bindingVersion"] = 1
	}
	item["canBind"] = state != "granted"
	if state == "granted" {
		item["bindingReason"] = "单文件恢复授权已登记，实际恢复仍须核对"
		return
	}
	item["bindingReason"] = "可申请单文件身份核对"
}

type grantRequest struct {
	PreviewID   string `json:"previewId"`
	OperationID string `json:"operationId"`
	VersionID   string `json:"versionId"`
	Version     int    `json:"version"`
	Scope       string `json:"scope"`
	Confirm     bool   `json:"confirm"`
}

var grantIDPattern = regexp.MustCompile("^[A-Za-z0-9_-]{1,128}$")

func decodeGrantRequest(w http.ResponseWriter, r *http.Request, req *grantRequest) error {
	d := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4096))
	d.DisallowUnknownFields()
	if e := d.Decode(req); e != nil {
		return e
	}
	var rest any
	if d.Decode(&rest) != io.EOF {
		return errGrantStale
	}
	return nil
}

func grantError(w http.ResponseWriter, e error) {
	switch {
	case errors.Is(e, sql.ErrNoRows):
		WriteJSON(w, 404, map[string]string{"detail": "未找到资产或授权回执"})
	case errors.Is(e, errGrantProtected), errors.Is(e, errGrantEvidence), errors.Is(e, errGrantStale), errors.Is(e, errGrantNotReady), errors.Is(e, errVersionRestore), errors.Is(e, errVersionBusy), errors.Is(e, strm.ErrNotPrivate), errors.Is(e, errQuarantine):
		WriteJSON(w, 409, map[string]string{"detail": e.Error()})
	case errors.Is(e, pan115.ErrRiskControl), errors.Is(e, pan115.ErrCircuitOpen), errors.Is(e, pan115.ErrAuthExpired):
		WriteJSON(w, 409, map[string]string{"detail": "115 账号保护已生效，已停止核对"})
	default:
		WriteJSON(w, 503, map[string]string{"detail": "暂时无法核实授权结果，请查询原操作回执"})
	}
}
func grantVersion(ctx context.Context, q grantQuery, id string) (version int, state, digest, subject, grantedAt string, err error) {
	err = q.QueryRowContext(ctx, "SELECT version,state,evidence_digest,subject_json,granted_at FROM asset_authority WHERE asset_id=?", id).Scan(&version, &state, &digest, &subject, &grantedAt)
	if errors.Is(err, sql.ErrNoRows) {
		version = 1
		err = nil
	}
	return
}

// Build proof without database write locks or network polling. Only legacy
// candidates without receipts request one exact file metadata observation.
func (s *Server) prepareGrantSubject(ctx context.Context, id string) (grantSubject, grantAsset, error) {
	var sub grantSubject
	q := s.store.Core.ReadDB()
	a, err := s.readGrantAsset(ctx, q, id)
	if err != nil {
		return sub, a, err
	}
	pc, err := s.grantIdentity(a)
	if err != nil {
		return sub, a, err
	}
	root, ev, err := s.grantRoot(ctx, a)
	if err != nil {
		return sub, a, err
	}
	obs, err := s.grantLocalProof(root, a, pc)
	if err != nil {
		return sub, a, err
	}
	sub = grantSubject{AssetID: a.ID, WorkID: a.WorkID, EpisodeID: a.EpisodeID, Provider: a.Provider, RemoteID: a.RemoteID, RemotePath: a.RemotePath, LocalPath: a.LocalPath,
		AccountBinding: s.assetGrant.account, RootID: root.ID, RootPath: root.Path, RootBinding: root.BindingVersion, DirectoryID: obs.Directory, ScanID: ev.Complete.ID,
		STRMDigest: obs.Digest, FileIdentity: obs.Identity, AssetStamp: grantStamp(a), PickcodeDigest: digestString(pc), TMDB: a.TMDB, Season: a.Season, Episode: a.Episode, Size: a.Size}
	if err = checkGrantScan(ctx, q, sub, obs); err != nil {
		return sub, a, err
	}
	sub.EvidenceSource = "delivery_receipt"
	if !a.ReceiptPresent {
		if s.assetGrant.verifier == nil {
			return sub, a, errGrantNotReady
		}
		remote, e := s.assetGrant.verifier.VerifySingleFile(ctx, a.RemoteID)
		if e != nil {
			return sub, a, e
		}
		if remote.IsDir || remote.Provider != a.Provider || remote.RemoteID != a.RemoteID || remote.Path != a.RemotePath || remote.ParentID == "" ||
			remote.SizeBytes != a.Size || remote.ProviderMeta["pickcode"] != pc {
			return sub, a, errGrantEvidence
		}
		sub.EvidenceSource = "user_verified_file"
		sub.RemoteParent = remote.ParentID
	}
	sub.VerifiedAt = time.Now().UTC().Unix()
	// Before issuing a preview, recheck all local facts after the optional
	// remote call. A root/account/asset change cannot mint stale previews.
	if _, err = s.revalidateGrant(ctx, q, sub); err != nil {
		return sub, a, err
	}
	return sub, a, nil
}

func (s *Server) revalidateGrant(ctx context.Context, q grantQuery, sub grantSubject) (grantAsset, error) {
	a, err := s.readGrantAsset(ctx, q, sub.AssetID)
	if err != nil {
		return a, err
	}
	if !s.grantReady() || s.assetGrant.account != sub.AccountBinding || grantStamp(a) != sub.AssetStamp {
		return a, errGrantStale
	}
	pc, err := s.grantIdentity(a)
	if err != nil {
		return a, err
	}
	if digestString(pc) != sub.PickcodeDigest {
		return a, errGrantStale
	}
	root, ev, err := s.grantRoot(ctx, a)
	if err != nil {
		return a, err
	}
	if root.ID != sub.RootID || root.BindingVersion != sub.RootBinding || root.Path != sub.RootPath || ev.Complete.ID != sub.ScanID {
		return a, errGrantStale
	}
	obs, err := s.grantLocalProof(root, a, pc)
	if err != nil {
		return a, err
	}
	if obs.Digest != sub.STRMDigest || obs.Identity != sub.FileIdentity {
		return a, errGrantStale
	}
	if err = checkGrantScan(ctx, q, sub, obs); err != nil {
		return a, err
	}
	return a, nil
}

func (s *Server) handleAssetGrantPreview(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Core == nil || !s.grantReady() || consoleOwner(r) != consoleOwnerID {
		grantError(w, errGrantNotReady)
		return
	}
	var req grantRequest
	if decodeGrantRequest(w, r, &req) != nil || req.Version <= 0 || req.Scope != assetGrantScope || req.VersionID != r.PathValue("key") {
		grantError(w, errGrantStale)
		return
	}
	ctx := r.Context()
	id := r.PathValue("key")
	actor := consolePrincipal(r)
	q := s.store.Core.ReadDB()
	version, state, _, _, _, err := grantVersion(ctx, q, id)
	if err != nil {
		grantError(w, err)
		return
	}
	if version != req.Version || state == "granted" || !consoleOwnerCurrent(ctx, q) {
		grantError(w, errGrantStale)
		return
	}
	sub, a, err := s.prepareGrantSubject(ctx, id)
	if err != nil {
		grantError(w, err)
		return
	}
	previewID := randomHex(24)
	expiry := time.Now().Add(grantPreviewTTL).Unix()
	raw, _ := json.Marshal(sub)
	hash := grantDigest(sub)
	err = s.store.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		if !consoleOwnerCurrent(c, tx) {
			return errGrantStale
		}
		current, state, _, _, _, err := grantVersion(c, tx, id)
		if err != nil {
			return err
		}
		if current != version || state == "granted" {
			return errGrantStale
		}
		cur, e := s.readGrantAsset(c, tx, id)
		if e != nil {
			return e
		}
		if grantStamp(cur) != sub.AssetStamp {
			return errGrantStale
		}
		// Expired previews are not receipts and can be discarded.
		if _, err = tx.ExecContext(c, "DELETE FROM asset_authority_preview WHERE expires_at<?", time.Now().Unix()); err != nil {
			return err
		}
		_, err = tx.ExecContext(c, `INSERT INTO asset_authority_preview(id,asset_id,actor,owner_id,session_digest,version,evidence_digest,subject_json,expires_at)
          VALUES(?,?,?,?,?,?,?,?,?)`, previewID, id, actor.Username, consoleOwner(r), digestString(actor.CSRF), version, hash, string(raw), expiry)
		return err
	})
	if err != nil {
		grantError(w, err)
		return
	}
	WriteJSON(w, 200, map[string]any{"previewId": previewID, "assetId": id, "version": version, "scope": assetGrantScope, "expiresAt": time.Unix(expiry, 0).UTC().Format(time.RFC3339), "evidenceSource": sub.EvidenceSource,
		"title": a.Title, "season": a.Season, "episode": a.Episode, "path": a.LocalPath, "remotePath": a.RemotePath, "receiptVerified": a.ReceiptMatches})
}

type grantEventView struct {
	ID        string `json:"id"`
	AssetID   string `json:"assetId"`
	Version   int    `json:"version"`
	State     string `json:"state"`
	Scope     string `json:"scope"`
	UpdatedAt string `json:"updatedAt"`
}

func readGrantEvent(ctx context.Context, q grantQuery, owner, op string) (grantEventView, string, string, error) {
	var v grantEventView
	var verb, digest string
	v.ID = op
	if owner != consoleOwnerID {
		return v, "", "", sql.ErrNoRows
	}
	err := q.QueryRowContext(ctx, `SELECT asset_id,verb,request_digest,version,state,scope,created_at FROM asset_authority_event WHERE owner_id=? AND operation_id=?`, owner, op).
		Scan(&v.AssetID, &verb, &digest, &v.Version, &v.State, &v.Scope, &v.UpdatedAt)
	return v, verb, digest, err
}
func (s *Server) handleAssetGrantReceipt(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Core == nil {
		grantError(w, errGrantNotReady)
		return
	}
	v, _, _, err := readGrantEvent(r.Context(), s.store.Core.ReadDB(), consoleOwner(r), r.PathValue("operation_id"))
	if err != nil {
		grantError(w, err)
		return
	}
	if v.AssetID != r.PathValue("key") {
		grantError(w, sql.ErrNoRows)
		return
	}
	WriteJSON(w, 200, v)
}
func (s *Server) handleV6UpgradeAssetBind(w http.ResponseWriter, r *http.Request) {
	s.executeAssetGrant(w, r, "grant")
}
func (s *Server) handleAssetGrantRevoke(w http.ResponseWriter, r *http.Request) {
	s.executeAssetGrant(w, r, "revoke")
}

type grantPreview struct {
	ID, Subject, Digest string
	Version             int
	Expiry              int64
}

func readGrantPreview(ctx context.Context, q grantQuery, actor v6Session, id string, req grantRequest) (p grantPreview, err error) {
	p.ID = req.PreviewID
	err = q.QueryRowContext(ctx, `SELECT version,subject_json,evidence_digest,expires_at FROM asset_authority_preview WHERE id=? AND asset_id=? AND actor=? AND owner_id=?
       AND session_digest=? AND consumed=0`, req.PreviewID, id, actor.Username, actor.ownerID, digestString(actor.CSRF)).
		Scan(&p.Version, &p.Subject, &p.Digest, &p.Expiry)
	if errors.Is(err, sql.ErrNoRows) {
		return p, errGrantStale
	}
	if err != nil {
		return p, err
	}
	if p.Expiry <= time.Now().Unix() || p.Version != req.Version || digestString(p.Subject) != p.Digest {
		return p, errGrantStale
	}
	return
}
func (s *Server) executeAssetGrant(w http.ResponseWriter, r *http.Request, verb string) {
	if s.store == nil || s.store.Core == nil || consoleOwner(r) != consoleOwnerID {
		grantError(w, errGrantNotReady)
		return
	}
	var req grantRequest
	id := r.PathValue("key")
	if decodeGrantRequest(w, r, &req) != nil || !req.Confirm || req.Version <= 0 || req.VersionID != id || req.Scope != assetGrantScope ||
		!grantIDPattern.MatchString(req.OperationID) || (verb == "grant" && !grantIDPattern.MatchString(req.PreviewID)) || (verb == "revoke" && req.PreviewID != "") {
		grantError(w, errGrantStale)
		return
	}
	ctx := r.Context()
	actor := consolePrincipal(r)
	q := s.store.Core.ReadDB()
	hash := grantDigest([]any{verb, id, req})
	readReplay := func(q grantQuery) (grantEventView, bool, error) {
		v, vverb, digest, e := readGrantEvent(ctx, q, consoleOwner(r), req.OperationID)
		if errors.Is(e, sql.ErrNoRows) {
			return v, false, nil
		}
		if e != nil {
			return v, false, e
		}
		if vverb != verb || digest != hash || v.AssetID != id {
			return v, false, errGrantStale
		}
		return v, true, nil
	}
	v, ok, err := readReplay(q)
	if err != nil {
		grantError(w, err)
		return
	}
	if ok {
		WriteJSON(w, 200, v)
		return
	}
	var p grantPreview
	var sub grantSubject
	var observed grantAsset
	if verb == "grant" {
		if p, err = readGrantPreview(ctx, q, actor, id, req); err != nil {
			// A concurrent exact retry may have consumed the preview and
			// committed its immutable receipt since the first read.
			if replay, found, e := readReplay(q); e == nil && found {
				WriteJSON(w, 200, replay)
				return
			}
			grantError(w, err)
			return
		}
		if json.Unmarshal([]byte(p.Subject), &sub) != nil || sub.AssetID != id {
			grantError(w, errGrantStale)
			return
		}
		if observed, err = s.revalidateGrant(ctx, q, sub); err != nil {
			grantError(w, err)
			return
		}
	}
	err = s.store.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		var hit bool
		v, hit, err = readReplay(tx)
		if err != nil || hit {
			return err
		}
		if !consoleOwnerCurrent(c, tx) {
			return errGrantStale
		}
		version, state, oldDigest, oldSubject, granted, err := grantVersion(c, tx, id)
		if err != nil {
			return err
		}
		if version != req.Version {
			return errGrantStale
		}
		var inRestore bool
		if err := tx.QueryRowContext(c, "SELECT EXISTS(SELECT 1 FROM asset_restore_operation WHERE state IN('executing','review') AND (old_asset=? OR current_asset=?))", id, id).Scan(&inRestore); err != nil {
			return err
		}
		if inRestore {
			return errGrantStale
		}
		now := time.Now().UTC().Format(time.RFC3339Nano)
		newState, digest, subject := "revoked", oldDigest, oldSubject
		if verb == "grant" {
			if state == "granted" {
				return errGrantStale
			}
			cur, e := readGrantPreview(c, tx, actor, id, req)
			if e != nil {
				return e
			}
			if cur != p {
				return errGrantStale
			}
			a, e := s.readGrantAsset(c, tx, id)
			if e != nil {
				return e
			}
			if grantStamp(a) != grantStamp(observed) || grantStamp(a) != sub.AssetStamp || s.assetGrant.account != sub.AccountBinding {
				return errGrantStale
			}
			// The last read proof is fresh and checked outside the write
			// transaction; rebind root/scan and inode at admission. No
			// external mutation authority is conferred by this checkpoint.
			pc, e := s.grantIdentity(a)
			if e != nil {
				return e
			}
			obs, e := s.grantLocalProof(persistedAssetRoot{Path: sub.RootPath}, a, pc)
			if e != nil {
				return e
			}
			if obs.Digest != sub.STRMDigest || obs.Identity != sub.FileIdentity {
				return errGrantStale
			}
			if e = checkGrantScan(c, tx, sub, obs); e != nil {
				return e
			}
			res, e := tx.ExecContext(c, "UPDATE asset_authority_preview SET consumed=1 WHERE id=? AND consumed=0", p.ID)
			if e != nil {
				return e
			}
			n, e := res.RowsAffected()
			if e != nil || n != 1 {
				return errGrantStale
			}
			newState, digest, subject, granted = "granted", p.Digest, p.Subject, now
		} else if state != "granted" {
			return errGrantStale
		}
		_, err = tx.ExecContext(c, `INSERT INTO asset_authority(asset_id,version,state,scope,evidence_digest,subject_json,granted_at,updated_at)
          VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(asset_id) DO UPDATE SET version=excluded.version,state=excluded.state,evidence_digest=excluded.evidence_digest,
          subject_json=excluded.subject_json,granted_at=excluded.granted_at,updated_at=excluded.updated_at`, id, version+1, newState, assetGrantScope, digest, subject, granted, now)
		if err != nil {
			return err
		}
		_, err = tx.ExecContext(c, `INSERT INTO asset_authority_event(actor,owner_id,operation_id,asset_id,verb,request_digest,version,state,scope,evidence_digest,subject_json,created_at)
          VALUES(?,?,?,?,?,?,?,?,?,?,?,?)`, actor.Username, consoleOwner(r), req.OperationID, id, verb, hash, version+1, newState, assetGrantScope, digest, subject, now)
		if err == nil {
			v = grantEventView{req.OperationID, id, version + 1, newState, assetGrantScope, now}
		}
		return err
	})
	if err != nil {
		grantError(w, err)
		return
	}
	WriteJSON(w, 200, v)
}
