package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"automedia/internal/adapter/strm"
)

const qp = "/api/v1/system/strm/orphans/quarantine"

var errQuarantine = errors.New("文件、目录或凭据已变化，未确认操作结果")

type qManifest struct {
	RootID  string           `json:"rootId"`
	Root    string           `json:"root"`
	Binding int              `json:"binding"`
	Scan    string           `json:"scanId"`
	Path    string           `json:"path"`
	Stamp   strm.Fingerprint `json:"stamp"`
}
type qRecord struct {
	ID                       string `json:"id"`
	State                    string `json:"state"`
	Digest                   string `json:"digest"`
	Path                     string `json:"path"`
	Expiry                   int64  `json:"expiresAt"`
	actor, principal, action string
	m                        qManifest
}

func (s *Server) registerQuarantineRoutes() {
	for route, h := range map[string]http.HandlerFunc{
		"GET " + qp: s.qList, "POST " + qp + "/preview": s.qPreview, "POST " + qp + "/{id}/confirm": s.qRun, "POST " + qp + "/{id}/restore-preview": s.qRestorePreview, "POST " + qp + "/{id}/restore": s.qRun, "POST " + qp + "/{id}/reconcile": s.qReconcile} {
		s.mux.HandleFunc(route, s.withV6Auth(h))
	}
}
func qError(w http.ResponseWriter, e error) {
	WriteJSON(w, 409, map[string]string{"detail": e.Error()})
}
func qStrict(w http.ResponseWriter, r *http.Request, v any) bool {
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4096))
	dec.DisallowUnknownFields()
	if e := dec.Decode(v); e != nil {
		WriteJSON(w, 400, map[string]string{"detail": "请选择一个文件并重新确认"})
		return false
	}
	var extra any
	if dec.Decode(&extra) != io.EOF {
		WriteJSON(w, 400, map[string]string{"detail": "请求包含多余数据"})
		return false
	}
	return true
}
func (s *Server) qAllowed(r *http.Request) bool {
	return s.v6 != nil && !s.v6.authDisabled && !s.isShadowMode() && s.store != nil && s.store.Core != nil && s.store.Runtime != nil && configOwner(r) != "" && consoleOwner(r) == consoleOwnerID
}
func (s *Server) qRoot(ctx context.Context, m qManifest, scan bool) error {
	roots := s.loadAssetRoots(ctx)
	// Multiple names for one mount, or overlapping registered roots, are ambiguous.
	if len(roots) != 1 {
		return errors.New("目录存在多个绑定，只能查看")
	}
	v := roots[0]
	if v.ID != m.RootID || v.Path != m.Root || v.BindingVersion != m.Binding || s.configuredLocalMediaRoot(ctx) != m.Root || !inRoot(m.Root, m.Path, false) {
		return errQuarantine
	}
	ev := s.inventoryState(ctx, v)
	completed, e := time.Parse(time.RFC3339Nano, ev.Complete.CompletedAt)
	age := time.Since(completed)
	if e != nil || age < 0 || age > 24*time.Hour || !ev.Fresh || ev.Last.IssueCount != 0 || scan && ev.Complete.ID != m.Scan {
		return errors.New("需要最新且完整的目录盘点")
	}
	if !strm.HasDedicatedLease(m.Root) {
		return strm.ErrNotPrivate
	}
	return nil
}
func (s *Server) qProtected(ctx context.Context, m qManifest, f *strm.QuarantineFS) error {
	var n int
	if e := s.store.Core.ReadDB().QueryRowContext(ctx, "SELECT EXISTS(SELECT 1 FROM historical_episode_protection)").Scan(&n); e != nil || n != 0 && !s.qDisjointCopy(ctx, m, f) {
		return errors.New("存在未关联到确切文件的历史保护记录，仅可查看")
	}
	if e := s.store.Runtime.ReadDB().QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM acquisition_order WHERE status NOT IN('succeeded','cancelled','failed') OR active_lock_key IS NOT NULL OR failure_code IN('unknown_remote','unknown_submission'))
 OR EXISTS(SELECT 1 FROM transfer_execution WHERE state NOT IN('failed','cleaned','cancelled'))
 OR EXISTS(SELECT 1 FROM job_run WHERE status IN ('running','queued') AND (job_kind LIKE '%import%' OR job_kind LIKE '%deliver%' OR job_kind LIKE '%transfer%' OR job_kind LIKE '%wash%' OR job_kind LIKE '%strm%' OR job_kind LIKE '%restore%'))`).Scan(&n); e != nil || n != 0 {
		return errors.New("仍有在途任务或结果未核实，未移动文件")
	}
	db := s.store.Core.ReadDB()
	candidate, e := candidateProtectedPaths(ctx, db, false)
	if e != nil {
		return errQuarantine
	}
	rows, e := db.QueryContext(ctx, "SELECT strm_path FROM media_asset UNION ALL SELECT strm_path FROM asset_delivery_receipt"+candidate)
	if e != nil {
		return errQuarantine
	}
	defer rows.Close()
	dir, e := os.OpenRoot(m.Root)
	if e != nil {
		return errQuarantine
	}
	defer dir.Close()
	for rows.Next() {
		var p string
		if rows.Scan(&p) != nil {
			return errQuarantine
		}
		if !filepath.IsAbs(p) || strings.EqualFold(filepath.Clean(p), m.Path) || filepath.Clean(p) != p {
			return errors.New("存在已登记、历史交付或不明确的文件路径")
		}
		// Compare physical identities too: case folding, Unicode normalization, and directory/symlink aliases.
		rel, e := filepath.Rel(m.Root, p)
		if e != nil || !filepath.IsLocal(rel) {
			return errQuarantine
		}
		var st os.FileInfo
		part := "."
		for _, name := range strings.Split(rel, string(filepath.Separator)) {
			part = filepath.Join(part, name)
			st, e = dir.Lstat(part)
			if e != nil {
				break
			}
			if st.Mode()&os.ModeSymlink != 0 {
				return errors.New("登记路径存在别名，不能排除共享文件")
			}
		}

		if e == nil {
			if inventoryInode(st) == m.Stamp.File {
				return errors.New("文件具有其他已登记或历史路径")
			}
		} else if !errors.Is(e, os.ErrNotExist) {
			return errQuarantine
		}
	}
	if rows.Err() != nil {
		return errQuarantine
	}
	return nil
}
func (s *Server) qCheck(ctx context.Context, m qManifest, scan bool, f *strm.QuarantineFS) error {
	if e := s.qRoot(ctx, m, scan); e != nil {
		return e
	}
	return s.qProtected(ctx, m, f)
}
func (s *Server) qLoad(r *http.Request) (qRecord, error) {
	var x qRecord
	var raw string
	x.ID = r.PathValue("id")
	if !s.qAllowed(r) || len(x.ID) != 32 {
		return x, errQuarantine
	}
	e := s.store.Core.ReadDB().QueryRowContext(r.Context(), "SELECT actor,principal,path,state,digest,expiry,manifest,action FROM strm_quarantine WHERE id=? AND owner_id=?", x.ID, consoleOwner(r)).Scan(&x.actor, &x.principal, &x.Path, &x.State, &x.Digest, &x.Expiry, &raw, &x.action)
	if e != nil || json.Unmarshal([]byte(raw), &x.m) != nil || x.Path != x.m.Path || digestConfig(raw) != x.Digest {
		return x, errQuarantine
	}
	return x, nil
}
func (s *Server) qPreview(w http.ResponseWriter, r *http.Request) {
	var req struct {
		RootID string `json:"rootId"`
		ScanID string `json:"scanId"`
		ItemID string `json:"itemId"`
	}
	if !qStrict(w, r, &req) {
		return
	}
	if !s.qAllowed(r) || req.ItemID == "" {
		qError(w, strm.ErrNotPrivate)
		return
	}
	ctx := r.Context()
	root, ok := s.findAssetRoot(ctx, req.RootID)
	if !ok {
		qError(w, errQuarantine)
		return
	}
	x := qRecord{ID: randomHex(16), State: "preview", actor: consolePrincipal(r).Username, principal: configOwner(r), Expiry: time.Now().Add(5 * time.Minute).Unix()}
	// Resolve an exact opaque ID from the visible bounded list, never a client pathname.
	prev, e := s.orphanPreview(ctx)
	if e != nil || prev.State != "complete" {
		qError(w, errQuarantine)
		return
	}
	for _, i := range prev.Items {
		if i["itemId"] == req.ItemID && i["scanId"] == req.ScanID && i["rootId"] == req.RootID {
			x.Path, _ = i["path"].(string)
			break
		}
	}
	m := qManifest{RootID: req.RootID, Root: root.Path, Binding: root.BindingVersion, Scan: req.ScanID, Path: x.Path}
	if e = s.qRoot(ctx, m, true); e != nil {
		qError(w, e)
		return
	}
	rel, e := filepath.Rel(m.Root, m.Path)
	if e != nil {
		qError(w, errQuarantine)
		return
	}
	fs, e := strm.OpenQuarantine(m.Root, rel)
	if e != nil {
		qError(w, strm.ErrNotPrivate)
		return
	}
	defer fs.Close()
	m.Stamp, e = fs.Source()
	if e != nil {
		qError(w, errQuarantine)
		return
	}
	var n int
	e = s.store.Core.ReadDB().QueryRowContext(ctx, `SELECT COUNT(*) FROM inventory_file f JOIN strm_quarantine_scan i ON i.scan=f.scan_id AND i.path=f.path JOIN inventory_scan s ON s.id=f.scan_id
 WHERE f.root_id=? AND f.path=? AND f.scan_id=? AND f.size=? AND f.modified=? AND i.file_id=? AND s.directory_id=?`, m.RootID, m.Path, m.Scan, m.Stamp.Bytes, m.Stamp.MTime, m.Stamp.File, m.Stamp.Root).Scan(&n)
	if e != nil || n != 1 {
		qError(w, errQuarantine)
		return
	}
	if e = s.qCheck(ctx, m, true, fs); e != nil {
		qError(w, e)
		return
	}
	raw, _ := json.Marshal(m)
	x.Digest = digestConfig(string(raw))
	e = s.store.Core.Write(ctx, func(c context.Context, t *sql.Tx) error {
		if !consoleOwnerCurrent(c, t) {
			return errQuarantine
		}
		now := time.Now().Unix()
		_, e := t.ExecContext(c, "DELETE FROM strm_quarantine WHERE state='preview' AND expiry<?", now)
		if e != nil {
			return e
		}
		var cnt int
		if e = t.QueryRowContext(c, "SELECT COUNT(*) FROM strm_quarantine WHERE state='preview'").Scan(&cnt); e != nil || cnt >= 128 {
			return errQuarantine
		}
		_, e = t.ExecContext(c, "INSERT INTO strm_quarantine(id,actor,principal,owner_id,root,path,manifest,digest,state,expiry,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?)", x.ID, x.actor, x.principal, consoleOwner(r), m.Root, m.Path, string(raw), x.Digest, x.State, x.Expiry, now)
		return e
	})
	if e != nil {
		qError(w, errQuarantine)
		return
	}
	WriteJSON(w, 200, x)
}
func (s *Server) qList(w http.ResponseWriter, r *http.Request) {
	items := []qRecord{}
	if !s.qAllowed(r) {
		qError(w, errQuarantine)
		return
	}
	cut := int64(1 << 62)
	last := ""
	if cursor := r.URL.Query().Get("cursor"); cursor != "" {
		a, b, ok := strings.Cut(cursor, ":")
		v, e := strconv.ParseInt(a, 10, 64)
		if !ok || e != nil || v < 0 || len(b) != 32 {
			WriteJSON(w, 400, map[string]string{"detail": "分页位置无效"})
			return
		}
		cut, last = v, b
	}
	rows, e := s.store.Core.ReadDB().QueryContext(r.Context(), "SELECT id,state,digest,path,expiry,updated FROM strm_quarantine WHERE owner_id=? AND state!='preview' AND (updated<? OR (updated=? AND id<?)) ORDER BY updated DESC,id DESC LIMIT 51", consoleOwner(r), cut, cut, last)
	if e != nil {
		qError(w, errQuarantine)
		return
	}
	defer rows.Close()
	next, edge := "", ""
	for rows.Next() {
		var x qRecord
		var updated int64
		if len(items) == 50 {
			next = edge
			break
		}
		if rows.Scan(&x.ID, &x.State, &x.Digest, &x.Path, &x.Expiry, &updated) != nil {
			qError(w, errQuarantine)
			return
		}
		edge = fmt.Sprintf("%d:%s", updated, x.ID)
		items = append(items, x)
	}
	if rows.Err() != nil {
		qError(w, errQuarantine)
		return
	}
	WriteJSON(w, 200, map[string]any{"items": items, "nextCursor": next})
}

// Unresolved legacy holds have no local pathname. A filename guess never
// proves disjointness. One exception: a separate byte-identical copy of a
// live, uniquely receipted canonical pointer for a work with *no* holds.
// The canonical copy must still exist and cannot itself be selected.
func (s *Server) qDisjointCopy(ctx context.Context, m qManifest, fs *strm.QuarantineFS) bool {
	db := s.store.Core.ReadDB()
	var path string
	e := db.QueryRowContext(ctx, `SELECT r.strm_path FROM asset_delivery_receipt r JOIN media_asset a ON a.id=r.asset_id
 JOIN media_episode e ON e.id=r.episode_id AND e.work_id=r.work_id
 WHERE r.strm_digest=? AND r.account_binding!='' AND r.work_id=a.work_id AND r.episode_id=a.episode_id
 AND r.remote_id=a.remote_id AND r.remote_path=a.remote_path AND r.provider=a.provider AND a.status='active'
 AND r.strm_path=a.strm_path AND r.strm_path!=? AND json_valid(a.provider_meta_json)
 AND json_extract(a.provider_meta_json,'$.delivery_account_binding')=r.account_binding
 AND json_extract(a.provider_meta_json,'$.transfer_id')=r.transfer_id AND json_extract(a.provider_meta_json,'$.order_id')=r.order_id
 AND NOT EXISTS(SELECT 1 FROM historical_episode_protection h WHERE h.work_id=r.work_id)
 AND NOT EXISTS(SELECT 1 FROM asset_delivery_receipt other WHERE other.strm_digest=r.strm_digest AND other.asset_id!=r.asset_id)
 AND NOT EXISTS(SELECT 1 FROM media_asset other WHERE other.id!=a.id AND (other.strm_path=a.strm_path OR (other.remote_id=a.remote_id AND other.provider=a.provider)))`, m.Stamp.SHA, m.Path).Scan(&path)
	if e != nil || !inRoot(m.Root, path, false) {
		return false
	}
	rel, e := filepath.Rel(m.Root, path)
	return e == nil && fs.VerifiedCopy(rel, m.Stamp.SHA, m.Stamp.File)
}
