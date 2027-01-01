package api

import (
	"automedia/internal/adapter/strm"
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"syscall"
	"time"
)

// One immutable scan summary per attempt; retain a bounded history and the
// last complete filesystem manifest. Never change authoritative asset records.
const scanLimit = 200000

type diskStamp struct {
	size, mod int64
	id        string
}

func underSkipped(path, root string, skipped map[string]bool) bool {
	for p := path; inRoot(root, p, false); p = filepath.Dir(p) {
		if skipped[p] {
			return true
		}
	}
	return false
}

type rootEvidence struct {
	State, Health                string
	Fresh                        bool
	Last, Complete               persistedAssetScan
	Latest                       any
	Present, Missing, Unverified int
}

func dirIdentity(path string) (string, error) {
	info, err := os.Lstat(path)
	if err != nil || !info.IsDir() || info.Mode()&os.ModeSymlink != 0 {
		return "", fmt.Errorf("目录不可用")
	}
	st, ok := info.Sys().(*syscall.Stat_t)
	if !ok {
		return "", fmt.Errorf("无法核对目录标识")
	}
	return fmt.Sprintf("%d:%d", st.Dev, st.Ino), nil
}
func inRoot(base, p string, allowEqual bool) bool {
	if !filepath.IsAbs(base) || !filepath.IsAbs(p) || base == "/" || filepath.Clean(p) != p {
		return false
	}
	rel, err := filepath.Rel(base, p)
	return err == nil && (allowEqual || rel != ".") && rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator))
}
func (s *Server) inventoryDirectory(ctx context.Context, root persistedAssetRoot) (string, error) {
	base := s.configuredLocalMediaRoot(ctx)
	if !inRoot(base, root.Path, true) {
		return "", errors.New("目录不在当前媒体根下")
	}
	resolved, err := filepath.EvalSymlinks(root.Path)
	if err != nil {
		return "", errors.New("媒体目录不可访问")
	}
	canonical, err := filepath.EvalSymlinks(base)
	if err != nil || !inRoot(canonical, resolved, true) {
		return "", errors.New("媒体目录绑定已变化")
	}
	return dirIdentity(root.Path)
}

func (s *Server) inventoryHistory(ctx context.Context, id string, limit int) []persistedAssetScan {
	out := []persistedAssetScan{}
	if s.store == nil || s.store.Core == nil {
		return out
	}
	rows, err := s.store.Core.ReadDB().QueryContext(ctx, `SELECT id,status,started_at,completed_at,files,present,json_array_length(issues_json),reason FROM inventory_scan WHERE root_id=? ORDER BY started_at DESC,id DESC LIMIT ?`, id, limit)
	if err != nil {
		return out
	}
	defer rows.Close()
	for rows.Next() {
		var sc persistedAssetScan
		sc.RootID = id
		if rows.Scan(&sc.ID, &sc.Status, &sc.StartedAt, &sc.CompletedAt, &sc.FilesScanned, &sc.PresentCount, &sc.IssueCount, &sc.Reason) != nil {
			return []persistedAssetScan{}
		}
		out = append(out, sc)
	}
	return out
}
func (s *Server) inventoryState(ctx context.Context, root persistedAssetRoot) rootEvidence {
	ev := s.inventoryStateEvidence(ctx, root)
	if s.store != nil && s.store.Core != nil {
		var pending bool
		if e := s.store.Core.ReadDB().QueryRowContext(ctx, "SELECT EXISTS(SELECT 1 FROM asset_restore_operation WHERE root=? AND state IN('executing','review'))", root.Path).Scan(&pending); e != nil || pending {
			ev.Fresh = false
			ev.State = "stale"
			ev.Health = "unavailable"
		}
	}
	return ev
}
func (s *Server) inventoryStateEvidence(ctx context.Context, root persistedAssetRoot) rootEvidence {
	ev := rootEvidence{State: "unknown", Health: "initializing"}
	if s.store == nil || s.store.Core == nil {
		return ev
	}
	h := s.inventoryHistory(ctx, root.ID, 1)
	if len(h) == 0 {
		return ev
	}
	ev.Last = h[0]
	ev.Latest = h[0]
	var binding, missing int
	var path, did string
	err := s.store.Core.ReadDB().QueryRowContext(ctx, `SELECT id,completed_at,present,missing,root_path,binding,directory_id FROM inventory_scan WHERE root_id=? AND status='published' ORDER BY started_at DESC,id DESC LIMIT 1`, root.ID).Scan(&ev.Complete.ID, &ev.Complete.CompletedAt, &ev.Complete.PresentCount, &missing, &path, &binding, &did)
	ev.State = "stale"
	ev.Health = "unavailable"
	if err != nil || path != root.Path || binding != root.BindingVersion || ev.Last.ID != ev.Complete.ID {
		return ev
	}
	at, err := time.Parse(time.RFC3339Nano, ev.Complete.CompletedAt)
	if err != nil || time.Since(at) > 24*time.Hour {
		return ev
	}
	current, err := s.inventoryDirectory(ctx, root)
	if err != nil || current != did {
		return ev
	}
	ev.Fresh = true
	ev.State = "current"
	ev.Health = "healthy"
	ev.Present = ev.Complete.PresentCount
	ev.Missing = missing
	ev.Unverified = ev.Last.IssueCount - missing
	if ev.Last.IssueCount > 0 {
		ev.Health = "needs_review"
	}
	return ev
}
func (s *Server) runAssetRootScan(ctx context.Context, root persistedAssetRoot) (persistedAssetScan, []persistedAssetIssue, error) {
	scan := persistedAssetScan{ID: "scan_" + randomHex(8), RootID: root.ID, Status: "published", StartedAt: time.Now().UTC().Format(time.RFC3339Nano)}
	issues := []persistedAssetIssue{}
	files := map[string]diskStamp{}
	skipped := map[string]bool{}
	entries := 0
	if s.store == nil || s.store.Core == nil {
		return scan, nil, errors.New("库存存储未就绪")
	}
	did, walkErr := s.inventoryDirectory(ctx, root)
	if walkErr == nil {
		dir, err := os.OpenRoot(root.Path)
		if err != nil {
			walkErr = err
		} else {
			walkErr = fs.WalkDir(dir.FS(), ".", func(rel string, d fs.DirEntry, err error) error {
				if err != nil {
					return err
				}
				if err := ctx.Err(); err != nil {
					return err
				}
				if rel == strm.HeldDirectory && d.IsDir() {
					return fs.SkipDir
				}
				entries++
				if entries > scanLimit {
					return errors.New("单次目录扫描超过安全上限")
				}
				p := filepath.Join(root.Path, filepath.FromSlash(rel))
				if d.Type()&fs.ModeSymlink != 0 {
					skipped[p] = true
					return nil
				}
				if d.IsDir() || !isMediaOrSTRMFile(d.Name()) {
					return nil
				}
				st, err := d.Info()
				if err != nil {
					return err
				}
				if !st.Mode().IsRegular() {
					skipped[p] = true
					return nil
				}
				if len(files) >= scanLimit {
					return errors.New("单次目录扫描超过安全上限")
				}
				files[filepath.Join(root.Path, filepath.FromSlash(rel))] = diskStamp{st.Size(), st.ModTime().UnixNano(), inventoryInode(st)}
				return nil
			})
			dir.Close()
		}
	}
	if after, err := s.inventoryDirectory(ctx, root); walkErr == nil && (err != nil || after != did) {
		walkErr = errors.New("扫描中目录发生变化")
	}
	scan.CompletedAt = time.Now().UTC().Format(time.RFC3339Nano)
	// If a scan was interrupted, do not publish even a partial list.
	writeCtx := ctx
	if ctx.Err() != nil {
		var cancel context.CancelFunc
		writeCtx, cancel = context.WithTimeout(context.WithoutCancel(ctx), 3*time.Second)
		defer cancel()
	}
	err := s.store.Core.Write(writeCtx, func(c context.Context, tx *sql.Tx) error {
		if ctx.Err() != nil {
			walkErr = ctx.Err()
		}
		var priorTime, priorDir string
		err := tx.QueryRowContext(c, "SELECT started_at FROM inventory_scan WHERE root_id=? ORDER BY started_at DESC LIMIT 1", root.ID).Scan(&priorTime)
		if err != nil && err != sql.ErrNoRows {
			return err
		}
		var bound string
		bErr := tx.QueryRowContext(c, "SELECT value_json FROM app_config WHERE section='asset_roots' AND key=?", root.ID).Scan(&bound)
		if bErr != nil && bErr != sql.ErrNoRows {
			return bErr
		}
		var actual persistedAssetRoot
		if bErr == nil && (json.Unmarshal([]byte(bound), &actual) != nil || actual.Path != root.Path || actual.BindingVersion != root.BindingVersion) {
			return errors.New("盘点期间目录绑定已变化")
		}
		if bErr == sql.ErrNoRows && root.ID != "root_default" {
			return errors.New("目录绑定不存在")
		}
		if priorTime > scan.StartedAt {
			return errors.New("较新的盘点结果已保存")
		}
		err = tx.QueryRowContext(c, "SELECT directory_id FROM inventory_scan WHERE root_id=? AND binding=? AND root_path=? AND status='published' ORDER BY started_at DESC LIMIT 1", root.ID, root.BindingVersion, root.Path).Scan(&priorDir)
		if err != nil && err != sql.ErrNoRows {
			return err
		}
		if priorDir != "" && priorDir != did && walkErr == nil {
			walkErr = errors.New("目录挂载标识已变化，请核对")
		}
		missing := 0
		type evidence struct{ id, path, state string }
		var assets []evidence
		if walkErr == nil {
			rows, err := tx.QueryContext(c, `SELECT id,strm_path,count(*) OVER(PARTITION BY strm_path) FROM media_asset WHERE status='active' AND substr(strm_path,1,length(?))=?`, root.Path+"/", root.Path+"/")
			if err != nil {
				return err
			}
			for rows.Next() {
				var assetID, p string
				var pathMembers int
				if err = rows.Scan(&assetID, &p, &pathMembers); err != nil {
					rows.Close()
					return err
				}
				if !inRoot(root.Path, p, false) {
					continue
				}
				state := "present"
				if len(assets) >= scanLimit {
					walkErr = errors.New("登记项超过盘点上限")
					break
				}
				if pathMembers > 1 {
					state = "unverified"
					issues = append(issues, persistedAssetIssue{p, "identity_conflict"})
				} else if underSkipped(p, root.Path, skipped) {
					state = "unverified"
					issues = append(issues, persistedAssetIssue{p, "symlink_not_followed"})
				} else if f, ok := files[p]; ok && f.size == 0 {
					state = "unverified"
					issues = append(issues, persistedAssetIssue{p, "invalid_strm_content"})
				} else if f, ok := files[p]; ok && f.size > 0 {
					scan.PresentCount++
				} else {
					state = "missing_candidate"
					missing++
					issues = append(issues, persistedAssetIssue{p, "missing_on_disk"})
				}
				assets = append(assets, evidence{assetID, p, state})
			}
			err = rows.Err()
			rows.Close()
			if err != nil {
				return err
			}
			if len(files) == 0 && missing > 0 {
				walkErr = errors.New("目录为空且仍有登记资产，需核对挂载")
			}
		}
		if walkErr != nil {
			scan.Status = "failed"
			scan.Reason = "root_unverified"
			issues = []persistedAssetIssue{{root.Path, scan.Reason}}
			missing = 0
			scan.PresentCount = 0
		} else {
			scan.FilesScanned = len(files)
		}
		sort.Slice(issues, func(i, j int) bool { return issues[i].Path < issues[j].Path })
		scan.IssueCount = len(issues)
		raw, err := json.Marshal(issues)
		if err != nil {
			return err
		}
		if _, err = tx.ExecContext(c, `INSERT INTO inventory_scan(id,root_id,root_path,binding,started_at,completed_at,status,reason,directory_id,files,present,missing,issues_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)`, scan.ID, root.ID, root.Path, root.BindingVersion, scan.StartedAt, scan.CompletedAt, scan.Status, scan.Reason, did, scan.FilesScanned, scan.PresentCount, missing, string(raw)); err != nil {
			return err
		}
		if walkErr == nil {
			if _, err = tx.ExecContext(c, "DELETE FROM inventory_asset WHERE root_id=?", root.ID); err != nil {
				return err
			}
			as, err := tx.PrepareContext(c, "INSERT INTO inventory_asset(root_id,scan_id,asset_id,path,state) VALUES(?,?,?,?,?)")
			if err != nil {
				return err
			}
			defer as.Close()
			for _, a := range assets {
				if _, err = as.ExecContext(c, root.ID, scan.ID, a.id, a.path, a.state); err != nil {
					return err
				}
			}
			if _, err = tx.ExecContext(c, "DELETE FROM inventory_file WHERE root_id=?", root.ID); err != nil {
				return err
			}
			st, err := tx.PrepareContext(c, "INSERT INTO inventory_file(root_id,scan_id,path,size,modified) VALUES(?,?,?,?,?)")
			if err != nil {
				return err
			}
			defer st.Close()
			identity, err := tx.PrepareContext(c, "INSERT INTO strm_quarantine_scan(scan,path,file_id) VALUES(?,?,?)")
			if err != nil {
				return err
			}
			defer identity.Close()
			eligible := strm.HasDedicatedLease(root.Path)
			for p, f := range files {
				if eligible && f.id != "" && strings.EqualFold(filepath.Ext(p), ".strm") {
					if _, err = identity.ExecContext(c, scan.ID, p, f.id); err != nil {
						return err
					}
				}

				if _, err = st.ExecContext(c, root.ID, scan.ID, p, f.size, f.mod); err != nil {
					return err
				}
			}
		}
		_, err = tx.ExecContext(c, `DELETE FROM inventory_scan WHERE root_id=? AND id NOT IN(SELECT id FROM inventory_scan WHERE root_id=? ORDER BY started_at DESC LIMIT 20) AND id NOT IN (SELECT id FROM inventory_scan WHERE root_id=? AND status='published' ORDER BY started_at DESC LIMIT 1)`, root.ID, root.ID, root.ID)
		return err
	})
	if err != nil {
		return scan, issues, err
	}
	return scan, issues, walkErr
}

func (s *Server) inventoryRun(ctx context.Context, id string) (map[string]any, error) {
	roots := s.loadAssetRoots(ctx)
	if len(roots) == 0 {
		return nil, errors.New("媒体目录绑定不可读")
	}
	if id != "" {
		r, ok := s.findAssetRoot(ctx, id)
		if !ok {
			return nil, errors.New("目录已解除绑定")
		}
		roots = []persistedAssetRoot{r}
	}
	results := []string{}
	var files, present int
	var first error
	for _, r := range roots {
		scan, _, err := s.runAssetRootScan(ctx, r)
		results = append(results, scan.ID)
		if err != nil {
			if first == nil {
				first = err
			}
			continue
		}
		files += scan.FilesScanned
		present += scan.PresentCount
	}
	result := map[string]any{"scanIds": results, "filesScanned": files, "present": present, "readOnly": true}
	if id == "" && first == nil {
		preview, err := s.orphanPreview(ctx)
		if err != nil {
			return result, err
		}
		result["unregisteredSTRM"] = preview.Total
		result["previewState"] = preview.State
	}
	return result, first
}

func inventoryInode(i os.FileInfo) string {
	st, ok := i.Sys().(*syscall.Stat_t)
	if !ok {
		return ""
	}
	return fmt.Sprintf("%d:%d", st.Dev, st.Ino)
}
