package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"automedia/internal/adapter/strm"
	"automedia/internal/proxy"
)

var errVersionRestore = errors.New("无法核实两个版本的原始凭据、当前入口或目录；原文件已保留")
var errVersionBusy = errors.New("已有获取、文件整理或待核实的恢复操作，请先核对原记录")

type versionManifest struct {
	OldAssetStamp, CurrentAssetStamp    string
	Old, Current                        grantAsset
	Grant                               grantSubject
	GrantVersion, RecycleVersion        int
	RootID, Root, Path, Scan, RuleStamp string
	RootBinding                         int
	CurrentStamp                        strm.Fingerprint
	OldDigest                           string
}
type versionRemoteObservation struct {
	OldID, CurrentID, OldParent, CurrentParent string
	VerifiedBy                                 string
	SeenAt                                     int64
}
type versionRule struct{ ID, Raw string }
type versionQuery interface {
	grantQuery
	QueryContext(context.Context, string, ...any) (*sql.Rows, error)
}

func (s *Server) readVersionAsset(ctx context.Context, q grantQuery, id string) (a grantAsset, e error) {
	e = q.QueryRowContext(ctx, `SELECT a.id,a.work_id,a.episode_id,a.provider,a.remote_id,a.remote_path,a.strm_path,a.provider_meta_json,a.status,a.created_at,a.updated_at,
 w.media_type,w.title,w.primary_tmdb_id,z.season_number,z.episode_number,COALESCE(a.file_size_bytes,0),
 EXISTS(SELECT 1 FROM asset_delivery_receipt d WHERE d.asset_id=a.id),`+assetReceiptExistsSQL+`,COALESCE((SELECT strm_digest FROM asset_delivery_receipt d WHERE d.asset_id=a.id),'')
 FROM media_asset a JOIN media_episode z ON z.id=a.episode_id AND z.work_id=a.work_id JOIN media_work w ON w.id=a.work_id WHERE a.id=?`, id).
		Scan(&a.ID, &a.WorkID, &a.EpisodeID, &a.Provider, &a.RemoteID, &a.RemotePath, &a.LocalPath, &a.Meta, &a.Status, &a.Created, &a.Updated, &a.Kind, &a.Title, &a.TMDB, &a.Season, &a.Episode, &a.Size, &a.ReceiptPresent, &a.ReceiptMatches, &a.ReceiptDigest)
	if e != nil {
		return a, e
	}
	if a.Provider != "pan115" || !a.ReceiptPresent || !a.ReceiptMatches || a.Size <= 0 || len(a.ReceiptDigest) != 64 {
		return a, errVersionRestore
	}
	return
}

// Recover exactly the old signed pointer; never invent a historical STRM
// delivery observation. The immutable original digest must match the bytes.
func (s *Server) versionOldBytes(a grantAsset) ([]byte, error) {
	pc, e := s.grantIdentity(a)
	if e != nil {
		return nil, e
	}
	key, e := proxy.LoadSigningKey(s.assetGrant.keyPath)
	if e != nil {
		return nil, errVersionRestore
	}
	u, e := proxy.BuildSTRMURL(s.effectiveConfig.String("redirectBaseURL"), a.RemotePath, pc, s.assetGrant.drive, key)
	if e != nil {
		return nil, errVersionRestore
	}
	b := []byte(strings.TrimSpace(u) + "\n")
	if digestString(string(b)) != a.ReceiptDigest {
		return nil, errVersionRestore
	}
	return b, nil
}

func (s *Server) versionPair(ctx context.Context, q versionQuery, oldID, currentID string, expected int) (grantAsset, grantAsset, error) {
	old, e := s.readVersionAsset(ctx, q, oldID)
	if e != nil {
		return old, grantAsset{}, e
	}
	cur, e := s.readVersionAsset(ctx, q, currentID)
	if e != nil {
		return old, cur, e
	}
	if old.ID == cur.ID || old.Status != "replaced" || cur.Status != "active" || old.WorkID != cur.WorkID || old.EpisodeID != cur.EpisodeID ||
		old.LocalPath != cur.LocalPath || old.RemotePath == cur.RemotePath || old.RemoteID == cur.RemoteID || old.ReceiptDigest == cur.ReceiptDigest {
		return old, cur, errVersionRestore
	}
	if _, e = s.grantIdentity(old); e != nil {
		return old, cur, e
	}
	if _, e = s.grantIdentity(cur); e != nil {
		return old, cur, e
	}
	var raw string
	e = q.QueryRowContext(ctx, "SELECT COALESCE((SELECT value_json FROM app_config WHERE section='recycle_state' AND key=?),'')", oldID).Scan(&raw)
	if e != nil {
		return old, cur, e
	}
	st, ver := recycleState(old.Status, raw)
	if ver != expected || (st != "protected" && st != "kept" && st != "review") {
		return old, cur, errVersionRestore
	}
	// Immutable history may reference the canonical path, but any different
	// episode or third live file/alias is a conflict, not a candidate.
	var clash bool
	e = q.QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM historical_episode_protection WHERE work_id=? AND (season_number=0 OR season_number=? AND episode_number=?))
 OR EXISTS(SELECT 1 FROM media_asset WHERE id NOT IN(?,?) AND (lower(strm_path)=lower(?) OR provider=? AND remote_id IN(?,?) OR episode_id=? AND status='active'))
 OR EXISTS(SELECT 1 FROM asset_delivery_receipt WHERE asset_id NOT IN(?,?) AND (lower(strm_path)=lower(?) OR provider=? AND remote_id IN(?,?)))`,
		old.WorkID, old.Season, old.Episode, old.ID, cur.ID, old.LocalPath, old.Provider, old.RemoteID, cur.RemoteID, old.EpisodeID,
		old.ID, cur.ID, old.LocalPath, old.Provider, old.RemoteID, cur.RemoteID).Scan(&clash)
	if e != nil {
		return old, cur, e
	}
	if clash {
		return old, cur, errVersionRestore
	}
	return old, cur, nil
}

func (s *Server) versionRuleSet(ctx context.Context, q versionQuery, a grantAsset) ([]versionRule, string, error) {
	out := []versionRule{}
	rows, e := q.QueryContext(ctx, "SELECT key,value_json FROM app_config WHERE section='upgrade_rules' ORDER BY key")
	if e != nil {
		return nil, "", e
	}
	defer rows.Close()
	for rows.Next() {
		var k, raw string
		if e = rows.Scan(&k, &raw); e != nil {
			return nil, "", e
		}
		var r persistedUpgradeRule
		if json.Unmarshal([]byte(raw), &r) != nil || r.ID != k || r.Version < 1 {
			return nil, "", errVersionRestore
		}
		kind, _ := r.Policy["kind"].(string)
		tmdb, _ := r.Policy["tmdbId"].(float64)
		if kind != a.Kind || tmdb != float64(a.TMDB) {
			continue
		}
		if v := r.Policy["season"]; v != nil && a.Kind == "tv" && v != float64(a.Season) {
			continue
		}
		out = append(out, versionRule{k, raw})
	}
	if e = rows.Err(); e != nil {
		return nil, "", e
	}
	// Auto-upgrade flags in subscriptions are separately frozen and disabled
	// only for this work and season, never pause the subscription itself.
	sr, e := q.QueryContext(ctx, `SELECT id,auto_upgrade FROM subscription WHERE work_id=? AND (season_number IS NULL OR season_number=?) ORDER BY id`, a.WorkID, a.Season)
	if e != nil {
		return nil, "", e
	}
	defer sr.Close()
	var subs []string
	for sr.Next() {
		var k string
		var b int
		if e = sr.Scan(&k, &b); e != nil {
			return nil, "", e
		}
		subs = append(subs, k+":"+strconv.Itoa(b))
	}
	if e = sr.Err(); e != nil {
		return nil, "", e
	}
	return out, grantDigest([]any{out, subs}), nil
}
func (s *Server) versionRoot(ctx context.Context, m versionManifest) (persistedAssetRoot, error) {
	roots := s.loadAssetRoots(ctx)
	if len(roots) != 1 || roots[0].ID != m.RootID || roots[0].Path != m.Root || roots[0].BindingVersion != m.RootBinding || m.Root != s.configuredLocalMediaRoot(ctx) || !inRoot(m.Root, m.Path, false) || !strm.HasDedicatedLease(m.Root) {
		return persistedAssetRoot{}, errVersionRestore
	}
	root := roots[0]
	did, e := s.inventoryDirectory(ctx, root)
	if e != nil || did != m.CurrentStamp.Root {
		return root, errVersionRestore
	}
	return root, nil
}
func (s *Server) versionManifestMatches(ctx context.Context, q versionQuery, m versionManifest) error {
	a, b, e := s.versionPair(ctx, q, m.Old.ID, m.Current.ID, m.RecycleVersion)
	if e != nil {
		return e
	}
	if grantStamp(a) != m.OldAssetStamp || grantStamp(b) != m.CurrentAssetStamp {
		return errVersionRestore
	}
	_, ruleStamp, e := s.versionRuleSet(ctx, q, a)
	if e != nil {
		return e
	}
	if ruleStamp != m.RuleStamp {
		return errVersionRestore
	}
	return nil
}

// No guessed path or account may be sent to the provider. Verify the exact
// two leaf identifiers individually, and stop before the second on any error.
func (s *Server) versionObserve(ctx context.Context, m versionManifest) (versionRemoteObservation, error) {
	var obs versionRemoteObservation
	if !s.grantReady() || s.assetGrant.verifier == nil || s.assetGrant.account != m.Grant.AccountBinding {
		return obs, errGrantNotReady
	}
	for i, prior := range []grantAsset{m.Old, m.Current} {
		a, e := s.readVersionAsset(ctx, s.store.Core.ReadDB(), prior.ID)
		if e != nil {
			return obs, e
		}
		want := m.OldAssetStamp
		if i == 1 {
			want = m.CurrentAssetStamp
		}
		if grantStamp(a) != want {
			return obs, errVersionRestore
		}
		pc, e := s.grantIdentity(a)
		if e != nil {
			return obs, e
		}
		rf, e := s.assetGrant.verifier.VerifySingleFile(ctx, a.RemoteID)
		if e != nil {
			return obs, e
		}
		if rf.IsDir || rf.Provider != a.Provider || rf.RemoteID != a.RemoteID || rf.ParentID == "" || rf.Path != a.RemotePath || rf.Name != filepath.Base(a.RemotePath) ||
			rf.SizeBytes != a.Size || rf.ProviderMeta["pickcode"] != pc {
			return obs, errVersionRestore
		}
		if i == 0 {
			obs.OldID = rf.RemoteID
			obs.OldParent = rf.ParentID
		} else {
			obs.CurrentID = rf.RemoteID
			obs.CurrentParent = rf.ParentID
		}
	}
	obs.SeenAt = time.Now().Unix()
	actor, _ := ctx.Value(consoleContextKey{}).(v6Session)
	obs.VerifiedBy = actor.Username
	return obs, nil
}
func (s *Server) versionInFlight(ctx context.Context, episode string) error {
	var busy bool
	e := s.store.Runtime.ReadDB().QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM acquisition_order WHERE canonical_episode_id=? AND (status NOT IN('succeeded','failed','cancelled') OR active_lock_key IS NOT NULL OR failure_code IN('unknown_remote','unknown_submission')))
 OR EXISTS(SELECT 1 FROM acquisition_order a JOIN order_transfer_link l ON l.order_id=a.id JOIN transfer_execution t ON t.id=l.transfer_id WHERE a.canonical_episode_id=? AND (t.state NOT IN('failed','cleaned','cancelled') OR t.error_code='unknown_remote'))`, episode, episode).Scan(&busy)
	if e != nil {
		return e
	}
	if busy {
		return errVersionBusy
	}
	return nil
}
func (s *Server) versionAliases(ctx context.Context, q versionQuery, m versionManifest) error {
	rows, e := q.QueryContext(ctx, "SELECT id,strm_path FROM media_asset WHERE id NOT IN(?,?) UNION ALL SELECT asset_id,strm_path FROM asset_delivery_receipt WHERE asset_id NOT IN(?,?)", m.Old.ID, m.Current.ID, m.Old.ID, m.Current.ID)
	if e != nil {
		return e
	}
	defer rows.Close()
	f, e := os.OpenRoot(m.Root)
	if e != nil {
		return errVersionRestore
	}
	defer f.Close()
	n := 0
	for rows.Next() {
		n++
		if n > scanLimit {
			return errVersionRestore
		}
		var id, p string
		if e = rows.Scan(&id, &p); e != nil {
			return e
		}
		if p == "" {
			continue
		}
		if !filepath.IsAbs(p) || filepath.Clean(p) != p {
			return errVersionRestore
		}
		if !inRoot(m.Root, p, false) {
			return errVersionRestore
		}
		if strings.EqualFold(p, m.Path) {
			return errVersionRestore
		}
		rel, e := filepath.Rel(m.Root, p)
		if e != nil {
			return errVersionRestore
		}
		var st os.FileInfo
		parent := "."
		for _, name := range strings.Split(rel, string(filepath.Separator)) {
			parent = filepath.Join(parent, name)
			st, e = f.Lstat(parent)
			if e != nil {
				break
			}
			if st.Mode()&os.ModeSymlink != 0 {
				return errVersionRestore
			}
		}
		if e == nil && inventoryInode(st) == m.CurrentStamp.File {
			return errVersionRestore
		}
		if e != nil && !errors.Is(e, os.ErrNotExist) {
			return errVersionRestore
		}
	}
	return rows.Err()
}

func (s *Server) versionPreviewManifest(ctx context.Context, oldID, curID string, rev, grantVer int) (versionManifest, error) {
	var m versionManifest
	q := s.store.Core.ReadDB()
	old, cur, e := s.versionPair(ctx, q, oldID, curID, rev)
	if e != nil {
		return m, e
	}
	g, e := s.checkAssetAuthorityForRestore(ctx, q, curID, grantVer)
	if e != nil {
		return m, e
	}
	root, ev, e := s.grantRoot(ctx, cur)
	if e != nil {
		return m, e
	}
	if _, e = s.versionOldBytes(old); e != nil {
		return m, e
	}
	if e = s.versionInFlight(ctx, old.EpisodeID); e != nil {
		return m, e
	}
	if root.Path != s.configuredLocalMediaRoot(ctx) {
		return m, errVersionRestore
	}
	rel, e := filepath.Rel(root.Path, cur.LocalPath)
	if e != nil {
		return m, e
	}
	f, e := strm.OpenQuarantine(root.Path, rel)
	if e != nil {
		return m, e
	}
	defer f.Close()
	stamp, e := f.Source()
	if e != nil || stamp.SHA != cur.ReceiptDigest || stamp.File != g.FileIdentity {
		return m, errVersionRestore
	}
	_, rs, e := s.versionRuleSet(ctx, q, old)
	if e != nil {
		return m, e
	}
	m = versionManifest{OldAssetStamp: grantStamp(old), CurrentAssetStamp: grantStamp(cur), Old: old, Current: cur, Grant: g, GrantVersion: grantVer, RecycleVersion: rev, RootID: root.ID, Root: root.Path, RootBinding: root.BindingVersion, Path: cur.LocalPath, Scan: ev.Complete.ID, RuleStamp: rs, CurrentStamp: stamp, OldDigest: old.ReceiptDigest}
	m.Old.Meta = ""
	m.Current.Meta = ""
	if e = s.versionAliases(ctx, q, m); e != nil {
		return m, e
	}
	return m, nil
}

// List projection is a cheap eligibility hint from the catalog only. It is
// never a positive proof of cloud presence or executable restore.
func (s *Server) addVersionRestoreChoice(ctx context.Context, item map[string]any, oldID string) {
	item["restoreReason"] = "缺少可核实的原始版本凭据，保留只读"
	if !s.grantReady() || s.assetGrant.verifier == nil {
		return
	}
	q := s.store.Core.ReadDB()
	old, e := s.readVersionAsset(ctx, q, oldID)
	if e != nil || old.Status != "replaced" {
		return
	}
	var id, currentPath string
	var grantVer int
	var st string
	var count int
	e = q.QueryRowContext(ctx, `SELECT count(*),COALESCE(min(b.id),''),COALESCE(min(b.remote_path),''),COALESCE(min(g.version),0),COALESCE(min(g.state),'') FROM media_asset b
 LEFT JOIN asset_authority g ON g.asset_id=b.id AND g.scope='restore_only' WHERE b.work_id=? AND b.episode_id=? AND b.status='active' AND b.strm_path=? AND b.remote_id<>?`,
		old.WorkID, old.EpisodeID, old.LocalPath, old.RemoteID).Scan(&count, &id, &currentPath, &grantVer, &st)
	if e != nil || count != 1 {
		return
	}
	cur, e := s.readVersionAsset(ctx, q, id)
	if e != nil {
		return
	}
	if _, e = s.grantIdentity(old); e != nil {
		return
	}
	if _, e = s.grantIdentity(cur); e != nil {
		return
	}
	can := st == "granted" && grantVer >= 2 && strm.HasDedicatedLease(s.configuredLocalMediaRoot(ctx))
	item["restoreChoice"] = map[string]any{"currentAssetId": id, "currentPath": currentPath, "grantVersion": grantVer, "grantState": st, "canPreview": can, "tmdbId": old.TMDB, "kind": old.Kind, "season": old.Season}
	switch {
	case st != "granted":
		item["restoreReason"] = "先在洗版中心核验并授权当前文件"
	case !can:
		item["restoreReason"] = "需要核实独占媒体目录"
	default:
		item["restoreReason"] = "可核验旧版；确认后仍会逐文件核对云端凭据"
	}
}
