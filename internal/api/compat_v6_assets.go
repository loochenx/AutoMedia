package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"io/fs"
	"net/http"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"time"
)

type persistedAssetRoot struct {
	ID              string `json:"id"`
	Path            string `json:"path"`
	BindingVersion  int    `json:"bindingVersion"`
	Health          string `json:"health"`
	InventoryState  string `json:"inventoryState"`
	PublishedScanID string `json:"publishedScanId"`
	LastCompleteAt  string `json:"lastCompleteAt"`
	IssueCount      int    `json:"issueCount"`
	MissingCount    int    `json:"missingCount"`
	CreatedAt       string `json:"createdAt"`
	UpdatedAt       string `json:"updatedAt"`
}

type persistedAssetScan struct {
	ID            string `json:"id"`
	RootID        string `json:"rootId"`
	Status        string `json:"status"`
	StartedAt     string `json:"startedAt"`
	CompletedAt   string `json:"completedAt"`
	FilesScanned  int    `json:"filesScanned"`
	PresentCount  int    `json:"presentCount"`
	IssueCount    int    `json:"issueCount"`
	Reason        string `json:"reason,omitempty"`
}

type persistedAssetIssue struct {
	Path   string `json:"path"`
	Reason string `json:"reason"`
}

type persistedVideoSizeReport struct {
	JobID      string           `json:"jobId"`
	RootID     string           `json:"rootId"`
	State      string           `json:"state"`
	Total      int              `json:"total"`
	TotalBytes int64            `json:"totalBytes"`
	Items      []map[string]any `json:"items"`
	CreatedAt  string           `json:"createdAt"`
}

func (s *Server) registerV6AssetRoutes() {
	s.mux.HandleFunc("GET /api/v1/assets/overview", s.withV6Auth(s.handleV6AssetsOverview))
	s.mux.HandleFunc("POST /api/v1/assets/register", s.withV6Auth(s.handleV6AssetsRegister))
	s.mux.HandleFunc("GET /api/v1/assets/roots", s.withV6Auth(s.handleV6AssetRootsList))
	s.mux.HandleFunc("POST /api/v1/assets/roots/{id}/scan", s.withV6Auth(s.handleV6AssetRootScan))
	s.mux.HandleFunc("GET /api/v1/assets/roots/{id}/scans", s.withV6Auth(s.handleV6AssetRootScans))
	s.mux.HandleFunc("GET /api/v1/assets/roots/{id}/assets", s.withV6Auth(s.handleV6AssetRootAssets))
	s.mux.HandleFunc("PUT /api/v1/assets/roots/{id}/schedule", s.withV6Auth(s.handleV6AssetRootSchedule))
	s.mux.HandleFunc("GET /api/v1/assets/roots/{root_id}/library", s.withV6Auth(s.handleV6AssetRootLibrary))
	s.mux.HandleFunc("GET /api/v1/assets/roots/{root_id}/library/stats", s.withV6Auth(s.handleV6AssetRootLibraryStats))
	s.mux.HandleFunc("GET /api/v1/assets/roots/{root_id}/library/preview", s.withV6Auth(s.handleV6AssetRootLibraryPreview))
	s.mux.HandleFunc("GET /api/v1/assets/roots/{root_id}/reconciliation-preview", s.withV6Auth(s.handleV6AssetReconciliationPreview))
	s.mux.HandleFunc("GET /api/v1/assets/roots/{root_id}/library/tv/{tmdb_id}/episodes", s.withV6Auth(s.handleV6AssetRootTVEpisodes))
	s.mux.HandleFunc("GET /api/v1/assets/roots/{root_id}/library/{kind}/{tmdb_id}/files", s.withV6Auth(s.handleV6AssetRootWorkFiles))
	s.mux.HandleFunc("POST /api/v1/assets/roots/{root_id}/video-sizes", s.withV6Auth(s.handleV6AssetVideoSizesStart))
	s.mux.HandleFunc("GET /api/v1/assets/roots/{root_id}/video-sizes/{job_id}", s.withV6Auth(s.handleV6AssetVideoSizesReport))
	s.mux.HandleFunc("GET /api/v1/assets/scans/{id}/issues", s.withV6Auth(s.handleV6AssetScanIssues))
	// Disambiguate GET /api/v1/assets/roots/{root_id} vs /{id}/versions vs /{asset_id}/poster
	s.mux.HandleFunc("GET /api/v1/assets/{seg1}/{seg2}", s.withV6Auth(s.handleV6AssetTwoSegmentDispatch))
}

func (s *Server) handleV6AssetTwoSegmentDispatch(w http.ResponseWriter, r *http.Request) {
	seg1 := strings.TrimSpace(r.PathValue("seg1"))
	seg2 := strings.TrimSpace(r.PathValue("seg2"))
	switch {
	case seg1 == "roots":
		r.SetPathValue("root_id", seg2)
		s.handleV6AssetRootDetail(w, r)
	case seg2 == "versions":
		r.SetPathValue("id", seg1)
		s.handleV6AssetVersions(w, r)
	case seg2 == "poster":
		r.SetPathValue("asset_id", seg1)
		s.handleV6AssetPoster(w, r)
	default:
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "资产资源不存在"})
	}
}

func (s *Server) configuredLocalMediaRoot(ctx context.Context) string {
	if s.store != nil && s.store.Core != nil {
		cfg := s.loadPersistedSettings(ctx)
		if p := strings.TrimSpace(cfg.LocalMediaRoot); p != "" {
			return filepath.Clean(p)
		}
	}
	if env := strings.TrimSpace(os.Getenv("AUTOMEDIA_LOCAL_MEDIA_ROOT")); env != "" {
		return filepath.Clean(env)
	}
	return "/Media"
}

func (s *Server) loadAssetRoots(ctx context.Context) []persistedAssetRoot {
	out := make([]persistedAssetRoot, 0)
	if s.store != nil && s.store.Core != nil {
		rows, err := s.store.Core.ReadDB().QueryContext(ctx,
			`SELECT value_json FROM app_config WHERE section = 'asset_roots' ORDER BY updated_at ASC, key ASC`,
		)
		if err == nil {
			defer rows.Close()
			for rows.Next() {
				var raw string
				if rows.Scan(&raw) == nil {
					var root persistedAssetRoot
					if json.Unmarshal([]byte(raw), &root) == nil && root.ID != "" {
						out = append(out, root)
					}
				}
			}
		}
	}
	if len(out) == 0 {
		now := time.Now().UTC().Format(time.RFC3339)
		out = append(out, persistedAssetRoot{
			ID:              "root_default",
			Path:            s.configuredLocalMediaRoot(ctx),
			BindingVersion:  1,
			Health:          "healthy",
			InventoryState:  "current",
			PublishedScanID: "scan_v7_default",
			LastCompleteAt:  now,
			CreatedAt:       now,
			UpdatedAt:       now,
		})
	}
	return out
}

func (s *Server) findAssetRoot(ctx context.Context, rootID string) (persistedAssetRoot, bool) {
	for _, r := range s.loadAssetRoots(ctx) {
		if r.ID == rootID {
			return r, true
		}
	}
	return persistedAssetRoot{}, false
}

func (s *Server) saveAssetRoot(ctx context.Context, root persistedAssetRoot) error {
	if s.store == nil || s.store.Core == nil {
		return fmt.Errorf("core store unavailable")
	}
	raw, _ := json.Marshal(root)
	return s.store.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(wctx, `
			INSERT INTO app_config (section, key, value_json, updated_at)
			VALUES ('asset_roots', ?, ?, ?)
			ON CONFLICT(section, key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
		`, root.ID, string(raw), root.UpdatedAt)
		return err
	})
}

func (s *Server) loadAssetRootScheduleEnabled(ctx context.Context, rootID string) bool {
	if s.store == nil || s.store.Core == nil {
		return false
	}
	var raw string
	if s.store.Core.ReadDB().QueryRowContext(ctx,
		`SELECT value_json FROM app_config WHERE section = 'inventory_schedule' AND key = ?`, rootID,
	).Scan(&raw) == nil && raw != "" {
		var cfg struct {
			Enabled bool `json:"enabled"`
		}
		if json.Unmarshal([]byte(raw), &cfg) == nil {
			return cfg.Enabled
		}
	}
	return false
}

func (s *Server) loadAssetScansForRoot(ctx context.Context, rootID string, limit int) []persistedAssetScan {
	out := make([]persistedAssetScan, 0)
	if s.store != nil && s.store.Core != nil {
		rows, err := s.store.Core.ReadDB().QueryContext(ctx,
			`SELECT value_json FROM app_config WHERE section = 'asset_scans' AND key LIKE ? ORDER BY updated_at DESC LIMIT ?`,
			rootID+":%", limit,
		)
		if err == nil {
			defer rows.Close()
			for rows.Next() {
				var raw string
				if rows.Scan(&raw) == nil {
					var sc persistedAssetScan
					if json.Unmarshal([]byte(raw), &sc) == nil && sc.ID != "" {
						out = append(out, sc)
					}
				}
			}
		}
	}
	return out
}

func (s *Server) formatInventoryRoot(ctx context.Context, root persistedAssetRoot) map[string]any {
	var present, missingConfirmed int
	if s.store != nil && s.store.Core != nil {
		_ = s.store.Core.ReadDB().QueryRowContext(ctx, `SELECT COUNT(*) FROM media_asset WHERE status = 'active'`).Scan(&present)
		_ = s.store.Core.ReadDB().QueryRowContext(ctx, `SELECT COUNT(*) FROM media_asset WHERE status = 'missing'`).Scan(&missingConfirmed)
	}
	schedEnabled := s.loadAssetRootScheduleEnabled(ctx, root.ID)
	scans := s.loadAssetScansForRoot(ctx, root.ID, 1)
	latestScan := map[string]any{
		"id":        root.PublishedScanID,
		"status":    "completed",
		"startedAt": root.LastCompleteAt,
	}
	if len(scans) > 0 {
		latestScan = map[string]any{
			"id":          scans[0].ID,
			"status":      scans[0].Status,
			"startedAt":   scans[0].StartedAt,
			"completedAt": scans[0].CompletedAt,
		}
	}
	health := root.Health
	if health == "" {
		health = "healthy"
	}
	invState := root.InventoryState
	if invState == "" {
		invState = "current"
	}
	return map[string]any{
		"id":               root.ID,
		"path":             root.Path,
		"bindingVersion":   root.BindingVersion,
		"health":           health,
		"inventoryState":   invState,
		"isFresh":          true,
		"lastCompleteAt":   root.LastCompleteAt,
		"publishedScanId":  root.PublishedScanID,
		"issueCount":       root.IssueCount,
		"quarantinedCount": 0,
		"counts": map[string]int{
			"present":          present,
			"missingCandidate": root.MissingCount,
			"missingConfirmed": missingConfirmed,
		},
		"localChanges": map[string]any{
			"pendingCount":    0,
			"recentConflicts": []any{},
		},
		"latestScan": latestScan,
		"schedule": map[string]any{
			"enabled":         schedEnabled,
			"intervalSeconds": 900,
			"nextScanAt":      nextRunPreview("*/15 * * * *", schedEnabled),
		},
	}
}

func isMediaOrSTRMFile(name string) bool {
	ext := strings.ToLower(filepath.Ext(name))
	switch ext {
	case ".strm", ".mkv", ".mp4", ".avi", ".mov", ".ts", ".m2ts", ".flv", ".wmv", ".iso":
		return true
	default:
		return false
	}
}

func (s *Server) runAssetRootScan(ctx context.Context, root persistedAssetRoot) (persistedAssetScan, []persistedAssetIssue) {
	now := time.Now().UTC().Format(time.RFC3339)
	scan := persistedAssetScan{
		ID:        "scan_" + randomHex(8),
		RootID:    root.ID,
		Status:    "completed",
		StartedAt: now,
	}
	issues := make([]persistedAssetIssue, 0)

	// Walk local directory if it exists on disk
	if info, err := os.Stat(root.Path); err == nil && info.IsDir() {
		diskFiles := make(map[string]bool)
		_ = filepath.WalkDir(root.Path, func(p string, d fs.DirEntry, walkErr error) error {
			if walkErr != nil {
				issues = append(issues, persistedAssetIssue{Path: p, Reason: "read_error"})
				return nil
			}
			if d.IsDir() {
				if strings.HasPrefix(d.Name(), ".") && p != root.Path {
					return filepath.SkipDir
				}
				return nil
			}
			if isMediaOrSTRMFile(d.Name()) {
				scan.FilesScanned++
				diskFiles[filepath.Clean(p)] = true
			}
			return nil
		})
		// Cross-check active STRM paths under this root
		if s.store != nil && s.store.Core != nil {
			rows, qErr := s.store.Core.ReadDB().QueryContext(ctx,
				`SELECT strm_path FROM media_asset WHERE status = 'active' AND strm_path != '' LIMIT 5000`,
			)
			if qErr == nil {
				defer rows.Close()
				cleanRoot := filepath.Clean(root.Path)
				for rows.Next() {
					var sp string
					if rows.Scan(&sp) != nil {
						continue
					}
					cp := filepath.Clean(sp)
					if strings.HasPrefix(cp, cleanRoot+string(filepath.Separator)) {
						if !diskFiles[cp] {
							issues = append(issues, persistedAssetIssue{Path: cp, Reason: "missing_on_disk"})
						}
					}
				}
			}
		}
	}

	var present int
	if s.store != nil && s.store.Core != nil {
		_ = s.store.Core.ReadDB().QueryRowContext(ctx, `SELECT COUNT(*) FROM media_asset WHERE status = 'active'`).Scan(&present)
	}
	scan.PresentCount = present
	scan.IssueCount = len(issues)
	scan.CompletedAt = time.Now().UTC().Format(time.RFC3339)

	// Persist scan record, issues, and updated root
	if s.store != nil && s.store.Core != nil {
		scanRaw, _ := json.Marshal(scan)
		issuesRaw, _ := json.Marshal(issues)
		_ = s.store.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
			if _, err := tx.ExecContext(wctx, `
				INSERT INTO app_config (section, key, value_json, updated_at)
				VALUES ('asset_scans', ?, ?, ?)
				ON CONFLICT(section, key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
			`, root.ID+":"+scan.ID, string(scanRaw), scan.CompletedAt); err != nil {
				return err
			}
			_, err := tx.ExecContext(wctx, `
				INSERT INTO app_config (section, key, value_json, updated_at)
				VALUES ('asset_scan_issues', ?, ?, ?)
				ON CONFLICT(section, key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
			`, scan.ID, string(issuesRaw), scan.CompletedAt)
			return err
		})
	}

	root.PublishedScanID = scan.ID
	root.LastCompleteAt = scan.CompletedAt
	root.IssueCount = len(issues)
	root.MissingCount = len(issues)
	root.Health = "healthy"
	if len(issues) > 0 {
		root.Health = "degraded"
	}
	root.UpdatedAt = scan.CompletedAt
	_ = s.saveAssetRoot(ctx, root)

	return scan, issues
}

// GET /api/v1/assets/overview
func (s *Server) handleV6AssetsOverview(w http.ResponseWriter, r *http.Request) {
	configured := s.configuredLocalMediaRoot(r.Context())
	roots := s.loadAssetRoots(r.Context())
	rootViews := make([]map[string]any, 0, len(roots))
	for _, root := range roots {
		rootViews = append(rootViews, s.formatInventoryRoot(r.Context(), root))
	}

	activeJobs := make([]map[string]any, 0)
	recentJobs := make([]map[string]any, 0)
	if s.store != nil && s.store.Runtime != nil {
		rows, err := s.store.Runtime.ReadDB().QueryContext(r.Context(), `
			SELECT id, job_kind, status, COALESCE(payload_json, '{}'), COALESCE(last_error, '')
			FROM job_run
			WHERE job_kind IN ('asset_root_register', 'asset_inventory_scan', 'library_scan')
			ORDER BY created_at DESC
			LIMIT 20
		`)
		if err == nil {
			defer rows.Close()
			for rows.Next() {
				var id, kind, status, payloadJSON, lastErr string
				if rows.Scan(&id, &kind, &status, &payloadJSON, &lastErr) != nil {
					continue
				}
				var payload map[string]any
				_ = json.Unmarshal([]byte(payloadJSON), &payload)
				targetID := "root_default"
				if tid, ok := payload["targetId"].(string); ok && tid != "" {
					targetID = tid
				}
				entry := map[string]any{
					"id":          id,
					"kind":        kind,
					"state":       status,
					"targetId":    targetID,
					"failureCode": emptyToNil(lastErr),
				}
				recentJobs = append(recentJobs, entry)
				if status == "queued" || status == "running" {
					activeJobs = append(activeJobs, entry)
				}
			}
		}
	}

	WriteJSON(w, http.StatusOK, map[string]any{
		"configuredPath":    configured,
		"inventorySource":   "filesystem",
		"mode":              "filesystem",
		"automationEnabled": !s.isShadowMode(),
		"activeJobs":        activeJobs,
		"recentJobs":        recentJobs,
		"roots":             rootViews,
	})
}

// POST /api/v1/assets/register
func (s *Server) handleV6AssetsRegister(w http.ResponseWriter, r *http.Request) {
	if s.isShadowMode() {
		WriteJSON(w, http.StatusConflict, map[string]string{
			"detail": "影子只读模式已保护：登记媒体目录需写入目录标识，当前实例已禁用",
		})
		return
	}
	var req struct {
		ConfiguredPath string `json:"configuredPath"`
		MountConfirmed bool   `json:"mountConfirmed"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "目录登记参数无效"})
		return
	}
	configured := s.configuredLocalMediaRoot(r.Context())
	if filepath.Clean(strings.TrimSpace(req.ConfiguredPath)) != configured {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "媒体目录已变化，请刷新后核对"})
		return
	}
	if !req.MountConfirmed {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "请确认当前媒体目录"})
		return
	}

	now := time.Now().UTC().Format(time.RFC3339)
	rootID := "root_" + randomHex(6)
	for _, existing := range s.loadAssetRoots(r.Context()) {
		if filepath.Clean(existing.Path) == configured {
			rootID = existing.ID
			break
		}
	}
	root := persistedAssetRoot{
		ID:             rootID,
		Path:           configured,
		BindingVersion: 1,
		Health:         "healthy",
		InventoryState: "current",
		CreatedAt:      now,
		UpdatedAt:      now,
	}
	if err := s.saveAssetRoot(r.Context(), root); err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	scan, _ := s.runAssetRootScan(r.Context(), root)

	jobID := "areg_" + randomHex(8)
	if s.store != nil && s.store.Runtime != nil {
		payload, _ := json.Marshal(map[string]any{
			"targetId": configured,
			"rootId":   rootID,
			"scanId":   scan.ID,
			"summary":  fmt.Sprintf("已登记媒体目录 %s（扫描 %d 个文件）", configured, scan.FilesScanned),
		})
		_ = s.store.Runtime.Write(r.Context(), func(wctx context.Context, tx *sql.Tx) error {
			_, err := tx.ExecContext(wctx, `
				INSERT INTO job_run (id, lane, job_kind, payload_json, status, priority, created_at, updated_at)
				VALUES (?, 'express', 'asset_root_register', ?, 'succeeded', 30, ?, ?)
			`, jobID, string(payload), now, now)
			return err
		})
	}

	s.logEvent("info", "assets", fmt.Sprintf("已登记媒体根目录 %s（%s）", configured, rootID))
	WriteJSON(w, http.StatusAccepted, map[string]any{
		"jobId":  jobID,
		"rootId": rootID,
		"scanId": scan.ID,
		"state":  "succeeded",
	})
}

// GET /api/v1/assets/roots
func (s *Server) handleV6AssetRootsList(w http.ResponseWriter, r *http.Request) {
	roots := s.loadAssetRoots(r.Context())
	out := make([]map[string]any, 0, len(roots))
	for _, root := range roots {
		out = append(out, s.formatInventoryRoot(r.Context(), root))
	}
	WriteJSON(w, http.StatusOK, out)
}

// GET /api/v1/assets/roots/{root_id}
func (s *Server) handleV6AssetRootDetail(w http.ResponseWriter, r *http.Request) {
	rootID := strings.TrimSpace(r.PathValue("root_id"))
	root, ok := s.findAssetRoot(r.Context(), rootID)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "媒体目录不存在"})
		return
	}
	WriteJSON(w, http.StatusOK, s.formatInventoryRoot(r.Context(), root))
}

// POST /api/v1/assets/roots/{id}/scan
func (s *Server) handleV6AssetRootScan(w http.ResponseWriter, r *http.Request) {
	rootID := strings.TrimSpace(r.PathValue("id"))
	root, ok := s.findAssetRoot(r.Context(), rootID)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "媒体目录不存在"})
		return
	}
	scan, issues := s.runAssetRootScan(r.Context(), root)

	jobID := "ascan_" + randomHex(8)
	now := time.Now().UTC().Format(time.RFC3339)
	if s.store != nil && s.store.Runtime != nil {
		payload, _ := json.Marshal(map[string]any{
			"targetId":     root.ID,
			"rootId":       root.ID,
			"scanId":       scan.ID,
			"filesScanned": scan.FilesScanned,
			"present":      scan.PresentCount,
			"issues":       len(issues),
			"summary":      fmt.Sprintf("目录 %s 扫描完成（文件 %d，异常 %d）", root.Path, scan.FilesScanned, len(issues)),
		})
		_ = s.store.Runtime.Write(r.Context(), func(wctx context.Context, tx *sql.Tx) error {
			_, err := tx.ExecContext(wctx, `
				INSERT INTO job_run (id, lane, job_kind, payload_json, status, priority, created_at, updated_at)
				VALUES (?, 'unattended', 'asset_inventory_scan', ?, 'succeeded', 50, ?, ?)
			`, jobID, string(payload), now, now)
			return err
		})
	}
	if s.orch != nil {
		_, _ = s.orch.EnqueueLibraryScan(r.Context(), "manual")
	}

	s.logEvent("info", "assets", fmt.Sprintf("目录 %s 扫描完成（%s，异常 %d）", root.Path, scan.ID, len(issues)))
	WriteJSON(w, http.StatusAccepted, map[string]any{
		"jobId":  jobID,
		"scanId": scan.ID,
		"status": "succeeded",
	})
}

// GET /api/v1/assets/roots/{id}/scans
func (s *Server) handleV6AssetRootScans(w http.ResponseWriter, r *http.Request) {
	rootID := strings.TrimSpace(r.PathValue("id"))
	root, ok := s.findAssetRoot(r.Context(), rootID)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "媒体目录不存在"})
		return
	}
	limit := 100
	if l, err := strconv.Atoi(r.URL.Query().Get("limit")); err == nil && l > 0 && l <= 200 {
		limit = l
	}
	scans := s.loadAssetScansForRoot(r.Context(), root.ID, limit)
	if len(scans) == 0 {
		WriteJSON(w, http.StatusOK, []map[string]any{
			{
				"id":        root.PublishedScanID,
				"status":    "completed",
				"startedAt": root.LastCompleteAt,
			},
		})
		return
	}
	out := make([]map[string]any, 0, len(scans))
	for _, sc := range scans {
		out = append(out, map[string]any{
			"id":          sc.ID,
			"status":      sc.Status,
			"startedAt":   sc.StartedAt,
			"completedAt": sc.CompletedAt,
			"reason":      emptyToNil(sc.Reason),
		})
	}
	WriteJSON(w, http.StatusOK, out)
}

// GET /api/v1/assets/scans/{id}/issues
func (s *Server) handleV6AssetScanIssues(w http.ResponseWriter, r *http.Request) {
	scanID := strings.TrimSpace(r.PathValue("id"))
	limit := 100
	if l, err := strconv.Atoi(r.URL.Query().Get("limit")); err == nil && l > 0 && l <= 200 {
		limit = l
	}
	offset := 0
	if o, err := strconv.Atoi(r.URL.Query().Get("offset")); err == nil && o >= 0 {
		offset = o
	}

	issues := make([]persistedAssetIssue, 0)
	if s.store != nil && s.store.Core != nil && scanID != "" {
		var raw string
		if s.store.Core.ReadDB().QueryRowContext(r.Context(),
			`SELECT value_json FROM app_config WHERE section = 'asset_scan_issues' AND key = ?`, scanID,
		).Scan(&raw) == nil && raw != "" {
			_ = json.Unmarshal([]byte(raw), &issues)
		}
	}
	total := len(issues)
	if offset > total {
		offset = total
	}
	end := offset + limit
	if end > total {
		end = total
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"total": total,
		"items": issues[offset:end],
	})
}

// GET /api/v1/assets/roots/{id}/assets
func (s *Server) handleV6AssetRootAssets(w http.ResponseWriter, r *http.Request) {
	rootID := strings.TrimSpace(r.PathValue("id"))
	if _, ok := s.findAssetRoot(r.Context(), rootID); !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "媒体目录不存在"})
		return
	}
	items := make([]map[string]any, 0)
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusOK, map[string]any{"total": 0, "items": items})
		return
	}

	limit := 100
	if l, err := strconv.Atoi(r.URL.Query().Get("limit")); err == nil && l > 0 && l <= 200 {
		limit = l
	}
	offset := 0
	if o, err := strconv.Atoi(r.URL.Query().Get("offset")); err == nil && o >= 0 {
		offset = o
	}
	kindFilter := strings.ToLower(strings.TrimSpace(r.URL.Query().Get("kind")))
	stateFilter := strings.ToLower(strings.TrimSpace(r.URL.Query().Get("state")))
	quarantined := strings.EqualFold(r.URL.Query().Get("quarantined"), "true")
	tmdbFilter, _ := strconv.Atoi(strings.TrimSpace(r.URL.Query().Get("tmdb_id")))
	seasonStr := strings.TrimSpace(r.URL.Query().Get("season"))
	hasSeason := false
	seasonFilter := 0
	if seasonStr != "" {
		if sv, err := strconv.Atoi(seasonStr); err == nil {
			hasSeason = true
			seasonFilter = sv
		}
	}

	where := "WHERE 1=1"
	args := make([]any, 0)
	if quarantined {
		where += " AND a.status = 'unverified'"
	} else {
		switch stateFilter {
		case "missing_confirmed":
			where += " AND a.status = 'missing'"
		case "missing_candidate":
			where += " AND a.status = 'missing'"
		case "present", "":
			where += " AND a.status = 'active'"
		}
	}
	if kindFilter == "movie" || kindFilter == "tv" {
		where += " AND w.media_type = ?"
		args = append(args, kindFilter)
	}
	if tmdbFilter > 0 {
		where += " AND w.primary_tmdb_id = ?"
		args = append(args, tmdbFilter)
	}
	if hasSeason {
		where += " AND COALESCE(e.season_number, 0) = ?"
		args = append(args, seasonFilter)
	}

	var total int
	_ = s.store.Core.ReadDB().QueryRowContext(r.Context(), `
		SELECT COUNT(*)
		FROM media_asset a
		JOIN media_work w ON w.id = a.work_id
		LEFT JOIN media_episode e ON e.id = a.episode_id
		`+where, args...,
	).Scan(&total)

	queryArgs := append(append([]any{}, args...), limit, offset)
	rows, err := s.store.Core.ReadDB().QueryContext(r.Context(), `
		SELECT a.id, COALESCE(a.strm_path, ''), COALESCE(a.remote_path, ''), a.status,
		       w.media_type, w.primary_tmdb_id, COALESCE(e.season_number, 0), COALESCE(e.episode_number, 0), a.updated_at
		FROM media_asset a
		JOIN media_work w ON w.id = a.work_id
		LEFT JOIN media_episode e ON e.id = a.episode_id
		`+where+`
		ORDER BY a.updated_at DESC, a.id ASC
		LIMIT ? OFFSET ?
	`, queryArgs...)
	if err == nil {
		defer rows.Close()
		for rows.Next() {
			var id, sPath, rPath, status, mediaType, updatedAt string
			var tmdbID, sn, en int
			if rows.Scan(&id, &sPath, &rPath, &status, &mediaType, &tmdbID, &sn, &en, &updatedAt) != nil {
				continue
			}
			displayPath := strings.TrimSpace(sPath)
			if displayPath == "" {
				displayPath = strings.TrimSpace(rPath)
			}
			assetState := "present"
			obsStatus := "verified"
			if status == "missing" {
				assetState = "missing_confirmed"
			} else if status == "unverified" {
				obsStatus = "quarantined"
			}
			identity := map[string]any{"kind": mediaType, "tmdbId": tmdbID}
			if mediaType == "tv" {
				identity["season"] = sn
				identity["episode"] = en
			}
			items = append(items, map[string]any{
				"id":    id,
				"state": assetState,
				"observation": map[string]any{
					"path":     displayPath,
					"status":   obsStatus,
					"identity": identity,
				},
				"provenance": []map[string]any{
					{
						"kind":       "local_scan",
						"recordId":   id,
						"observedAt": updatedAt,
					},
				},
			})
		}
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"total": total,
		"items": items,
	})
}

// GET /api/v1/assets/{id}/versions
func (s *Server) handleV6AssetVersions(w http.ResponseWriter, r *http.Request) {
	assetID := r.PathValue("id")
	out := make([]map[string]any, 0)
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusOK, out)
		return
	}
	var id, sPath, rPath, mediaType, createdAt string
	var tmdbID, sn, en int
	err := s.store.Core.ReadDB().QueryRowContext(r.Context(), `
		SELECT a.id, COALESCE(a.strm_path, ''), COALESCE(a.remote_path, ''), w.media_type, w.primary_tmdb_id,
		       COALESCE(e.season_number, 0), COALESCE(e.episode_number, 0), a.created_at
		FROM media_asset a
		JOIN media_work w ON w.id = a.work_id
		LEFT JOIN media_episode e ON e.id = a.episode_id
		WHERE a.id = ?
	`, assetID).Scan(&id, &sPath, &rPath, &mediaType, &tmdbID, &sn, &en, &createdAt)
	if err == nil {
		displayPath := strings.TrimSpace(sPath)
		if displayPath == "" {
			displayPath = strings.TrimSpace(rPath)
		}
		identity := map[string]any{"kind": mediaType, "tmdbId": tmdbID}
		if mediaType == "tv" {
			identity["season"] = sn
			identity["episode"] = en
		}
		out = append(out, map[string]any{
			"id":        id,
			"createdAt": createdAt,
			"observation": map[string]any{
				"path":     displayPath,
				"status":   "verified",
				"sha256":   id,
				"identity": identity,
			},
			"provenance": []map[string]any{
				{
					"kind":       "local_scan",
					"recordId":   id,
					"observedAt": createdAt,
				},
			},
		})
	}
	WriteJSON(w, http.StatusOK, out)
}

// GET /api/v1/assets/roots/{root_id}/library
func (s *Server) handleV6AssetRootLibrary(w http.ResponseWriter, r *http.Request) {
	rootID := strings.TrimSpace(r.PathValue("root_id"))
	if _, ok := s.findAssetRoot(r.Context(), rootID); !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "媒体目录不存在"})
		return
	}
	limit := 50
	if l, err := strconv.Atoi(r.URL.Query().Get("limit")); err == nil && l > 0 && l <= 200 {
		limit = l
	}
	offset := 0
	if o, err := strconv.Atoi(r.URL.Query().Get("offset")); err == nil && o >= 0 {
		offset = o
	}
	kindFilter := strings.ToLower(strings.TrimSpace(r.URL.Query().Get("kind")))
	tmdbFilter, _ := strconv.Atoi(strings.TrimSpace(r.URL.Query().Get("tmdb_id")))

	items := make([]map[string]any, 0)
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusOK, map[string]any{"items": items, "total": 0, "limit": limit, "offset": offset})
		return
	}

	where := "WHERE EXISTS(SELECT 1 FROM media_asset a WHERE a.work_id = w.id AND a.status = 'active')"
	args := make([]any, 0)
	if kindFilter == "movie" || kindFilter == "tv" {
		where += " AND w.media_type = ?"
		args = append(args, kindFilter)
	}
	if tmdbFilter > 0 {
		where += " AND w.primary_tmdb_id = ?"
		args = append(args, tmdbFilter)
	}

	var total int
	_ = s.store.Core.ReadDB().QueryRowContext(r.Context(), `SELECT COUNT(*) FROM media_work w `+where, args...).Scan(&total)

	qArgs := append(append([]any{}, args...), limit, offset)
	rows, err := s.store.Core.ReadDB().QueryContext(r.Context(), `
		SELECT w.id, w.media_type, w.primary_tmdb_id, w.title, w.original_title, w.year, w.poster_path, w.updated_at,
		       (SELECT COUNT(*) FROM media_asset a WHERE a.work_id = w.id AND a.status = 'active') AS file_count
		FROM media_work w
		`+where+`
		ORDER BY w.updated_at DESC, w.id ASC
		LIMIT ? OFFSET ?
	`, qArgs...)
	if err == nil {
		defer rows.Close()
		for rows.Next() {
			var id, kind, title, origTitle, poster, updatedAt string
			var tmdbID, fileCount int
			var year sql.NullInt64
			if rows.Scan(&id, &kind, &tmdbID, &title, &origTitle, &year, &poster, &updatedAt, &fileCount) != nil {
				continue
			}
			var yVal any
			if year.Valid && year.Int64 > 0 {
				yVal = year.Int64
			}
			items = append(items, map[string]any{
				"id":             fmt.Sprintf("asset:%s:%s:%d", rootID, kind, tmdbID),
				"workId":         id,
				"kind":           kind,
				"tmdbId":         tmdbID,
				"title":          title,
				"originalTitle":  origTitle,
				"productionYear": yVal,
				"posterURL":      formatPosterURL(poster),
				"fileCount":      fileCount,
				"updatedAt":      updatedAt,
			})
		}
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"items":  items,
		"total":  total,
		"limit":  limit,
		"offset": offset,
	})
}

// GET /api/v1/assets/roots/{root_id}/library/stats
func (s *Server) handleV6AssetRootLibraryStats(w http.ResponseWriter, r *http.Request) {
	rootID := strings.TrimSpace(r.PathValue("root_id"))
	if _, ok := s.findAssetRoot(r.Context(), rootID); !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "媒体目录不存在"})
		return
	}
	var movies, tv, episodes, assets, missing int
	if s.store != nil && s.store.Core != nil {
		_ = s.store.Core.ReadDB().QueryRowContext(r.Context(), `
			SELECT COUNT(DISTINCT w.id) FROM media_work w
			JOIN media_asset a ON a.work_id = w.id AND a.status = 'active'
			WHERE w.media_type = 'movie'
		`).Scan(&movies)
		_ = s.store.Core.ReadDB().QueryRowContext(r.Context(), `
			SELECT COUNT(DISTINCT w.id) FROM media_work w
			JOIN media_asset a ON a.work_id = w.id AND a.status = 'active'
			WHERE w.media_type = 'tv'
		`).Scan(&tv)
		_ = s.store.Core.ReadDB().QueryRowContext(r.Context(), `
			SELECT COUNT(DISTINCT episode_id) FROM media_asset WHERE status = 'active' AND episode_id != ''
		`).Scan(&episodes)
		_ = s.store.Core.ReadDB().QueryRowContext(r.Context(), `SELECT COUNT(*) FROM media_asset WHERE status = 'active'`).Scan(&assets)
		_ = s.store.Core.ReadDB().QueryRowContext(r.Context(), `SELECT COUNT(*) FROM media_asset WHERE status = 'missing'`).Scan(&missing)
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"total":    movies + tv,
		"movies":   movies,
		"tv":       tv,
		"episodes": episodes,
		"assets":   assets,
		"present":  assets,
		"missing":  missing,
	})
}

// GET /api/v1/assets/roots/{root_id}/library/preview
func (s *Server) handleV6AssetRootLibraryPreview(w http.ResponseWriter, r *http.Request) {
	rootID := strings.TrimSpace(r.PathValue("root_id"))
	if _, ok := s.findAssetRoot(r.Context(), rootID); !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "媒体目录不存在"})
		return
	}
	q := strings.TrimSpace(r.URL.Query().Get("query"))
	kind := strings.ToLower(strings.TrimSpace(r.URL.Query().Get("kind")))
	limit := 50
	if l, err := strconv.Atoi(r.URL.Query().Get("limit")); err == nil && l > 0 && l <= 100 {
		limit = l
	}
	offset := 0
	if c, err := strconv.Atoi(strings.TrimSpace(r.URL.Query().Get("cursor"))); err == nil && c >= 0 {
		offset = c
	}

	items := make([]map[string]any, 0)
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusOK, map[string]any{"items": items, "nextCursor": nil, "total": 0})
		return
	}

	where := "WHERE EXISTS(SELECT 1 FROM media_asset a WHERE a.work_id = w.id AND a.status = 'active')"
	args := make([]any, 0)
	if q != "" {
		where += " AND (w.title LIKE ? OR w.original_title LIKE ?)"
		pat := "%" + q + "%"
		args = append(args, pat, pat)
	}
	if kind == "movie" || kind == "tv" {
		where += " AND w.media_type = ?"
		args = append(args, kind)
	}

	var total int
	_ = s.store.Core.ReadDB().QueryRowContext(r.Context(), `SELECT COUNT(*) FROM media_work w `+where, args...).Scan(&total)

	qArgs := append(append([]any{}, args...), limit, offset)
	rows, err := s.store.Core.ReadDB().QueryContext(r.Context(), `
		SELECT w.id, w.media_type, w.primary_tmdb_id, w.title, w.original_title, w.year, w.poster_path, w.updated_at,
		       (SELECT COUNT(*) FROM media_asset a WHERE a.work_id = w.id AND a.status = 'active') AS present_count
		FROM media_work w
		`+where+`
		ORDER BY w.updated_at DESC
		LIMIT ? OFFSET ?
	`, qArgs...)
	if err == nil {
		defer rows.Close()
		for rows.Next() {
			var id, mt, title, orig, poster, updatedAt string
			var tmdbID, presentCount int
			var year sql.NullInt64
			if rows.Scan(&id, &mt, &tmdbID, &title, &orig, &year, &poster, &updatedAt, &presentCount) != nil {
				continue
			}
			var yVal any
			if year.Valid && year.Int64 > 0 {
				yVal = year.Int64
			}
			items = append(items, map[string]any{
				"id":                  fmt.Sprintf("asset:%s:%s:%d", rootID, mt, tmdbID),
				"kind":                mt,
				"tmdbId":              tmdbID,
				"title":               title,
				"originalTitle":       orig,
				"productionYear":      yVal,
				"posterURL":           formatPosterURL(poster),
				"presentEpisodeCount": presentCount,
				"updatedAt":           updatedAt,
			})
		}
	}
	var nextCursor any
	if offset+len(items) < total {
		nextCursor = strconv.Itoa(offset + len(items))
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"items":      items,
		"nextCursor": nextCursor,
		"total":      total,
	})
}

// GET /api/v1/assets/roots/{root_id}/reconciliation-preview
func (s *Server) handleV6AssetReconciliationPreview(w http.ResponseWriter, r *http.Request) {
	rootID := strings.TrimSpace(r.PathValue("root_id"))
	if _, ok := s.findAssetRoot(r.Context(), rootID); !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "媒体目录不存在"})
		return
	}
	subID := strings.TrimSpace(r.URL.Query().Get("subscriptionId"))
	if subID == "" || s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}
	var workID, title string
	var season sql.NullInt64
	if err := s.store.Core.ReadDB().QueryRowContext(r.Context(), `
		SELECT s.work_id, w.title, s.season_number
		FROM subscription s
		JOIN media_work w ON w.id = s.work_id
		WHERE s.id = ?
	`, subID).Scan(&workID, &title, &season); err != nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}

	expectedCount := 0
	presentCount := 0
	missing := make([]map[string]any, 0)
	rows, err := s.store.Core.ReadDB().QueryContext(r.Context(), `
		SELECT e.id, e.season_number, e.episode_number, COALESCE(e.title, ''), COALESCE(e.air_date, ''),
		       EXISTS(SELECT 1 FROM media_asset a WHERE a.episode_id = e.id AND a.status = 'active') AS present
		FROM media_episode e
		WHERE e.work_id = ?
		ORDER BY e.season_number ASC, e.episode_number ASC
	`, workID)
	if err == nil {
		defer rows.Close()
		for rows.Next() {
			var epID, epTitle, airDate string
			var sn, en, present int
			if rows.Scan(&epID, &sn, &en, &epTitle, &airDate, &present) != nil {
				continue
			}
			if season.Valid && int64(sn) != season.Int64 {
				continue
			}
			expectedCount++
			if present == 1 {
				presentCount++
			} else {
				missing = append(missing, map[string]any{
					"episodeId": epID,
					"season":    sn,
					"episode":   en,
					"title":     epTitle,
					"airDate":   airDate,
				})
			}
		}
	}

	WriteJSON(w, http.StatusOK, map[string]any{
		"subscriptionId":  subID,
		"rootId":          rootID,
		"workId":          workID,
		"title":           title,
		"expectedCount":   expectedCount,
		"presentCount":    presentCount,
		"missingCount":    len(missing),
		"missingEpisodes": missing,
	})
}

// GET /api/v1/assets/roots/{root_id}/library/tv/{tmdb_id}/episodes
func (s *Server) handleV6AssetRootTVEpisodes(w http.ResponseWriter, r *http.Request) {
	rootID := strings.TrimSpace(r.PathValue("root_id"))
	if _, ok := s.findAssetRoot(r.Context(), rootID); !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "媒体目录不存在"})
		return
	}
	tmdbID, err := strconv.Atoi(strings.TrimSpace(r.PathValue("tmdb_id")))
	if err != nil || tmdbID <= 0 {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "无效的 TMDB ID"})
		return
	}
	limit := 100
	if l, err := strconv.Atoi(r.URL.Query().Get("limit")); err == nil && l > 0 && l <= 200 {
		limit = l
	}
	offset := 0
	if o, err := strconv.Atoi(r.URL.Query().Get("offset")); err == nil && o >= 0 {
		offset = o
	}
	seasonStr := strings.TrimSpace(r.URL.Query().Get("season"))
	hasSeason := false
	seasonNum := 0
	if seasonStr != "" {
		if sv, err := strconv.Atoi(seasonStr); err == nil && sv >= 0 {
			hasSeason = true
			seasonNum = sv
		}
	}

	workID := fmt.Sprintf("tv:%d", tmdbID)
	items := make([]map[string]any, 0)
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusOK, map[string]any{"items": items, "total": 0, "limit": limit, "offset": offset})
		return
	}

	where := "WHERE e.work_id = ?"
	args := []any{workID}
	if hasSeason {
		where += " AND e.season_number = ?"
		args = append(args, seasonNum)
	}
	var total int
	_ = s.store.Core.ReadDB().QueryRowContext(r.Context(), `SELECT COUNT(*) FROM media_episode e `+where, args...).Scan(&total)

	qArgs := append(append([]any{}, args...), limit, offset)
	rows, qErr := s.store.Core.ReadDB().QueryContext(r.Context(), `
		SELECT e.id, e.season_number, e.episode_number, COALESCE(e.title, ''), COALESCE(e.air_date, ''),
		       EXISTS(SELECT 1 FROM media_asset a WHERE a.episode_id = e.id AND a.status = 'active') AS present
		FROM media_episode e
		`+where+`
		ORDER BY e.season_number ASC, e.episode_number ASC
		LIMIT ? OFFSET ?
	`, qArgs...)
	if qErr == nil {
		defer rows.Close()
		for rows.Next() {
			var epID, title, airDate string
			var sn, en, present int
			if rows.Scan(&epID, &sn, &en, &title, &airDate, &present) != nil {
				continue
			}
			state := "missing"
			if present == 1 {
				state = "present"
			}
			items = append(items, map[string]any{
				"id":      epID,
				"season":  sn,
				"episode": en,
				"title":   title,
				"airDate": airDate,
				"state":   state,
				"present": present == 1,
			})
		}
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"items":  items,
		"total":  total,
		"limit":  limit,
		"offset": offset,
	})
}

// GET /api/v1/assets/roots/{root_id}/library/{kind}/{tmdb_id}/files
func (s *Server) handleV6AssetRootWorkFiles(w http.ResponseWriter, r *http.Request) {
	rootID := strings.TrimSpace(r.PathValue("root_id"))
	if _, ok := s.findAssetRoot(r.Context(), rootID); !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "媒体目录不存在"})
		return
	}
	kind := strings.ToLower(strings.TrimSpace(r.PathValue("kind")))
	tmdbID, err := strconv.Atoi(strings.TrimSpace(r.PathValue("tmdb_id")))
	if (kind != "movie" && kind != "tv") || err != nil || tmdbID <= 0 {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "无效的媒体标识"})
		return
	}
	limit := 100
	if l, err := strconv.Atoi(r.URL.Query().Get("limit")); err == nil && l > 0 && l <= 200 {
		limit = l
	}
	offset := 0
	if o, err := strconv.Atoi(r.URL.Query().Get("offset")); err == nil && o >= 0 {
		offset = o
	}

	workID := fmt.Sprintf("%s:%d", kind, tmdbID)
	items := make([]map[string]any, 0)
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusOK, map[string]any{"items": items, "total": 0, "limit": limit, "offset": offset})
		return
	}

	var total int
	_ = s.store.Core.ReadDB().QueryRowContext(r.Context(),
		`SELECT COUNT(*) FROM media_asset WHERE work_id = ? AND status = 'active'`, workID,
	).Scan(&total)

	rows, qErr := s.store.Core.ReadDB().QueryContext(r.Context(), `
		SELECT a.id, COALESCE(a.strm_path, ''), COALESCE(a.remote_path, ''), COALESCE(a.file_size_bytes, 0),
		       COALESCE(a.resolution, ''), COALESCE(a.hdr_format, ''), COALESCE(a.bit_depth, 0),
		       COALESCE(e.season_number, 0), COALESCE(e.episode_number, 0), a.updated_at
		FROM media_asset a
		LEFT JOIN media_episode e ON e.id = a.episode_id
		WHERE a.work_id = ? AND a.status = 'active'
		ORDER BY COALESCE(e.season_number, 0) ASC, COALESCE(e.episode_number, 0) ASC, a.id ASC
		LIMIT ? OFFSET ?
	`, workID, limit, offset)
	if qErr == nil {
		defer rows.Close()
		for rows.Next() {
			var id, sPath, rPath, res, hdr, updatedAt string
			var sizeBytes int64
			var bitDepth, sn, en int
			if rows.Scan(&id, &sPath, &rPath, &sizeBytes, &res, &hdr, &bitDepth, &sn, &en, &updatedAt) != nil {
				continue
			}
			displayPath := strings.TrimSpace(sPath)
			if displayPath == "" {
				displayPath = strings.TrimSpace(rPath)
			}
			items = append(items, map[string]any{
				"id":         id,
				"path":       displayPath,
				"remotePath": emptyToNil(rPath),
				"strmPath":   emptyToNil(sPath),
				"size":       sizeBytes,
				"resolution": emptyToNil(res),
				"hdr":        emptyToNil(hdr),
				"bitDepth":   bitDepth,
				"season":     sn,
				"episode":    en,
				"updatedAt":  updatedAt,
			})
		}
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"items":  items,
		"total":  total,
		"limit":  limit,
		"offset": offset,
	})
}

// POST /api/v1/assets/roots/{root_id}/video-sizes
func (s *Server) handleV6AssetVideoSizesStart(w http.ResponseWriter, r *http.Request) {
	rootID := strings.TrimSpace(r.PathValue("root_id"))
	if _, ok := s.findAssetRoot(r.Context(), rootID); !ok {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "媒体目录不存在或状态已变化"})
		return
	}
	if s.isShadowMode() {
		WriteJSON(w, http.StatusConflict, map[string]string{
			"detail": "影子只读模式已保护：采集视频大小需探测远端或本地媒体文件，当前实例已禁用",
		})
		return
	}
	var req struct {
		SelectedRefs []string `json:"selectedRefs"`
	}
	_ = json.NewDecoder(r.Body).Decode(&req)

	refSet := make(map[string]bool, len(req.SelectedRefs))
	for _, ref := range req.SelectedRefs {
		if t := strings.TrimSpace(ref); t != "" {
			refSet[t] = true
		}
	}

	items := make([]map[string]any, 0)
	var totalBytes int64
	if s.store != nil && s.store.Core != nil {
		rows, err := s.store.Core.ReadDB().QueryContext(r.Context(), `
			SELECT id, COALESCE(strm_path, ''), COALESCE(remote_path, ''), COALESCE(file_size_bytes, 0)
			FROM media_asset
			WHERE status = 'active'
			ORDER BY updated_at DESC
			LIMIT 2000
		`)
		if err == nil {
			defer rows.Close()
			for rows.Next() {
				var id, sPath, rPath string
				var sz int64
				if rows.Scan(&id, &sPath, &rPath, &sz) != nil {
					continue
				}
				if len(refSet) > 0 && !refSet[id] && !refSet[sPath] && !refSet[rPath] {
					continue
				}
				displayPath := strings.TrimSpace(sPath)
				if displayPath == "" {
					displayPath = strings.TrimSpace(rPath)
				}
				// If size is 0 and local non-STRM file exists, stat it
				if sz == 0 && displayPath != "" && !strings.HasSuffix(strings.ToLower(displayPath), ".strm") {
					if fi, err := os.Stat(displayPath); err == nil && !fi.IsDir() {
						sz = fi.Size()
					}
				}
				totalBytes += sz
				items = append(items, map[string]any{
					"id":   id,
					"path": displayPath,
					"size": sz,
				})
			}
		}
	}
	sort.Slice(items, func(i, j int) bool {
		si, _ := items[i]["size"].(int64)
		sj, _ := items[j]["size"].(int64)
		return si > sj
	})

	now := time.Now().UTC().Format(time.RFC3339)
	jobID := "vsz_" + randomHex(8)
	report := persistedVideoSizeReport{
		JobID:      jobID,
		RootID:     rootID,
		State:      "succeeded",
		Total:      len(items),
		TotalBytes: totalBytes,
		Items:      items,
		CreatedAt:  now,
	}
	if s.store != nil && s.store.Core != nil {
		raw, _ := json.Marshal(report)
		_ = s.store.Core.Write(r.Context(), func(wctx context.Context, tx *sql.Tx) error {
			_, err := tx.ExecContext(wctx, `
				INSERT INTO app_config (section, key, value_json, updated_at)
				VALUES ('video_size_reports', ?, ?, ?)
				ON CONFLICT(section, key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
			`, rootID+":"+jobID, string(raw), now)
			return err
		})
	}
	if s.store != nil && s.store.Runtime != nil {
		payload, _ := json.Marshal(map[string]any{
			"rootId":     rootID,
			"total":      len(items),
			"totalBytes": totalBytes,
			"summary":    fmt.Sprintf("已采集 %d 个文件的大小证据", len(items)),
		})
		_ = s.store.Runtime.Write(r.Context(), func(wctx context.Context, tx *sql.Tx) error {
			_, err := tx.ExecContext(wctx, `
				INSERT INTO job_run (id, lane, job_kind, payload_json, status, priority, created_at, updated_at)
				VALUES (?, 'unattended', 'video_size_collect', ?, 'succeeded', 60, ?, ?)
			`, jobID, string(payload), now, now)
			return err
		})
	}

	WriteJSON(w, http.StatusAccepted, map[string]any{
		"jobId":      jobID,
		"state":      "succeeded",
		"total":      len(items),
		"totalBytes": totalBytes,
	})
}

// GET /api/v1/assets/roots/{root_id}/video-sizes/{job_id}
func (s *Server) handleV6AssetVideoSizesReport(w http.ResponseWriter, r *http.Request) {
	rootID := strings.TrimSpace(r.PathValue("root_id"))
	jobID := strings.TrimSpace(r.PathValue("job_id"))
	if s.store == nil || s.store.Core == nil || rootID == "" || jobID == "" {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "未找到视频大小证据"})
		return
	}
	var raw string
	err := s.store.Core.ReadDB().QueryRowContext(r.Context(),
		`SELECT value_json FROM app_config WHERE section = 'video_size_reports' AND key = ?`,
		rootID+":"+jobID,
	).Scan(&raw)
	if err != nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "未找到视频大小证据"})
		return
	}
	var report persistedVideoSizeReport
	_ = json.Unmarshal([]byte(raw), &report)
	WriteJSON(w, http.StatusOK, report)
}

// GET /api/v1/assets/{asset_id}/poster
func (s *Server) handleV6AssetPoster(w http.ResponseWriter, r *http.Request) {
	assetID := strings.TrimSpace(r.PathValue("asset_id"))
	if s.store == nil || s.store.Core == nil || assetID == "" {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "暂无海报"})
		return
	}
	var strmPath string
	if err := s.store.Core.ReadDB().QueryRowContext(r.Context(),
		`SELECT COALESCE(strm_path, '') FROM media_asset WHERE id = ?`, assetID,
	).Scan(&strmPath); err != nil || strings.TrimSpace(strmPath) == "" {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "暂无海报"})
		return
	}

	mediaRoot := s.configuredLocalMediaRoot(r.Context())
	cleanAsset := filepath.Clean(strmPath)
	rel, err := filepath.Rel(mediaRoot, cleanAsset)
	if err != nil || strings.HasPrefix(rel, "..") {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "暂无海报"})
		return
	}

	// Check asset directory and parent work directory for poster artwork
	dirs := []string{filepath.Dir(cleanAsset), filepath.Dir(filepath.Dir(cleanAsset))}
	candidates := []string{"poster.jpg", "poster.jpeg", "poster.png", "folder.jpg", "folder.png"}
	for _, dir := range dirs {
		dRel, rErr := filepath.Rel(mediaRoot, dir)
		if rErr != nil || strings.HasPrefix(dRel, "..") {
			continue
		}
		for _, name := range candidates {
			p := filepath.Join(dir, name)
			data, readErr := os.ReadFile(p)
			if readErr != nil || len(data) == 0 {
				continue
			}
			ct := "image/jpeg"
			if strings.HasSuffix(name, ".png") {
				ct = "image/png"
			}
			w.Header().Set("Content-Type", ct)
			w.Header().Set("Cache-Control", "private, max-age=300")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write(data)
			return
		}
	}
	WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "暂无海报"})
}
