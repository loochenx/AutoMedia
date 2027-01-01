package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"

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
	ID           string `json:"id"`
	RootID       string `json:"rootId"`
	Status       string `json:"status"`
	StartedAt    string `json:"startedAt"`
	CompletedAt  string `json:"finishedAt"`
	FilesScanned int    `json:"filesScanned"`
	PresentCount int    `json:"presentCount"`
	IssueCount   int    `json:"issueCount"`
	Reason       string `json:"reason,omitempty"`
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
	return filepath.Clean(s.effectiveConfig.String("localMediaRoot"))
}

func (s *Server) loadAssetRoots(ctx context.Context) []persistedAssetRoot {
	out := []persistedAssetRoot{}
	if s.store == nil || s.store.Core == nil {
		return nil
	}
	rows, err := s.store.Core.ReadDB().QueryContext(ctx, "SELECT key,value_json FROM app_config WHERE section='asset_roots' ORDER BY updated_at,key")
	if err != nil {
		return nil
	}
	defer rows.Close()
	for rows.Next() {
		var key, raw string
		var root persistedAssetRoot
		if rows.Scan(&key, &raw) != nil || json.Unmarshal([]byte(raw), &root) != nil || key == "" || key != root.ID {
			return nil
		}
		out = append(out, root)
	}
	if rows.Err() != nil {
		return nil
	}
	if len(out) == 0 {
		out = append(out, persistedAssetRoot{ID: "root_default", Path: s.configuredLocalMediaRoot(ctx), BindingVersion: 1})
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
		if e := rejectPendingVersionRestore(wctx, tx); e != nil {
			return e
		}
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
	return s.inventoryHistory(ctx, rootID, limit)
}

func (s *Server) formatInventoryRoot(ctx context.Context, root persistedAssetRoot) map[string]any {
	e := s.inventoryState(ctx, root)
	enabled := s.loadAssetRootScheduleEnabled(ctx, root.ID)
	return map[string]any{
		"id": root.ID, "path": root.Path, "bindingVersion": root.BindingVersion,
		"health": e.Health, "inventoryState": e.State, "isFresh": e.Fresh,
		"lastCompleteAt": emptyToNil(e.Complete.CompletedAt), "publishedScanId": emptyToNil(e.Complete.ID),
		"issueCount": e.Last.IssueCount, "quarantinedCount": e.Unverified,
		"counts":       map[string]int{"present": e.Present, "previousPresent": e.Complete.PresentCount, "missingCandidate": e.Missing, "missingConfirmed": 0},
		"localChanges": map[string]any{"pendingCount": 0, "recentConflicts": []any{}}, "latestScan": e.Latest,
		"schedule": map[string]any{"enabled": enabled, "intervalSeconds": 900, "nextScanAt": s.nextInventoryScan(ctx, root.ID, enabled)},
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
	binding := 1
	for _, existing := range s.loadAssetRoots(r.Context()) {
		if filepath.Clean(existing.Path) == configured {
			rootID = existing.ID
			binding = existing.BindingVersion
			var previous string
			err := s.store.Core.ReadDB().QueryRowContext(r.Context(), "SELECT directory_id FROM inventory_scan WHERE root_id=? AND root_path=? AND binding=? AND status='published' ORDER BY started_at DESC LIMIT 1", rootID, configured, binding).Scan(&previous)
			if err != nil && err != sql.ErrNoRows {
				WriteJSON(w, 500, map[string]string{"detail": "无法核对目录绑定"})
				return
			}
			current, e := s.inventoryDirectory(r.Context(), existing)
			if e == nil && previous != "" && current != previous {
				binding++
			}
			break
		}
	}
	root := persistedAssetRoot{
		ID:             rootID,
		Path:           configured,
		BindingVersion: binding,
		Health:         "unknown",
		InventoryState: "unverified",
		CreatedAt:      now,
		UpdatedAt:      now,
	}
	if err := s.saveAssetRoot(r.Context(), root); err != nil {
		if errors.Is(err, errVersionBusy) {
			grantError(w, err)
			return
		}
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	scan, _, scanErr := s.runAssetRootScan(r.Context(), root)

	status := "succeeded"
	detail := ""
	if scanErr != nil {
		status = "failed"
		detail = "目录盘点未完成，请核对本地挂载或盘点记录"
	}
	jobID := "areg_" + randomHex(8)
	if s.store != nil && s.store.Runtime != nil {
		payload, _ := json.Marshal(map[string]any{
			"targetId": configured,
			"rootId":   rootID,
			"scanId":   scan.ID,
			"summary":  scanFailureSummary(scanErr, fmt.Sprintf("已登记媒体目录 %s（扫描 %d 个文件）", configured, scan.FilesScanned)),
		})
		if err := s.store.Runtime.Write(r.Context(), func(wctx context.Context, tx *sql.Tx) error {
			_, err := tx.ExecContext(wctx, `
				INSERT INTO job_run (id, lane, job_kind, payload_json, status, priority, created_at, updated_at,last_error)
				VALUES (?, 'express', 'asset_root_register', ?, ?, 30, ?, ?, ?)
			`, jobID, string(payload), status, now, now, detail)
			return err
		}); err != nil {
			WriteJSON(w, 500, map[string]string{"detail": "未能保存盘点作业回执"})
			return
		}
	}

	if scanErr != nil {
		WriteJSON(w, http.StatusConflict, map[string]any{"detail": detail, "jobId": jobID, "scanId": scan.ID, "rootId": root.ID, "status": status})
		return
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
	scan, issues, scanErr := s.runAssetRootScan(r.Context(), root)

	status := "succeeded"
	detail := ""
	if scanErr != nil {
		status = "failed"
		detail = "目录盘点未完成，请核对本地挂载或盘点记录"
	}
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
			"summary":      scanFailureSummary(scanErr, fmt.Sprintf("目录 %s 扫描完成（文件 %d，异常 %d）", root.Path, scan.FilesScanned, len(issues))),
		})
		if err := s.store.Runtime.Write(r.Context(), func(wctx context.Context, tx *sql.Tx) error {
			_, err := tx.ExecContext(wctx, `
				INSERT INTO job_run (id, lane, job_kind, payload_json, status, priority, created_at, updated_at,last_error)
				VALUES (?, 'unattended', 'asset_inventory_scan', ?, ?, 50, ?, ?, ?)
			`, jobID, string(payload), status, now, now, detail)
			return err
		}); err != nil {
			WriteJSON(w, 500, map[string]string{"detail": "未能保存盘点作业回执"})
			return
		}
	}

	if scanErr != nil {
		WriteJSON(w, http.StatusConflict, map[string]any{"detail": detail, "jobId": jobID, "scanId": scan.ID, "rootId": root.ID, "status": status})
		return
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
	out := make([]map[string]any, 0, len(scans))
	for _, sc := range scans {
		out = append(out, map[string]any{
			"id":         sc.ID,
			"status":     sc.Status,
			"startedAt":  sc.StartedAt,
			"finishedAt": sc.CompletedAt, "completedAt": sc.CompletedAt,
			"reason": emptyToNil(sc.Reason),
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

	issues := []persistedAssetIssue{}
	if s.store != nil && s.store.Core != nil {
		var raw string
		err := s.store.Core.ReadDB().QueryRowContext(r.Context(), "SELECT issues_json FROM inventory_scan WHERE id=?", scanID).Scan(&raw)
		if err == nil {
			err = json.Unmarshal([]byte(raw), &issues)
		}
		if err != nil && err != sql.ErrNoRows {
			WriteJSON(w, 500, map[string]string{"detail": "盘点问题读取失败"})
			return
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
	root, ok := s.findAssetRoot(r.Context(), rootID)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "媒体目录不存在"})
		return
	}
	qroot := s.scopedCatalog(r.Context(), root)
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

	where := "WHERE a.status IN ('active','missing','unverified')"
	args := []any{}
	if quarantined {
		where += " AND a.observed='unverified'"
	} else if stateFilter != "" {
		where += " AND a.observed=?"
		args = append(args, stateFilter)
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
	_ = qroot.QueryRowContext(r.Context(), `
		SELECT COUNT(*)
		FROM media_asset a
		JOIN media_work w ON w.id = a.work_id
		LEFT JOIN media_episode e ON e.id = a.episode_id
		`+where, args...,
	).Scan(&total)

	queryArgs := append(append([]any{}, args...), limit, offset)
	rows, err := qroot.QueryContext(r.Context(), `
		SELECT a.id, COALESCE(a.strm_path, ''), COALESCE(a.remote_path, ''), a.observed,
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
			assetState := status
			obsStatus := "unverified"
			prov := []map[string]any{}
			if status != "unverified" {
				obsStatus = "signature_unchecked"
				prov = append(prov, map[string]any{"kind": "local_scan", "recordId": qroot.scan, "observedAt": qroot.ev.Complete.CompletedAt})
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
					"path": displayPath, "sha256": "",
					"status":   obsStatus,
					"identity": identity,
				},
				"provenance": prov,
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
				"status":   "unverified",
				"sha256":   "",
				"identity": identity,
			},
			"provenance": []map[string]any{
				{
					"kind":       "asset_registry",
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
	root, ok := s.findAssetRoot(r.Context(), rootID)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "媒体目录不存在"})
		return
	}
	qroot := s.scopedCatalog(r.Context(), root)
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
	_ = qroot.QueryRowContext(r.Context(), `SELECT COUNT(*) FROM media_work w `+where, args...).Scan(&total)

	qArgs := append(append([]any{}, args...), limit, offset)
	rows, err := qroot.QueryContext(r.Context(), `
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
	root, ok := s.findAssetRoot(r.Context(), rootID)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "媒体目录不存在"})
		return
	}
	qroot := s.scopedCatalog(r.Context(), root)
	var movies, tv, episodes, assets, missing int
	if s.store != nil && s.store.Core != nil {
		_ = qroot.QueryRowContext(r.Context(), `
			SELECT COUNT(DISTINCT w.id) FROM media_work w
			JOIN media_asset a ON a.work_id = w.id AND a.status = 'active'
			WHERE w.media_type = 'movie'
		`).Scan(&movies)
		_ = qroot.QueryRowContext(r.Context(), `
			SELECT COUNT(DISTINCT w.id) FROM media_work w
			JOIN media_asset a ON a.work_id = w.id AND a.status = 'active'
			WHERE w.media_type = 'tv'
		`).Scan(&tv)
		_ = qroot.QueryRowContext(r.Context(), `
			SELECT COUNT(DISTINCT episode_id) FROM media_asset WHERE status = 'active' AND episode_id != ''
		`).Scan(&episodes)
		_ = qroot.QueryRowContext(r.Context(), `SELECT COUNT(*) FROM media_asset WHERE status = 'active'`).Scan(&assets)
		_ = qroot.QueryRowContext(r.Context(), `SELECT COUNT(*) FROM media_asset WHERE status = 'missing'`).Scan(&missing)
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"total":    movies + tv,
		"movies":   movies,
		"tv":       tv,
		"episodes": episodes,
		"assets":   assets,
		"present":  qroot.ev.Present,
		"missing":  qroot.ev.Missing, "inventoryState": qroot.ev.State,
	})
}

// GET /api/v1/assets/roots/{root_id}/library/preview
func (s *Server) handleV6AssetRootLibraryPreview(w http.ResponseWriter, r *http.Request) {
	rootID := strings.TrimSpace(r.PathValue("root_id"))
	root, ok := s.findAssetRoot(r.Context(), rootID)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "媒体目录不存在"})
		return
	}
	qroot := s.scopedCatalog(r.Context(), root)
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

	where := "WHERE EXISTS(SELECT 1 FROM media_asset a WHERE a.work_id = w.id AND a.status = 'active' AND a.observed='present')"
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
	_ = qroot.QueryRowContext(r.Context(), `SELECT COUNT(*) FROM media_work w `+where, args...).Scan(&total)

	qArgs := append(append([]any{}, args...), limit, offset)
	rows, err := qroot.QueryContext(r.Context(), `
		SELECT w.id, w.media_type, w.primary_tmdb_id, w.title, w.original_title, w.year, w.poster_path, w.updated_at,
		       (SELECT COUNT(*) FROM media_asset a WHERE a.work_id = w.id AND a.status = 'active' AND a.observed='present') AS present_count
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
	root, ok := s.findAssetRoot(r.Context(), rootID)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "媒体目录不存在"})
		return
	}
	qroot := s.scopedCatalog(r.Context(), root)
	subID := strings.TrimSpace(r.URL.Query().Get("subscriptionId"))
	if subID == "" || s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}
	var workID, title string
	var season sql.NullInt64
	if err := qroot.QueryRowContext(r.Context(), `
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
	rows, err := qroot.QueryContext(r.Context(), `
		SELECT e.id, e.season_number, e.episode_number, COALESCE(e.title, ''), COALESCE(e.air_date, ''),
		       `+episodeEvidenceSQL+` AS present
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
			} else if present == 0 && qroot.ev.Fresh {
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
		"subscriptionId": subID,
		"rootId":         rootID,
		"workId":         workID,
		"title":          title,
		"expectedCount":  expectedCount,
		"presentCount":   presentCount,
		"missingCount":   len(missing), "inventoryState": qroot.ev.State,
		"missingEpisodes": missing,
	})
}

// GET /api/v1/assets/roots/{root_id}/library/tv/{tmdb_id}/episodes
func (s *Server) handleV6AssetRootTVEpisodes(w http.ResponseWriter, r *http.Request) {
	rootID := strings.TrimSpace(r.PathValue("root_id"))
	root, ok := s.findAssetRoot(r.Context(), rootID)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "媒体目录不存在"})
		return
	}
	qroot := s.scopedCatalog(r.Context(), root)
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
	_ = qroot.QueryRowContext(r.Context(), `SELECT COUNT(*) FROM media_episode e `+where, args...).Scan(&total)

	qArgs := append(append([]any{}, args...), limit, offset)
	rows, qErr := qroot.QueryContext(r.Context(), `
		SELECT e.id, e.season_number, e.episode_number, COALESCE(e.title, ''), COALESCE(e.air_date, ''),
		       `+episodeEvidenceSQL+` AS present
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
			state := "unverified"
			if present == 0 && qroot.ev.Fresh {
				state = "missing"
			}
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
	root, ok := s.findAssetRoot(r.Context(), rootID)
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "媒体目录不存在"})
		return
	}
	qroot := s.scopedCatalog(r.Context(), root)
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
	_ = qroot.QueryRowContext(r.Context(),
		`SELECT COUNT(*) FROM media_asset WHERE work_id = ? AND status = 'active'`, workID,
	).Scan(&total)

	rows, qErr := qroot.QueryContext(r.Context(), `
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
	root, ok := s.findAssetRoot(r.Context(), rootID)
	if !ok {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "媒体目录不存在或状态已变化"})
		return
	}
	qroot := s.scopedCatalog(r.Context(), root)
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
		rows, err := qroot.QueryContext(r.Context(), `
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
