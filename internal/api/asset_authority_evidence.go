package api

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/url"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
	"time"

	"automedia/internal/adapter/storage"
	"automedia/internal/proxy"
	"automedia/internal/storage/pathmap"
)

const assetGrantScope = "restore_only"
const grantPreviewTTL = 5 * time.Minute

type grantFileVerifier interface {
	VerifySingleFile(context.Context, string) (storage.RemoteFile, error)
}
type assetGrantRuntime struct {
	account, drive, keyPath string
	verifier                grantFileVerifier
}

// AttachAssetGrantRuntime uses the same immutable runtime account and client
// as the acquisition pipeline. Never construct an arbitrary per-request client.
func (s *Server) AttachAssetGrantRuntime(account, drive, keyPath string, verifier grantFileVerifier) {
	s.assetGrant = assetGrantRuntime{account, drive, keyPath, verifier}
}

type grantQuery interface {
	QueryRowContext(context.Context, string, ...any) *sql.Row
}

type grantAsset struct {
	ID, WorkID, EpisodeID, Provider, RemoteID, RemotePath, LocalPath, Meta, Status, Created, Updated, Kind, Title string
	TMDB, Season, Episode                                                                                         int
	Size                                                                                                          int64
	ReceiptPresent, ReceiptMatches                                                                                bool
	ReceiptDigest                                                                                                 string
	VersionCandidateDigest                                                                                        string `json:",omitempty"`
}

type grantSubject struct {
	AssetID, WorkID, EpisodeID, Provider, RemoteID, RemotePath, LocalPath, AccountBinding                     string
	RootID, RootPath, DirectoryID, ScanID, STRMDigest, FileIdentity, AssetStamp, EvidenceSource, RemoteParent string
	PickcodeDigest                                                                                            string
	RootBinding, TMDB, Season, Episode                                                                        int
	Size                                                                                                      int64
	VerifiedAt                                                                                                int64
}

func digestString(s string) string   { h := sha256.Sum256([]byte(s)); return hex.EncodeToString(h[:]) }
func grantDigest(v any) string       { raw, _ := json.Marshal(v); return digestString(string(raw)) }
func grantStamp(a grantAsset) string { return grantDigest(a) }

var errGrantEvidence = errors.New("文件身份尚未核实，请刷新盘点或核对原账户、文件及交付记录")
var errGrantProtected = errors.New("集数存在未解决历史凭据或文件归属冲突，已保留原文件")
var errGrantStale = errors.New("授权或文件证据已变化，请重新核对")
var errGrantNotReady = errors.New("原账户或签名凭据未就绪，无法安全核对")

func (s *Server) grantReady() bool {
	return s.assetGrant.account != "" && s.assetGrant.drive != "" && s.assetGrant.keyPath != "" && !s.isShadowMode()
}
func (s *Server) readGrantAsset(ctx context.Context, q grantQuery, id string) (a grantAsset, err error) {
	err = q.QueryRowContext(ctx, `SELECT a.id,a.work_id,a.episode_id,a.provider,a.remote_id,a.remote_path,a.strm_path,a.provider_meta_json,a.status,a.created_at,a.updated_at,
      w.media_type,w.title,w.primary_tmdb_id,e.season_number,e.episode_number,COALESCE(a.file_size_bytes,0),
      EXISTS(SELECT 1 FROM asset_delivery_receipt d WHERE d.asset_id=a.id),`+assetReceiptExistsSQL+`,
      COALESCE((SELECT d.strm_digest FROM asset_delivery_receipt d WHERE d.asset_id=a.id),'')
      FROM media_asset a JOIN media_episode e ON e.id=a.episode_id AND e.work_id=a.work_id JOIN media_work w ON w.id=a.work_id WHERE a.id=?`, id).
		Scan(&a.ID, &a.WorkID, &a.EpisodeID, &a.Provider, &a.RemoteID, &a.RemotePath, &a.LocalPath, &a.Meta, &a.Status, &a.Created, &a.Updated, &a.Kind, &a.Title, &a.TMDB, &a.Season, &a.Episode, &a.Size, &a.ReceiptPresent, &a.ReceiptMatches, &a.ReceiptDigest)
	if err != nil {
		return a, err
	}
	// Separate live ambiguous identity and immutable cross-episode evidence
	// from ordinary previous-version records. Grant cannot remove a hold.
	var conflict bool
	err = q.QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM historical_episode_protection h WHERE h.work_id=? AND (h.season_number=0 OR h.season_number=? AND h.episode_number=?))
        OR EXISTS(SELECT 1 FROM media_asset x WHERE id<>? AND ((status='active' AND (episode_id=? OR strm_path=?)) OR (provider=? AND remote_id=?)))
        OR EXISTS(SELECT 1 FROM asset_delivery_receipt d WHERE d.asset_id<>? AND (d.provider=? AND d.remote_id=? OR d.strm_path=?) AND (d.work_id<>? OR d.episode_id<>?))`,
		a.WorkID, a.Season, a.Episode, a.ID, a.EpisodeID, a.LocalPath, a.Provider, a.RemoteID, a.ID, a.Provider, a.RemoteID, a.LocalPath, a.WorkID, a.EpisodeID).Scan(&conflict)
	if err != nil {
		return a, err
	}
	if conflict {
		return a, errGrantProtected
	}
	if err = s.attachVersionCandidateEvidence(ctx, q, &a); err != nil {
		return a, err
	}

	if a.Status != "active" || a.Provider != "pan115" || a.TMDB <= 0 || a.RemoteID == "" || a.LocalPath == "" ||
		(a.Kind == "tv" && (a.Season <= 0 || a.Episode <= 0)) || (a.Kind == "movie" && (a.Season != 0 || a.Episode != 0)) ||
		(a.ReceiptPresent && !a.ReceiptMatches) {
		return a, errGrantEvidence
	}
	return a, nil
}

// A missing real remote ID or original account is not repaired through a
// claimed drive/pickcode. The migrated v6 asset primary key is not a fid.
func (s *Server) grantIdentity(a grantAsset) (pc string, err error) {
	if !s.grantReady() {
		return "", errGrantNotReady
	}
	var m map[string]string
	if json.Unmarshal([]byte(a.Meta), &m) != nil || m["delivery_account_binding"] == "" || m["delivery_account_binding"] != s.assetGrant.account || m["pickcode"] == "" {
		return "", errGrantNotReady
	}
	pc = m["pickcode"]
	if strings.ContainsAny(pc, "\n\r\x00") || strings.ContainsAny(a.RemotePath, "\\\n\r\x00") || !path.IsAbs(a.RemotePath) || path.Clean(a.RemotePath) != a.RemotePath {
		return "", errGrantEvidence
	}
	r, e := pathmap.NewResolver(pathmap.Config{CloudLibraryRoot: s.effectiveConfig.String("targetDir"), CloudTempRoot: s.effectiveConfig.String("tempDir"), LocalSTRMRoot: s.configuredLocalMediaRoot(context.Background())})
	if e != nil {
		return "", errGrantEvidence
	}
	if _, e = r.LocalBinding(a.RemotePath, a.LocalPath, a.TMDB); e != nil {
		return "", errGrantEvidence
	}
	if !isMediaOrSTRMFile(a.RemotePath) || strings.EqualFold(path.Ext(a.RemotePath), ".strm") {
		return "", errGrantEvidence
	}
	if !a.ReceiptPresent {
		// No receipt to attest to the episode association: require an exact
		// canonical work marker and one unambiguous season/episode token.
		marker := fmt.Sprintf("[tmdbid=%d]", a.TMDB)
		parts := strings.Split(a.RemotePath, "/")
		marked := false
		for _, p := range parts[:len(parts)-1] {
			if strings.HasSuffix(p, " "+marker) {
				marked = true
			}
		}
		if !marked || a.Size <= 0 || !regexp.MustCompile("^[0-9]{1,24}$").MatchString(a.RemoteID) {
			return "", errGrantEvidence
		}
		if a.Kind == "tv" {
			tokens := regexp.MustCompile("(?i)S[0-9]{1,4}E[0-9]{1,4}").FindAllString(path.Base(a.RemotePath), -1)
			if len(tokens) != 1 || !strings.EqualFold(tokens[0], fmt.Sprintf("S%02dE%02d", a.Season, a.Episode)) {
				return "", errGrantEvidence
			}
			// Reject ranges/suffix episodes not detected by the full token regex.
			stem := strings.TrimSuffix(path.Base(a.RemotePath), path.Ext(a.RemotePath))
			if regexp.MustCompile("(?i)S[0-9]+E[0-9]+[ ._-]*(?:E[0-9]+|-[0-9]+)").MatchString(stem) {
				return "", errGrantEvidence
			}
		}
	}
	return pc, nil
}

func (s *Server) grantRoot(ctx context.Context, a grantAsset) (persistedAssetRoot, rootEvidence, error) {
	var root persistedAssetRoot
	for _, r := range s.loadAssetRoots(ctx) {
		if inRoot(r.Path, a.LocalPath, false) {
			if root.ID != "" {
				return root, rootEvidence{}, errGrantEvidence
			}
			root = r
		}
	}
	if root.ID == "" {
		return root, rootEvidence{}, errGrantEvidence
	}
	ev := s.inventoryState(ctx, root)
	if !ev.Fresh {
		return root, ev, errGrantEvidence
	}
	return root, ev, nil
}

// A read-only proof captures bytes and identity from a stable pinned root.
// Permission to replace never follows from this observation alone.
type grantLocal struct {
	Digest, Identity, Directory string
	Size, Modified              int64
}

func readGrantLocal(root, filename string) (out grantLocal, rawText string, err error) {
	if !inRoot(root, filename, false) || filepath.Ext(filename) != ".strm" {
		return out, "", errGrantEvidence
	}
	dir, e := os.OpenRoot(root)
	if e != nil {
		return out, "", errGrantEvidence
	}
	defer dir.Close()
	initial, e := os.Lstat(root)
	if e != nil || !initial.IsDir() {
		return out, "", errGrantEvidence
	}
	bound, e := dir.Stat(".")
	if e != nil || !os.SameFile(initial, bound) {
		return out, "", errGrantEvidence
	}
	rel, e := filepath.Rel(root, filename)
	if e != nil {
		return out, "", errGrantEvidence
	}
	parent := "."
	for _, p := range strings.Split(filepath.Dir(rel), string(filepath.Separator)) {
		parent = filepath.Join(parent, p)
		fi, e := dir.Lstat(parent)
		if e != nil || !fi.IsDir() {
			return out, "", errGrantEvidence
		}
	}
	before, e := dir.Lstat(rel)
	if e != nil || !before.Mode().IsRegular() || before.Size() <= 0 || before.Size() > 65536 {
		return out, "", errGrantEvidence
	}
	st, ok := before.Sys().(*syscall.Stat_t)
	if !ok || st.Nlink != 1 {
		return out, "", errGrantEvidence
	}
	f, e := dir.OpenFile(rel, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if e != nil {
		return out, "", errGrantEvidence
	}
	defer f.Close()
	opened, e := f.Stat()
	if e != nil || !opened.Mode().IsRegular() || !os.SameFile(before, opened) {
		return out, "", errGrantEvidence
	}
	raw, e := io.ReadAll(io.LimitReader(f, 65537))
	if e != nil || len(raw) == 0 || len(raw) > 65536 {
		return out, "", errGrantEvidence
	}
	again, e := dir.Lstat(rel)
	after, ae := f.Stat()
	mount, me := os.Lstat(root)
	if e != nil || ae != nil || me != nil || !os.SameFile(before, again) || !os.SameFile(before, after) || !os.SameFile(initial, mount) ||
		before.Size() != again.Size() || before.Size() != after.Size() || before.Size() != int64(len(raw)) || !before.ModTime().Equal(again.ModTime()) || !before.ModTime().Equal(after.ModTime()) {
		return out, "", errGrantEvidence
	}
	st2, ok := again.Sys().(*syscall.Stat_t)
	if !ok || st2.Nlink != 1 {
		return out, "", errGrantEvidence
	}
	rootID, e := dirIdentity(root)
	if e != nil {
		return out, "", errGrantEvidence
	}
	out = grantLocal{Digest: digestString(string(raw)), Identity: fmt.Sprintf("%d:%d", st.Dev, st.Ino), Directory: rootID, Size: before.Size(), Modified: before.ModTime().UnixNano()}
	// The signed URL is verified as data, not opened.
	return out, string(raw), nil
}

func (s *Server) grantLocalProof(root persistedAssetRoot, a grantAsset, pc string) (grantLocal, error) {
	obs, payload, e := readGrantLocal(root.Path, a.LocalPath)
	if e != nil {
		return obs, errGrantEvidence
	}
	raw := strings.TrimSpace(payload)
	u, err := url.Parse(raw)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" || u.User != nil || u.Fragment != "" || u.Path != "/redirect" || strings.ContainsAny(raw, "\r\n") {
		return obs, errGrantEvidence
	}
	q, err := url.ParseQuery(u.RawQuery)
	if err != nil || len(q) != 4 {
		return obs, errGrantEvidence
	}
	for _, k := range []string{"path", "pickcode", "driveId", "sig"} {
		if len(q[k]) != 1 {
			return obs, errGrantEvidence
		}
	}
	key, err := proxy.LoadSigningKey(s.assetGrant.keyPath)
	if err != nil || q.Get("path") != a.RemotePath || q.Get("pickcode") != pc || q.Get("driveId") != s.assetGrant.drive ||
		!proxy.VerifyRedirectSignature(a.RemotePath, pc, s.assetGrant.drive, q.Get("sig"), key) {
		return obs, errGrantEvidence
	}
	if (a.ReceiptPresent && obs.Digest != a.ReceiptDigest) || (a.VersionCandidateDigest != "" && obs.Digest != a.VersionCandidateDigest) {
		return obs, errGrantEvidence
	}
	return obs, nil
}

func checkGrantScan(ctx context.Context, q grantQuery, sub grantSubject, obs grantLocal) error {
	var count int
	err := q.QueryRowContext(ctx, `SELECT count(*) FROM inventory_scan z JOIN inventory_file f ON f.scan_id=z.id AND f.root_id=z.root_id
      JOIN inventory_asset a ON a.scan_id=z.id AND a.root_id=z.root_id AND a.asset_id=?
      WHERE z.id=? AND z.root_id=? AND z.root_path=? AND z.binding=? AND z.status='published' AND z.directory_id=?
      AND z.id=(SELECT id FROM inventory_scan WHERE root_id=z.root_id ORDER BY started_at DESC,id DESC LIMIT 1)
      AND f.path=? AND f.size=? AND f.modified=? AND a.path=f.path AND a.state='present'`,
		sub.AssetID, sub.ScanID, sub.RootID, sub.RootPath, sub.RootBinding, sub.DirectoryID, sub.LocalPath, obs.Size, obs.Modified).Scan(&count)
	if err != nil {
		return err
	}
	if count != 1 || sub.DirectoryID != obs.Directory {
		return errGrantStale
	}
	// Recheck configured root binding in the same DB snapshot, including a
	// formerly implicit root replaced by an explicit registration.
	var raw string
	e := q.QueryRowContext(ctx, "SELECT value_json FROM app_config WHERE section='asset_roots' AND key=?", sub.RootID).Scan(&raw)
	if errors.Is(e, sql.ErrNoRows) && sub.RootID == "root_default" && sub.RootBinding == 1 {
		var n int
		if e = q.QueryRowContext(ctx, "SELECT count(*) FROM app_config WHERE section='asset_roots'").Scan(&n); e != nil {
			return e
		}
		if n == 0 {
			return nil
		}
	}
	var r persistedAssetRoot
	if e != nil || json.Unmarshal([]byte(raw), &r) != nil || r.ID != sub.RootID || r.Path != sub.RootPath || r.BindingVersion != sub.RootBinding {
		return errGrantStale
	}
	return nil
}

// checkAssetAuthorityForRestore is the narrow future consumer boundary.
// A caller must still separately verify the old version, both current provider
// files, a real version edge, a fresh single-operation confirmation, and its
// own execution/replace locks. It must call this for the expected current
// asset again at the mutation admission transaction. Not a write permission
// for automatic washing, retrieval, or recycling.
func (s *Server) checkAssetAuthorityForRestore(ctx context.Context, q grantQuery, id string, expected int) (grantSubject, error) {
	var sub grantSubject
	if !s.grantReady() {
		return sub, errGrantNotReady
	}
	version, state, digest, raw, _, err := grantVersion(ctx, q, id)
	if err != nil {
		return sub, err
	}
	if version != expected || state != "granted" || digestString(raw) != digest || json.Unmarshal([]byte(raw), &sub) != nil || sub.AssetID != id {
		return sub, errGrantStale
	}
	var valid bool
	err = q.QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM asset_authority_event WHERE asset_id=? AND version=? AND owner_id='console/singleton/1' AND verb='grant' AND state='granted' AND scope='restore_only' AND evidence_digest=? AND subject_json=?)`, id, expected, digest, raw).Scan(&valid)
	if err != nil {
		return sub, err
	}
	if !valid {
		return sub, errGrantStale
	}
	a, err := s.readGrantAsset(ctx, q, id)
	if err != nil {
		return sub, err
	}
	if grantStamp(a) != sub.AssetStamp || sub.AccountBinding != s.assetGrant.account {
		return sub, errGrantStale
	}
	pc, err := s.grantIdentity(a)
	if err != nil || digestString(pc) != sub.PickcodeDigest {
		return sub, errGrantStale
	}
	root, ev, err := s.grantRoot(ctx, a)
	if err != nil {
		return sub, err
	}
	if root.Path != sub.RootPath || root.ID != sub.RootID || root.BindingVersion != sub.RootBinding {
		return sub, errGrantStale
	}
	obs, err := s.grantLocalProof(root, a, pc)
	if err != nil {
		return sub, err
	}
	if obs.Digest != sub.STRMDigest || obs.Identity != sub.FileIdentity || obs.Directory != sub.DirectoryID {
		return sub, errGrantStale
	}
	// Newer complete observations of the same exact file don't revoke the
	// operator decision, but old scans cannot be used for a new restore.
	cur := sub
	cur.ScanID = ev.Complete.ID
	if err = checkGrantScan(ctx, q, cur, obs); err != nil {
		return sub, err
	}
	return sub, nil
}
