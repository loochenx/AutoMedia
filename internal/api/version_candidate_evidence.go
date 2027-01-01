package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"strings"

	"automedia/internal/proxy"
)

// This supplies prospective version evidence, never an original delivery
// receipt. It can attest an active pointer only after a real restore receipt
// has recorded the actual switch from the authorized alternate.
type candidateManifest struct {
	CurrentID, CurrentStamp, WorkID, EpisodeID, Provider, Account, RemoteID, RemotePath, ParentID, LocalPath, PickcodeDigest, STRMDigest string
	TMDB, Season, Episode, GrantVersion                                                                                                  int
	Size, ObservedAt                                                                                                                     int64
	Grant                                                                                                                                grantSubject
}

func versionProofDigest(a grantAsset) string {
	if a.ReceiptMatches && a.ReceiptPresent {
		return a.ReceiptDigest
	}
	return a.VersionCandidateDigest
}

func (s *Server) attachVersionCandidateEvidence(ctx context.Context, q grantQuery, a *grantAsset) error {
	var row candidateManifest
	var op, owner, actor, hash, manifestRaw, planHash, planState string
	e := q.QueryRowContext(ctx, `SELECT c.op_id,c.owner_id,c.actor,c.work_id,c.episode_id,c.current_asset,c.grant_version,c.provider,c.account_binding,c.remote_id,c.remote_path,c.parent_id,c.file_size,c.pickcode_digest,c.strm_path,c.strm_digest,c.evidence_digest,c.observed_at,
 COALESCE(p.manifest,''),COALESCE(p.digest,''),COALESCE(p.state,'') FROM version_candidate c LEFT JOIN version_candidate_plan p ON p.id=c.op_id WHERE c.asset_id=?`, a.ID).
		Scan(&op, &owner, &actor, &row.WorkID, &row.EpisodeID, &row.CurrentID, &row.GrantVersion, &row.Provider, &row.Account, &row.RemoteID, &row.RemotePath, &row.ParentID, &row.Size, &row.PickcodeDigest, &row.LocalPath, &row.STRMDigest, &hash, &row.ObservedAt, &manifestRaw, &planHash, &planState)
	if errors.Is(e, sql.ErrNoRows) {
		return nil
	}
	if e != nil {
		return e
	}
	var m candidateManifest
	if a.ReceiptPresent || owner != consoleOwnerID || actor == "" || op == "" || hash != planHash || digestString(manifestRaw) != hash || planState != "registered" || json.Unmarshal([]byte(manifestRaw), &m) != nil {
		return errVersionRestore
	}
	if row.WorkID != m.WorkID || row.EpisodeID != m.EpisodeID || row.CurrentID != m.CurrentID || row.GrantVersion != m.GrantVersion || row.Provider != m.Provider || row.Account != m.Account ||
		row.RemoteID != m.RemoteID || row.RemotePath != m.RemotePath || row.ParentID != m.ParentID || row.Size != m.Size || row.PickcodeDigest != m.PickcodeDigest || row.LocalPath != m.LocalPath || row.STRMDigest != m.STRMDigest || row.ObservedAt != m.ObservedAt {
		return errVersionRestore
	}
	if a.WorkID != m.WorkID || a.EpisodeID != m.EpisodeID || a.TMDB != m.TMDB || a.Season != m.Season || a.Episode != m.Episode || a.Provider != m.Provider || a.RemoteID != m.RemoteID || a.RemotePath != m.RemotePath || a.LocalPath != m.LocalPath || a.Size != m.Size || m.Size <= 0 || len(m.STRMDigest) != 64 || m.RemoteID == "" || m.ParentID == "" {
		return errVersionRestore
	}
	var meta map[string]string
	if json.Unmarshal([]byte(a.Meta), &meta) != nil || meta["version_candidate_op"] != op || meta["delivery_account_binding"] != m.Account || digestString(meta["pickcode"]) != m.PickcodeDigest {
		return errVersionRestore
	}
	if a.Status == "active" {
		var switched bool
		e = q.QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM asset_restore_receipt WHERE old_asset=? AND work_id=? AND episode_id=? AND path=? AND old_digest=? AND relation='user_selected_verified_version')`, a.ID, a.WorkID, a.EpisodeID, a.LocalPath, m.STRMDigest).Scan(&switched)
		if e != nil {
			return e
		}
		if !switched {
			return errVersionRestore
		}
	}
	a.VersionCandidateDigest = m.STRMDigest
	return nil
}

func (s *Server) potentialVersionBytes(a grantAsset) ([]byte, error) {
	pc, e := s.grantIdentity(a)
	if e != nil {
		return nil, e
	}
	key, e := proxy.LoadSigningKey(s.assetGrant.keyPath)
	if e != nil {
		return nil, errVersionRestore
	}
	url, e := proxy.BuildSTRMURL(s.effectiveConfig.String("redirectBaseURL"), a.RemotePath, pc, s.assetGrant.drive, key)
	if e != nil {
		return nil, errVersionRestore
	}
	return []byte(strings.TrimSpace(url) + "\n"), nil
}
