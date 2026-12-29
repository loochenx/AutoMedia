package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"
)

var (
	intakeURLRe    = regexp.MustCompile(`(?i)(?:magnet:\?[^\s"'<>]+|ed2k://[^\s"'<>]+|https?://[^\s"'<>]+)`)
	intakeSeasonRe = regexp.MustCompile(`(?i)S(\d{1,2})`)
)

func (s *Server) registerV6CloseoutRoutes() {
	// Jobs tracking & failed cleanup
	s.mux.HandleFunc("GET /api/v1/jobs/track", s.withV6Auth(s.handleV6JobsTrack))
	s.mux.HandleFunc("POST /api/v1/jobs/clear-failed", s.withV6Auth(s.handleV6JobsClearFailed))

	// Per-notification ack / delete
	s.mux.HandleFunc("POST /api/v1/notifications/{id}/read", s.withV6Auth(s.handleV6NotificationItemAck))
	s.mux.HandleFunc("DELETE /api/v1/notifications/{id}", s.withV6Auth(s.handleV6NotificationItemAck))

	// Tasks list
	s.mux.HandleFunc("GET /api/v1/tasks", s.withV6Auth(s.handleV6TasksList))

	// Cloud file history & shadow-guarded asset register
	s.mux.HandleFunc("GET /api/v1/cloud-files/{id}", s.withV6Auth(s.handleV6CloudFileDetail))
	s.mux.HandleFunc("POST /api/v1/assets/register", s.withV6Auth(s.handleV6Drive115ShadowBlocked("登记云盘资产")))

	// Message intake preview / commit / operation receipt
	s.mux.HandleFunc("POST /api/v1/message/preview", s.withV6Auth(s.handleV6MessagePreview))
	s.mux.HandleFunc("POST /api/v1/message/commit", s.withV6Auth(s.handleV6Drive115ShadowBlocked("消息入库转存")))
	s.mux.HandleFunc("GET /api/v1/message/operations/{id}", s.withV6Auth(s.handleV6MessageOperationDetail))

	// Wash workspace facts & shadow-guarded batch execution
	s.mux.HandleFunc("POST /api/v1/wash/workspace", s.withV6Auth(s.handleV6WashWorkspace))
	s.mux.HandleFunc("POST /api/v1/wash/batches", s.withV6Auth(s.handleV6Drive115ShadowBlocked("洗版批次执行")))
}

// --- Jobs Track & Clear Failed ---

func (s *Server) handleV6JobsTrack(w http.ResponseWriter, r *http.Request) {
	rawIDs := make([]string, 0)
	for _, v := range r.URL.Query()["ids"] {
		for _, part := range strings.Split(v, ",") {
			if trimmed := strings.TrimSpace(part); trimmed != "" {
				rawIDs = append(rawIDs, trimmed)
			}
		}
	}

	items := make([]map[string]any, 0, len(rawIDs))
	missingIDs := make([]string, 0)
	if len(rawIDs) == 0 || s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, http.StatusOK, map[string]any{
			"items":      items,
			"missingIds": rawIDs,
		})
		return
	}

	seen := make(map[string]bool, len(rawIDs))
	for _, reqID := range rawIDs {
		if seen[reqID] {
			continue
		}
		seen[reqID] = true

		lookupID := strings.TrimPrefix(reqID, "job:")
		var id, lane, kind, status, payloadJSON, lastErr, createdAt, updatedAt string
		err := s.store.Runtime.ReadDB().QueryRowContext(r.Context(),
			`SELECT id, lane, job_kind, status, COALESCE(payload_json, '{}'), COALESCE(last_error, ''), created_at, updated_at FROM job_run WHERE id = ? OR id = ? LIMIT 1`,
			reqID, lookupID,
		).Scan(&id, &lane, &kind, &status, &payloadJSON, &lastErr, &createdAt, &updatedAt)
		if err != nil {
			missingIDs = append(missingIDs, reqID)
			continue
		}
		row := formatV6JobRow(reqID, lane, kind, status, payloadJSON, lastErr, createdAt, updatedAt)
		items = append(items, row)
	}

	WriteJSON(w, http.StatusOK, map[string]any{
		"items":      items,
		"missingIds": missingIDs,
	})
}

func (s *Server) handleV6JobsClearFailed(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, http.StatusOK, map[string]any{"deleted": 0})
		return
	}
	var deleted int64
	err := s.store.Runtime.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		res, err := tx.ExecContext(ctx, `DELETE FROM job_run WHERE status = 'failed'`)
		if err != nil {
			return err
		}
		deleted, _ = res.RowsAffected()
		return nil
	})
	if err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	WriteJSON(w, http.StatusOK, map[string]any{"deleted": deleted})
}

func (s *Server) handleV6NotificationItemAck(w http.ResponseWriter, r *http.Request) {
	id := strings.TrimSpace(r.PathValue("id"))
	WriteJSON(w, http.StatusOK, map[string]any{
		"status":      "ok",
		"id":          id,
		"unreadCount": 0,
	})
}

// --- Tasks List ---

func (s *Server) handleV6TasksList(w http.ResponseWriter, r *http.Request) {
	items := make([]map[string]any, 0)
	if s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, http.StatusOK, map[string]any{"items": items, "total": 0})
		return
	}
	stateFilter := strings.ToLower(strings.TrimSpace(r.URL.Query().Get("state")))
	if stateFilter == "" {
		stateFilter = strings.ToLower(strings.TrimSpace(r.URL.Query().Get("status")))
	}
	workIDFilter := strings.TrimSpace(r.URL.Query().Get("workId"))
	limit := 100
	if l, err := strconv.Atoi(r.URL.Query().Get("limit")); err == nil && l > 0 && l <= 200 {
		limit = l
	}

	where := "WHERE 1=1"
	args := make([]any, 0, 3)
	if stateFilter != "" && stateFilter != "all" {
		where += " AND status = ?"
		args = append(args, stateFilter)
	}
	if workIDFilter != "" {
		where += " AND work_id = ?"
		args = append(args, workIDFilter)
	}
	args = append(args, limit)

	rows, err := s.store.Runtime.ReadDB().QueryContext(r.Context(), `
		SELECT id, work_id, canonical_episode_id, trigger_type, trigger_ref_id, lane, stage, status,
		       COALESCE(selected_resource_id, ''), COALESCE(failure_code, ''), COALESCE(failure_reason, ''),
		       retry_count, created_at, updated_at
		FROM acquisition_order `+where+`
		ORDER BY updated_at DESC
		LIMIT ?
	`, args...)
	if err == nil {
		defer rows.Close()
		for rows.Next() {
			var id, workID, epID, trigType, trigRef, lane, stage, status, selRes, fCode, fReason, createdAt, updatedAt string
			var retryCount int
			if rows.Scan(&id, &workID, &epID, &trigType, &trigRef, &lane, &stage, &status, &selRes, &fCode, &fReason, &retryCount, &createdAt, &updatedAt) == nil {
				items = append(items, map[string]any{
					"id":                 id,
					"workId":             workID,
					"canonicalEpisodeId": epID,
					"triggerType":        trigType,
					"subscriptionId":     emptyToNil(trigRef),
					"lane":               lane,
					"stage":              stage,
					"state":              status,
					"status":             status,
					"selectedResourceId": emptyToNil(selRes),
					"failureCode":        emptyToNil(fCode),
					"failureReason":      emptyToNil(fReason),
					"retryCount":         retryCount,
					"createdAt":          createdAt,
					"updatedAt":          updatedAt,
				})
			}
		}
	}

	WriteJSON(w, http.StatusOK, map[string]any{
		"items": items,
		"total": len(items),
	})
}

// --- Cloud File Detail ---

func (s *Server) handleV6CloudFileDetail(w http.ResponseWriter, r *http.Request) {
	fileID := strings.TrimSpace(r.PathValue("id"))
	if s.store == nil || s.store.Core == nil || fileID == "" {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "云盘文件不存在"})
		return
	}
	var id, workID, remoteID, remotePath, strmPath, status, createdAt, updatedAt string
	var fileSize int64
	err := s.store.Core.ReadDB().QueryRowContext(r.Context(), `
		SELECT id, work_id, COALESCE(remote_id, ''), COALESCE(remote_path, ''), COALESCE(strm_path, ''),
		       COALESCE(file_size_bytes, 0), status, created_at, updated_at
		FROM media_asset
		WHERE id = ? OR remote_id = ?
		LIMIT 1
	`, fileID, fileID).Scan(&id, &workID, &remoteID, &remotePath, &strmPath, &fileSize, &status, &createdAt, &updatedAt)
	if err != nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "云盘文件不存在"})
		return
	}

	history := make([]map[string]any, 0, 2)
	if remotePath != "" {
		history = append(history, map[string]any{
			"path":        remotePath,
			"observed_at": updatedAt,
		})
	}
	if strmPath != "" && strmPath != remotePath {
		history = append(history, map[string]any{
			"path":        strmPath,
			"observed_at": createdAt,
		})
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"id":            id,
		"workId":        workID,
		"remoteId":      emptyToNil(remoteID),
		"path":          remotePath,
		"strmPath":      emptyToNil(strmPath),
		"fileSizeBytes": fileSize,
		"status":        status,
		"history":       history,
		"createdAt":     createdAt,
		"updatedAt":     updatedAt,
	})
}

// --- Message Intake Preview & Operation Receipt ---

func classifyIntakeLink(raw string) (transferType string, issue string, issueText string) {
	lower := strings.ToLower(strings.TrimSpace(raw))
	switch {
	case strings.HasPrefix(lower, "magnet:?"):
		return "magnet", "", ""
	case strings.HasPrefix(lower, "ed2k://"):
		return "ed2k", "", ""
	case strings.HasPrefix(lower, "http://") || strings.HasPrefix(lower, "https://"):
		u, err := url.Parse(raw)
		if err != nil || u.Host == "" {
			return "unknown", "invalid_url", "链接格式无法解析"
		}
		host := strings.ToLower(u.Hostname())
		if strings.Contains(host, "115") || strings.Contains(host, "anxia") {
			return "115", "", ""
		}
		return "http", "unsupported_provider", "暂仅支持 115 分享、磁力或电驴链接"
	default:
		return "unknown", "invalid_url", "链接格式无法解析"
	}
}

func (s *Server) handleV6MessagePreview(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Text            string   `json:"text"`
		SubscriptionIDs []string `json:"subscriptionIds"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "消息解析参数无效"})
		return
	}

	type subOption struct {
		ID     string
		Title  string
		Season *int
		Kind   string
	}
	subs := make([]subOption, 0)
	if s.store != nil && s.store.Core != nil {
		filterSet := make(map[string]bool, len(req.SubscriptionIDs))
		for _, sid := range req.SubscriptionIDs {
			if t := strings.TrimSpace(sid); t != "" {
				filterSet[t] = true
			}
		}
		rows, err := s.store.Core.ReadDB().QueryContext(r.Context(), `
			SELECT s.id, w.title, s.season_number, w.media_type
			FROM subscription s
			JOIN media_work w ON w.id = s.work_id
			WHERE s.status = 'active'
			ORDER BY s.created_at DESC
			LIMIT 100
		`)
		if err == nil {
			defer rows.Close()
			for rows.Next() {
				var id, title, kind string
				var sn sql.NullInt64
				if rows.Scan(&id, &title, &sn, &kind) == nil {
					if len(filterSet) > 0 && !filterSet[id] {
						continue
					}
					var seasonPtr *int
					if sn.Valid {
						v := int(sn.Int64)
						seasonPtr = &v
					}
					subs = append(subs, subOption{ID: id, Title: title, Season: seasonPtr, Kind: kind})
				}
			}
		}
	}

	rawMatches := intakeURLRe.FindAllString(req.Text, 50)
	seen := make(map[string]bool, len(rawMatches))
	rowsOut := make([]map[string]any, 0, len(rawMatches))
	lowerText := strings.ToLower(req.Text)

	var detectedSeason *int
	if m := intakeSeasonRe.FindStringSubmatch(req.Text); len(m) == 2 {
		if v, err := strconv.Atoi(m[1]); err == nil && v > 0 {
			detectedSeason = &v
		}
	}

	for _, rawLink := range rawMatches {
		link := strings.TrimRight(rawLink, ".,);]\"'")
		if link == "" || seen[link] {
			continue
		}
		seen[link] = true

		transferType, issue, issueText := classifyIntakeLink(link)
		matchedSubs := make([]map[string]any, 0)
		for _, sub := range subs {
			if sub.Title != "" && strings.Contains(lowerText, strings.ToLower(sub.Title)) {
				matchedSubs = append(matchedSubs, map[string]any{
					"subscriptionId": sub.ID,
					"title":          sub.Title,
					"season":         sub.Season,
					"kind":           sub.Kind,
					"confidence":     "high",
				})
			}
		}
		var torrentScope any
		if transferType == "magnet" || transferType == "ed2k" {
			torrentScope = map[string]any{
				"season": detectedSeason,
				"mode":   "auto",
			}
		}
		rowsOut = append(rowsOut, map[string]any{
			"url":          link,
			"transferType": transferType,
			"matches":      matchedSubs,
			"torrentScope": torrentScope,
			"issue":        emptyToNil(issue),
			"issueText":    emptyToNil(issueText),
		})
	}

	WriteJSON(w, http.StatusOK, map[string]any{
		"linkCount":  len(rowsOut),
		"rows":       rowsOut,
		"shadowMode": s.isShadowMode(),
	})
}

func (s *Server) handleV6MessageOperationDetail(w http.ResponseWriter, r *http.Request) {
	opID := strings.TrimSpace(r.PathValue("id"))
	WriteJSON(w, http.StatusNotFound, map[string]string{
		"detail": fmt.Sprintf("未找到入库操作回执 %s", opID),
	})
}

// --- Wash Workspace Facts ---

func (s *Server) handleV6WashWorkspace(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Kind   string `json:"kind"`
		TMDBID int    `json:"tmdbId"`
		Scope  string `json:"scope"`
		Season *int   `json:"season"`
		Goal   string `json:"goal"`
		Mode   string `json:"mode"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || req.TMDBID <= 0 {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "洗版工作区请求参数无效"})
		return
	}
	kind := strings.ToLower(strings.TrimSpace(req.Kind))
	if kind != "movie" {
		kind = "tv"
	}
	scope := strings.TrimSpace(req.Scope)
	if scope == "" {
		if kind == "movie" {
			scope = "movie"
		} else {
			scope = "series"
		}
	}
	mode := strings.TrimSpace(req.Mode)
	if mode == "" {
		mode = "standard"
	}
	var seasonVal any
	if scope == "season" && req.Season != nil {
		seasonVal = *req.Season
	}
	var goalVal any
	if g := strings.TrimSpace(req.Goal); g != "" {
		goalVal = g
	}

	workID := fmt.Sprintf("%s:%d", kind, req.TMDBID)
	presentCount := 0
	episodeKeys := make([]string, 0)
	retainedMembers := make([]map[string]any, 0)

	if s.store != nil && s.store.Core != nil {
		var rows *sql.Rows
		var err error
		if scope == "season" && req.Season != nil {
			rows, err = s.store.Core.ReadDB().QueryContext(r.Context(), `
				SELECT a.id, COALESCE(e.season_number, 0), COALESCE(e.episode_number, 0),
				       COALESCE(a.remote_path, ''), COALESCE(a.resolution, '')
				FROM media_asset a
				LEFT JOIN media_episode e ON e.id = a.episode_id
				WHERE a.work_id = ? AND a.status = 'active' AND e.season_number = ?
				ORDER BY e.season_number ASC, e.episode_number ASC
				LIMIT 200
			`, workID, *req.Season)
		} else {
			rows, err = s.store.Core.ReadDB().QueryContext(r.Context(), `
				SELECT a.id, COALESCE(e.season_number, 0), COALESCE(e.episode_number, 0),
				       COALESCE(a.remote_path, ''), COALESCE(a.resolution, '')
				FROM media_asset a
				LEFT JOIN media_episode e ON e.id = a.episode_id
				WHERE a.work_id = ? AND a.status = 'active'
				ORDER BY e.season_number ASC, e.episode_number ASC
				LIMIT 200
			`, workID)
		}
		if err == nil {
			defer rows.Close()
			for rows.Next() {
				var aid, path, res string
				var sn, en int
				if rows.Scan(&aid, &sn, &en, &path, &res) == nil {
					presentCount++
					epKey := fmt.Sprintf("S%02dE%02d", sn, en)
					if kind == "movie" {
						epKey = "movie"
					}
					episodeKeys = append(episodeKeys, epKey)
					retainedMembers = append(retainedMembers, map[string]any{
						"assetId":    aid,
						"episodeKey": epKey,
						"path":       path,
						"resolution": res,
					})
				}
			}
		}
	}

	sources := make([]map[string]any, 0)
	if s.store != nil && s.store.Runtime != nil {
		sRows, sErr := s.store.Runtime.ReadDB().QueryContext(r.Context(), `
			SELECT id, title, share_url, provider, source_name, coverage_label, link_state
			FROM discovered_resource
			WHERE work_id = ? AND blocked = 0
			ORDER BY matched DESC, updated_at DESC
			LIMIT 50
		`, workID)
		if sErr == nil {
			defer sRows.Close()
			for sRows.Next() {
				var rid, title, shareURL, prov, srcName, cov, lState string
				if sRows.Scan(&rid, &title, &shareURL, &prov, &srcName, &cov, &lState) == nil {
					sources = append(sources, map[string]any{
						"id":            rid,
						"title":         title,
						"shareURL":      shareURL,
						"provider":      prov,
						"sourceName":    srcName,
						"coverageLabel": cov,
						"linkState":     lState,
					})
				}
			}
		}
	}

	var unavailableReason any
	if s.isShadowMode() {
		unavailableReason = "影子只读模式已保护：当前仅展示洗版盘点与候选预览，禁止执行实盘替换"
	}

	WriteJSON(w, http.StatusOK, map[string]any{
		"kind":   kind,
		"tmdbId": req.TMDBID,
		"scope":  scope,
		"season": seasonVal,
		"goal":   goalVal,
		"mode":   mode,
		"inventory": map[string]any{
			"present":    presentCount,
			"unverified": 0,
			"total":      presentCount,
		},
		"plan": map[string]any{
			"episodeKeys":       episodeKeys,
			"retainedMembers":   retainedMembers,
			"unavailableReason": unavailableReason,
		},
		"sources":       sources,
		"writesEnabled": !s.isShadowMode(),
		"shadowMode":    s.isShadowMode(),
		"generatedAt":   time.Now().UTC().Format(time.RFC3339),
	})
}
