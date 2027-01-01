package api

import (
	"automedia/internal/adapter/strm"
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"syscall"
)

// Scope the catalog before pagination. File presence is a separate, time-bound
// fact: a registry row (even active) is never a filesystem observation.
type scopedCatalog struct {
	db           *sql.DB
	prefix, scan string
	ev           rootEvidence
}

func (s *Server) scopedCatalog(ctx context.Context, r persistedAssetRoot) scopedCatalog {
	ev := s.inventoryState(ctx, r)
	scan := ""
	if ev.Fresh {
		scan = ev.Complete.ID
	}
	var rd *sql.DB
	if s.store != nil && s.store.Core != nil {
		rd = s.store.Core.ReadDB()
	}
	return scopedCatalog{rd, filepath.Clean(r.Path) + "/", scan, ev}
}

const scopedAssetCTE = `WITH media_asset AS (SELECT a.*, COALESCE(f.state,'unverified') AS observed FROM main.media_asset a
 LEFT JOIN inventory_asset f ON f.scan_id=? AND f.asset_id=a.id AND f.path=a.strm_path
 WHERE substr(a.strm_path,1,length(?))=? AND instr(a.strm_path,'/../')=0 AND instr(a.strm_path,'/./')=0 AND instr(a.strm_path,'//')=0) `

func (q scopedCatalog) args(args []any) []any {
	return append([]any{q.scan, q.prefix, q.prefix}, args...)
}
func (q scopedCatalog) QueryContext(ctx context.Context, s string, args ...any) (*sql.Rows, error) {
	return q.db.QueryContext(ctx, scopedAssetCTE+s, q.args(args)...)
}
func (q scopedCatalog) QueryRowContext(ctx context.Context, s string, args ...any) *sql.Row {
	return q.db.QueryRowContext(ctx, scopedAssetCTE+s, q.args(args)...)
}

type orphanPreview struct {
	Items           []map[string]any `json:"items"`
	Total           int              `json:"total"`
	ProtectedTotal  int              `json:"protectedTotal,omitempty"`
	State           string           `json:"state"`
	DeleteSupported bool             `json:"deleteSupported"`
	Truncated       bool             `json:"truncated"`
}

// Include immutable registered-version observations as protected provenance.
// The candidate table was introduced in a later migration; absence on a
// pre-candidate database is expected. A malformed table/query is not absence.
func candidateProtectedPaths(ctx context.Context, db *sql.DB, includeKind bool) (string, error) {
	var kind string
	e := db.QueryRowContext(ctx, "SELECT type FROM sqlite_schema WHERE name='version_candidate'").Scan(&kind)
	if e == sql.ErrNoRows {
		return "", nil
	}
	if e != nil {
		return "", e
	}
	if kind != "table" {
		return "", fmt.Errorf("invalid candidate provenance table")
	}
	if includeKind {
		return " UNION ALL SELECT strm_path,0 FROM version_candidate WHERE strm_path!=''", nil
	}
	return " UNION ALL SELECT strm_path FROM version_candidate", nil
}

func (s *Server) orphanPreview(ctx context.Context) (orphanPreview, error) {
	out := orphanPreview{Items: []map[string]any{}, State: "complete"}
	seen := map[string]bool{}
	if s.store == nil || s.store.Core == nil {
		out.State = "unverified"
		return out, nil
	}
	// Older paths may contain redundant '.' components. Do not call normalized
	// aliases or previously recycled/replaced assets unowned.
	protected := map[string]bool{}
	registered := map[string]bool{}
	db := s.store.Core.ReadDB()
	candidate, err := candidateProtectedPaths(ctx, db, true)
	if err != nil {
		return out, err
	}
	reg, err := db.QueryContext(ctx, `SELECT strm_path,1 FROM media_asset WHERE strm_path!=''
 UNION ALL SELECT strm_path,0 FROM asset_delivery_receipt WHERE strm_path!=''`+candidate)
	if err != nil {
		return out, err
	}
	for reg.Next() {
		var p string
		var current bool
		if err = reg.Scan(&p, &current); err != nil {
			reg.Close()
			return out, err
		}
		p = filepath.Clean(p)
		protected[p] = true
		if current {
			registered[p] = true
		}
		if len(protected) > scanLimit {
			reg.Close()
			out.State = "unverified"
			return out, nil
		}
	}
	err = reg.Err()
	reg.Close()
	if err != nil {
		return out, err
	}
	roots := s.loadAssetRoots(ctx)
	if len(roots) == 0 {
		out.State = "unverified"
		return out, nil
	}
	for _, r := range roots {
		ev := s.inventoryState(ctx, r)
		if !ev.Fresh {
			out.State = "unverified"
			continue
		}
		dir, err := os.OpenRoot(r.Path)
		if err != nil {
			out.State = "unverified"
			continue
		}
		orig, err := filepath.EvalSymlinks(r.Path)
		if err != nil {
			dir.Close()
			out.State = "unverified"
			continue
		}
		aliases := map[string]bool{}
		registeredAliases := map[string]bool{}
		for p := range protected {
			if !inRoot(r.Path, p, false) {
				continue
			}
			// Resolve registered aliases, never walk or open files at the target.
			resolved, e := filepath.EvalSymlinks(p)
			if e == nil && inRoot(orig, resolved, false) {
				aliases[resolved] = true
				if registered[p] {
					registeredAliases[resolved] = true
				}
			}
		}
		rows, err := s.store.Core.ReadDB().QueryContext(ctx, `SELECT path,size,modified FROM inventory_file WHERE scan_id=? AND lower(substr(path,-5))='.strm' ORDER BY path`, ev.Complete.ID)
		if err != nil {
			dir.Close()
			return out, err
		}
		for rows.Next() {
			var p string
			var sz, mt int64
			if err = rows.Scan(&p, &sz, &mt); err != nil {
				rows.Close()
				dir.Close()
				return out, err
			}
			if !inRoot(r.Path, p, false) || seen[p] {
				continue
			}
			if protected[p] {
				// A retained receipt protects the pathname even if no
				// current asset claims it. The old receipt does not prove
				// the present bytes are still the delivered ones.
				if !registered[p] {
					out.ProtectedTotal++
				}
				seen[p] = true
				continue
			}
			rel, err := filepath.Rel(r.Path, p)
			if err != nil {
				continue
			}
			candidate, ce := filepath.EvalSymlinks(p)
			if ce != nil || candidate != filepath.Join(orig, rel) {
				out.State = "unverified"
				continue
			}
			info, err := dir.Lstat(rel)
			if err != nil || !info.Mode().IsRegular() || info.Size() != sz || info.ModTime().UnixNano() != mt {
				out.State = "unverified"
				continue
			}
			st, ok := info.Sys().(*syscall.Stat_t)
			if aliases[candidate] {
				if !registeredAliases[candidate] {
					out.ProtectedTotal++
				}
				seen[p] = true
				continue
			}
			if !ok || st.Nlink > 1 {
				continue
			}
			if len(out.Items) < 500 {
				out.Items = append(out.Items, map[string]any{"itemId": digestConfig(ev.Complete.ID + "\x00" + p), "canPreview": !s.isShadowMode() && strm.HasDedicatedLease(r.Path), "path": p, "reason": "unregistered", "cloudPath": "", "detectedAt": ev.Complete.CompletedAt, "rootId": r.ID, "scanId": ev.Complete.ID})
			} else {
				out.Truncated = true
			}
			seen[p] = true
			out.Total++
		}
		err = rows.Err()
		rows.Close()
		dir.Close()
		if err != nil {
			return out, err
		}
	}
	return out, nil
}

// Only a complete, current scan supplies filesystem inventory. Catalog and
// historical holds stay untouched and never become permission to resubmit.
func (s *Server) subscriptionInventory(ctx context.Context) (string, string) {
	roots := s.loadAssetRoots(ctx)
	ids := []string{}
	state := "current"
	for _, r := range roots {
		ev := s.inventoryState(ctx, r)
		if !ev.Fresh {
			state = "unavailable"
			continue
		}
		ids = append(ids, ev.Complete.ID)
	}
	if len(roots) == 0 {
		state = "unavailable"
	}
	raw, _ := json.Marshal(ids)
	return state, string(raw)
}
func scanFailureSummary(err error, ok string) string {
	if err != nil {
		return fmt.Sprintf("盘点未完成：%s", strings.TrimSpace(err.Error()))
	}
	return ok
}

// Return -1 if catalog evidence falls outside this root, changed since the
// scan, or is explicitly uncertain. Do not convert that into a request to fill.
const episodeEvidenceSQL = `CASE
 WHEN EXISTS(SELECT 1 FROM media_asset a WHERE a.episode_id=e.id AND a.status='active' AND a.observed='present') THEN 1
 WHEN EXISTS(SELECT 1 FROM main.media_asset a WHERE a.episode_id=e.id AND a.status IN ('active','unverified','missing') AND NOT EXISTS(SELECT 1 FROM media_asset scoped WHERE scoped.id=a.id AND scoped.observed='missing_candidate')) THEN -1
 ELSE 0 END`
