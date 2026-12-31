package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strconv"
	"strings"
	"time"

	"automedia/internal/runtime/jobcenter"
)

type subQualityPolicy struct {
	SyncEpisodes bool   `json:"syncEpisodes,omitempty"`
	Category     string `json:"category,omitempty"`
	Resolution   string `json:"resolution,omitempty"`
	Quality      string `json:"quality,omitempty"`
	StartEpisode int    `json:"startEpisode,omitempty"`
}

type subSourcePref struct {
	PreferredSource string `json:"preferredSource,omitempty"`
}

func (q *subQualityPolicy) UnmarshalJSON(b []byte) error {
	type flat subQualityPolicy
	var wire struct {
		flat
		Legacy *int `json:"start_episode"`
	}
	if err := json.Unmarshal(b, &wire); err != nil {
		return err
	}
	*q = subQualityPolicy(wire.flat)
	if wire.Legacy != nil {
		q.StartEpisode = *wire.Legacy
	}
	return nil
}
func parseSubPrefs(qualityJSON, sourceJSON string) (startEpisode int, preferredSource, resolution, quality any) {
	startEpisode = 1
	var qp subQualityPolicy
	if strings.TrimSpace(qualityJSON) != "" {
		_ = json.Unmarshal([]byte(qualityJSON), &qp)
	}
	if qp.StartEpisode > 0 {
		startEpisode = qp.StartEpisode
	}
	if strings.TrimSpace(qp.Resolution) != "" {
		resolution = strings.TrimSpace(qp.Resolution)
	}
	if strings.TrimSpace(qp.Quality) != "" {
		quality = strings.TrimSpace(qp.Quality)
	}
	var sp subSourcePref
	if strings.TrimSpace(sourceJSON) != "" {
		_ = json.Unmarshal([]byte(sourceJSON), &sp)
	}
	if strings.TrimSpace(sp.PreferredSource) != "" {
		preferredSource = strings.TrimSpace(sp.PreferredSource)
	}
	return startEpisode, preferredSource, resolution, quality
}

func archivedAtValue(status, updatedAt string) any {
	if status == "archived" {
		return updatedAt
	}
	return nil
}

func isValidPreferredSource(src string) bool {
	switch src {
	case "pansou", "rss", "telegram", "torznab":
		return true
	default:
		return false
	}
}

func checkSubscriptionScope(c context.Context, tx *sql.Tx, id string, season any) error {
	var conflicts bool
	if err := tx.QueryRowContext(c, `SELECT EXISTS(SELECT 1 FROM subscription s JOIN subscription n ON n.work_id=s.work_id AND n.id!=s.id AND n.status!='archived' WHERE s.id=? AND (n.season_number IS NULL OR ? IS NULL OR n.season_number=?))`, id, season, season).Scan(&conflicts); err != nil {
		return err
	}
	if conflicts {
		return errSubscriptionExists
	}
	return nil
}

func (s *Server) handleV6SubscriptionUpdate(w http.ResponseWriter, r *http.Request) {
	subID := r.PathValue("id")
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}

	var rawBody map[string]json.RawMessage
	if err := json.NewDecoder(r.Body).Decode(&rawBody); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "订阅更新参数格式无效"})
		return
	}

	var currentStatus, currentQualityJSON, currentSourceJSON string
	var currentSeason sql.NullInt64
	err := s.store.Core.ReadDB().QueryRowContext(r.Context(), `
		SELECT status, season_number, COALESCE(quality_policy_json, '{}'), COALESCE(source_pref_json, '{}')
		FROM subscription WHERE id = ?
	`, subID).Scan(&currentStatus, &currentSeason, &currentQualityJSON, &currentSourceJSON)
	if err != nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}

	var qp subQualityPolicy
	_ = json.Unmarshal([]byte(currentQualityJSON), &qp)
	if qp.StartEpisode <= 0 {
		qp.StartEpisode = 1
	}
	var sp subSourcePref
	_ = json.Unmarshal([]byte(currentSourceJSON), &sp)

	newStatus := currentStatus
	newSeason := currentSeason

	if raw, ok := rawBody["enabled"]; ok {
		var enabled bool
		if err := json.Unmarshal(raw, &enabled); err != nil {
			WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "enabled 参数无效"})
			return
		}
		if currentStatus != "archived" {
			if enabled {
				newStatus = "active"
			} else {
				newStatus = "paused"
			}
		}
	}

	if raw, ok := rawBody["syncEpisodes"]; ok {
		if string(raw) == "null" || json.Unmarshal(raw, &qp.SyncEpisodes) != nil {
			WriteJSON(w, 400, map[string]string{"detail": "追更设置无效"})
			return
		}
	}
	if raw, ok := rawBody["wholeSeries"]; ok {
		var whole bool
		if err := json.Unmarshal(raw, &whole); err == nil && whole {
			newSeason = sql.NullInt64{Valid: false}
		}
	}
	if raw, ok := rawBody["season"]; ok {
		if string(raw) == "null" {
			newSeason = sql.NullInt64{Valid: false}
		} else {
			var sn int64
			if err := json.Unmarshal(raw, &sn); err != nil || sn < 0 {
				WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "season 参数无效"})
				return
			}
			newSeason = sql.NullInt64{Int64: sn, Valid: true}
		}
	}

	if raw, ok := rawBody["category"]; ok {
		var category string
		if err := json.Unmarshal(raw, &category); err != nil || !validMediaCategory(category) {
			WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "媒体分类无效"})
			return
		}
		qp.Category = category
	}

	if raw, ok := rawBody["startEpisode"]; ok {
		var se int
		if err := json.Unmarshal(raw, &se); err != nil || se < 1 {
			WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "startEpisode 参数无效"})
			return
		}
		qp.StartEpisode = se
	}

	if raw, ok := rawBody["preferredSource"]; ok {
		if string(raw) == "null" {
			sp.PreferredSource = ""
		} else {
			var v string
			if err := json.Unmarshal(raw, &v); err != nil {
				WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "preferredSource 参数无效"})
				return
			}
			v = strings.TrimSpace(v)
			if v != "" && !isValidPreferredSource(v) {
				WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "不支持的来源偏好：" + v})
				return
			}
			sp.PreferredSource = v
		}
	}

	if raw, ok := rawBody["resolution"]; ok {
		if string(raw) == "null" {
			qp.Resolution = ""
		} else {
			var v string
			if err := json.Unmarshal(raw, &v); err != nil {
				WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "resolution 参数无效"})
				return
			}
			qp.Resolution = strings.TrimSpace(v)
		}
	}

	if raw, ok := rawBody["quality"]; ok {
		if string(raw) == "null" {
			qp.Quality = ""
		} else {
			var v string
			if err := json.Unmarshal(raw, &v); err != nil {
				WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "quality 参数无效"})
				return
			}
			qp.Quality = strings.TrimSpace(v)
		}
	}

	qpBytes, _ := json.Marshal(qp)
	spBytes, _ := json.Marshal(sp)
	now := time.Now().UTC().Format(time.RFC3339)

	err = s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		var seasonArg any
		if newSeason.Valid {
			seasonArg = newSeason.Int64
		}
		if newStatus != "archived" && (newSeason != currentSeason || currentStatus != newStatus) {
			if err := checkSubscriptionScope(ctx, tx, subID, seasonArg); err != nil {
				return err
			}
		}
		_, err := tx.ExecContext(ctx, `
 UPDATE subscription
 SET status = ?, season_number = ?, quality_policy_json = ?, source_pref_json = ?, updated_at = ?
			WHERE id = ?
		`, newStatus, seasonArg, string(qpBytes), string(spBytes), now, subID)
		return err
	})
	if errors.Is(err, errSubscriptionExists) {
		problem(w, 409, "该范围已有订阅，请查看原订阅")
		return
	}
	if err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}

	s.logEvent("INFO", "subscriptions", fmt.Sprintf("已更新订阅 %s（状态=%s，起始集=%d）", subID, newStatus, qp.StartEpisode))
	s.handleV6SubscriptionDetail(w, r)
}

func (s *Server) handleV6SubscriptionRestore(w http.ResponseWriter, r *http.Request) {
	subID := r.PathValue("id")
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}
	now := time.Now().UTC().Format(time.RFC3339)
	var affected int64
	err := s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		var sn sql.NullInt64
		if err := tx.QueryRowContext(ctx, "SELECT season_number FROM subscription WHERE id=?", subID).Scan(&sn); err != nil && err != sql.ErrNoRows {
			return err
		}
		if err := checkSubscriptionScope(ctx, tx, subID, sn); err != nil {
			return err
		}
		res, err := tx.ExecContext(ctx, `UPDATE subscription SET status = 'active', updated_at = ? WHERE id = ?`, now, subID)
		if err != nil {
			return err
		}
		affected, _ = res.RowsAffected()
		return nil
	})
	if errors.Is(err, errSubscriptionExists) {
		problem(w, 409, "该范围已有订阅，请查看原订阅")
		return
	}
	if err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	if affected == 0 {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}
	s.logEvent("INFO", "subscriptions", fmt.Sprintf("已恢复归档订阅 %s", subID))
	WriteJSON(w, http.StatusOK, map[string]any{
		"id":         subID,
		"status":     "active",
		"enabled":    true,
		"archivedAt": nil,
		"updatedAt":  now,
	})
}

func (s *Server) handleV6SubscriptionRestart(w http.ResponseWriter, r *http.Request) {
	subID := r.PathValue("id")
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}
	var exists int
	if err := s.store.Core.ReadDB().QueryRowContext(r.Context(), `SELECT 1 FROM subscription WHERE id = ?`, subID).Scan(&exists); err != nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}
	var jobID string
	if s.orch != nil {
		var err error
		jobID, err = s.orch.EnqueueReconcile(r.Context(), subID, jobcenter.LaneExpress, "restart")
		if err != nil {
			WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
			return
		}
	}
	s.logEvent("INFO", "subscriptions", fmt.Sprintf("已触发重跑订阅 %s（作业 %s）", subID, jobID))
	WriteJSON(w, http.StatusAccepted, map[string]any{
		"jobId":  jobID,
		"status": "queued",
		"lane":   string(jobcenter.LaneExpress),
	})
}

func (s *Server) handleV6SubscriptionHistory(w http.ResponseWriter, r *http.Request) {
	subID := r.PathValue("id")
	items := make([]map[string]any, 0)
	if s.store == nil || s.store.Core == nil || s.store.Runtime == nil {
		WriteJSON(w, http.StatusOK, map[string]any{"items": items, "nextOffset": nil})
		return
	}

	offset := 0
	if o, err := strconv.Atoi(strings.TrimSpace(r.URL.Query().Get("offset"))); err == nil && o >= 0 {
		offset = o
	}
	limit := 25
	if l, err := strconv.Atoi(strings.TrimSpace(r.URL.Query().Get("limit"))); err == nil && l > 0 && l <= 100 {
		limit = l
	}

	var tmdbID int
	_ = s.store.Core.ReadDB().QueryRowContext(r.Context(), `
		SELECT w.primary_tmdb_id
		FROM subscription s
		JOIN media_work w ON w.id = s.work_id
		WHERE s.id = ?
	`, subID).Scan(&tmdbID)

	rows, err := s.store.Runtime.ReadDB().QueryContext(r.Context(), `
		SELECT id, COALESCE(episode_id, ''), status, updated_at
		FROM acquisition_order
		WHERE subscription_id = ?
		ORDER BY updated_at DESC, id DESC
		LIMIT ? OFFSET ?
	`, subID, limit+1, offset)
	if err != nil {
		WriteJSON(w, http.StatusOK, map[string]any{"items": items, "nextOffset": nil})
		return
	}
	defer rows.Close()

	hasMore := false
	for rows.Next() {
		var orderID, epID, st, updatedAt string
		if rows.Scan(&orderID, &epID, &st, &updatedAt) != nil {
			continue
		}
		if len(items) == limit {
			hasMore = true
			break
		}
		sn, en := 0, 0
		if epID != "" {
			_ = s.store.Core.ReadDB().QueryRowContext(r.Context(),
				`SELECT season_number, episode_number FROM media_episode WHERE id = ?`, epID,
			).Scan(&sn, &en)
		}
		row := map[string]any{
			"id":        orderID,
			"state":     st,
			"updatedAt": updatedAt,
			"season":    sn,
			"episode":   en,
		}
		if tmdbID > 0 && en > 0 {
			row["episodeOutput"] = map[string]any{
				"tmdbId":  tmdbID,
				"season":  sn,
				"episode": en,
			}
		}
		items = append(items, row)
	}

	var nextOffset any
	if hasMore {
		nextOffset = offset + limit
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"items":      items,
		"nextOffset": nextOffset,
	})
}

func siblingRoleFromState(state string) (string, bool) {
	switch strings.ToLower(strings.TrimSpace(state)) {
	case "blocked":
		return "blocked", true
	case "duplicate", "date_ref":
		return "date_ref", true
	case "allowed", "promoted_alias":
		return "promoted_alias", true
	default:
		return "", false
	}
}

func siblingStateFromRole(role string) string {
	switch role {
	case "date_ref":
		return "duplicate"
	case "promoted_alias":
		return "allowed"
	default:
		return "blocked"
	}
}

func (s *Server) handleV6SubscriptionSiblingAdd(w http.ResponseWriter, r *http.Request) {
	subID := r.PathValue("id")
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}
	var req struct {
		TMDBID int    `json:"tmdbId"`
		Title  string `json:"title"`
		Marker string `json:"marker"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || req.TMDBID <= 0 {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "无效的兄弟词条 TMDB ID"})
		return
	}

	var workID string
	var ownerTMDB int
	if err := s.store.Core.ReadDB().QueryRowContext(r.Context(), `
		SELECT s.work_id, w.primary_tmdb_id
		FROM subscription s JOIN media_work w ON w.id = s.work_id
		WHERE s.id = ?
	`, subID).Scan(&workID, &ownerTMDB); err != nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}
	if req.TMDBID == ownerTMDB {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "不能将主条目自身添加为兄弟词条"})
		return
	}

	title := strings.TrimSpace(req.Title)
	firstAir := ""
	if title == "" && s.tmdbClient != nil {
		ctx, cancel := context.WithTimeout(r.Context(), 8*time.Second)
		if details, err := s.tmdbClient.TVDetails(ctx, req.TMDBID, false); err == nil {
			title = details.Name
			firstAir = details.FirstAirDate
		}
		cancel()
	}
	if title == "" {
		title = fmt.Sprintf("TMDB %d", req.TMDBID)
	}

	now := time.Now().UTC().Format(time.RFC3339)
	sibID := fmt.Sprintf("sib_%s_%d", workID, req.TMDBID)
	err := s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `
			INSERT INTO tmdb_sibling (id, owner_work_id, sibling_tmdb_id, title, first_air_date, marker, role, created_at, updated_at)
			VALUES (?, ?, ?, ?, ?, ?, 'blocked', ?, ?)
			ON CONFLICT(owner_work_id, sibling_tmdb_id) DO UPDATE SET
				title = excluded.title,
				first_air_date = CASE WHEN excluded.first_air_date != '' THEN excluded.first_air_date ELSE tmdb_sibling.first_air_date END,
				updated_at = excluded.updated_at
		`, sibID, workID, req.TMDBID, title, firstAir, strings.TrimSpace(req.Marker), now, now)
		return err
	})
	if err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}

	s.logEvent("INFO", "identity", fmt.Sprintf("已为订阅 %s 添加兄弟词条 TMDB %d（%s）", subID, req.TMDBID, title))
	WriteJSON(w, http.StatusOK, map[string]any{
		"tmdbId":       req.TMDBID,
		"title":        title,
		"firstAirDate": firstAir,
		"marker":       strings.TrimSpace(req.Marker),
		"state":        "blocked",
		"role":         "blocked",
		"source":       "manual",
		"seasons":      []any{},
		"usedForDates": false,
	})
}

func (s *Server) handleV6SubscriptionSiblingState(w http.ResponseWriter, r *http.Request) {
	subID := r.PathValue("id")
	siblingTMDB, err := strconv.Atoi(strings.TrimSpace(r.PathValue("siblingId")))
	if err != nil || siblingTMDB <= 0 {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "无效的兄弟词条 ID"})
		return
	}
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}
	var req struct {
		State string `json:"state"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "状态参数无效"})
		return
	}
	role, ok := siblingRoleFromState(req.State)
	if !ok {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "不支持的兄弟词条状态：" + req.State})
		return
	}

	var workID string
	if err := s.store.Core.ReadDB().QueryRowContext(r.Context(), `SELECT work_id FROM subscription WHERE id = ?`, subID).Scan(&workID); err != nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}

	now := time.Now().UTC().Format(time.RFC3339)
	var affected int64
	err = s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		res, err := tx.ExecContext(ctx, `
			UPDATE tmdb_sibling SET role = ?, updated_at = ?
			WHERE owner_work_id = ? AND sibling_tmdb_id = ?
		`, role, now, workID, siblingTMDB)
		if err != nil {
			return err
		}
		affected, _ = res.RowsAffected()
		return nil
	})
	if err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	if affected == 0 {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "兄弟词条不存在"})
		return
	}

	s.logEvent("INFO", "identity", fmt.Sprintf("订阅 %s 兄弟词条 TMDB %d 状态更新为 %s（%s）", subID, siblingTMDB, siblingStateFromRole(role), role))
	WriteJSON(w, http.StatusOK, map[string]any{
		"tmdbId":       siblingTMDB,
		"state":        siblingStateFromRole(role),
		"role":         role,
		"usedForDates": role == "date_ref",
	})
}

func (s *Server) handleV6SubscriptionSiblingMap(w http.ResponseWriter, r *http.Request) {
	subID := r.PathValue("id")
	siblingTMDB, err := strconv.Atoi(strings.TrimSpace(r.PathValue("siblingId")))
	if err != nil || siblingTMDB <= 0 {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "无效的兄弟词条 ID"})
		return
	}
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}
	var workID string
	if err := s.store.Core.ReadDB().QueryRowContext(r.Context(), `SELECT work_id FROM subscription WHERE id = ?`, subID).Scan(&workID); err != nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}

	var sibTitle, sibFirstAir string
	_ = s.store.Core.ReadDB().QueryRowContext(r.Context(), `
		SELECT title, first_air_date FROM tmdb_sibling WHERE owner_work_id = ? AND sibling_tmdb_id = ?
	`, workID, siblingTMDB).Scan(&sibTitle, &sibFirstAir)
	if sibTitle == "" {
		sibTitle = fmt.Sprintf("TMDB %d", siblingTMDB)
	}

	anchorID := fmt.Sprintf("anchor_%s_tmdb_%d", strings.ReplaceAll(workID, ":", "_"), siblingTMDB)
	now := time.Now().UTC().Format(time.RFC3339)
	sibExtID := strconv.Itoa(siblingTMDB)
	err = s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		_, _ = tx.ExecContext(ctx, `
			UPDATE tmdb_sibling SET role = 'promoted_alias', updated_at = ?
			WHERE owner_work_id = ? AND sibling_tmdb_id = ?
		`, now, workID, siblingTMDB)
		_, _ = tx.ExecContext(ctx, `
			UPDATE work_external_anchor SET state = 'withdrawn', revision = revision + 1, updated_at = ?
			WHERE provider = 'tmdb_alias' AND external_id = ? AND state = 'active' AND id != ?
		`, now, sibExtID, anchorID)
		_, err := tx.ExecContext(ctx, `
			INSERT INTO work_external_anchor
				(id, primary_work_id, provider, external_id, title, aliases_json, first_air_date, episode_count, state, revision, snapshot_json, audit_json, created_at, updated_at)
			VALUES (?, ?, 'tmdb_alias', ?, ?, '[]', ?, 0, 'active', 1, '{}', '{}', ?, ?)
			ON CONFLICT(id) DO UPDATE SET
				primary_work_id = excluded.primary_work_id,
				title = excluded.title,
				state = 'active',
				revision = work_external_anchor.revision + 1,
				updated_at = excluded.updated_at
		`, anchorID, workID, sibExtID, sibTitle, sibFirstAir, now, now)
		return err
	})
	if err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}

	s.logEvent("INFO", "identity", fmt.Sprintf("已将兄弟词条 TMDB %d 映射为主作品 %s 别名（%s）", siblingTMDB, workID, anchorID))
	WriteJSON(w, http.StatusOK, map[string]any{
		"mapped":   true,
		"tmdbId":   siblingTMDB,
		"anchorId": anchorID,
		"state":    "allowed",
	})
}

func (s *Server) handleV6SeasonAliasesList(w http.ResponseWriter, r *http.Request) {
	subID := r.PathValue("id")
	aliases := make([]map[string]any, 0)
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusOK, map[string]any{"aliases": aliases})
		return
	}
	rows, err := s.store.Core.ReadDB().QueryContext(r.Context(), `
		SELECT a.id, a.external_id, a.title, a.first_air_date, a.mapped_season, a.state, a.revision, a.updated_at
		FROM work_external_anchor a
		JOIN subscription s ON s.work_id = a.primary_work_id
		WHERE s.id = ? AND a.provider = 'tmdb_alias'
		ORDER BY a.updated_at DESC
	`, subID)
	if err == nil {
		defer rows.Close()
		for rows.Next() {
			var id, extID, title, firstAir, state, updatedAt string
			var mappedSeason sql.NullInt64
			var rev int
			if rows.Scan(&id, &extID, &title, &firstAir, &mappedSeason, &state, &rev, &updatedAt) == nil {
				tmdbNum, _ := strconv.Atoi(extID)
				var seasonVal any
				if mappedSeason.Valid {
					seasonVal = mappedSeason.Int64
				}
				aliases = append(aliases, map[string]any{
					"id":           id,
					"tmdbId":       tmdbNum,
					"title":        title,
					"firstAirDate": firstAir,
					"mappedSeason": seasonVal,
					"state":        state,
					"revision":     rev,
					"updatedAt":    updatedAt,
				})
			}
		}
	}
	WriteJSON(w, http.StatusOK, map[string]any{"aliases": aliases})
}

func (s *Server) handleV6SeasonAliasesProbe(w http.ResponseWriter, r *http.Request) {
	subID := r.PathValue("id")
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}
	var tmdbID int
	if err := s.store.Core.ReadDB().QueryRowContext(r.Context(), `
		SELECT w.primary_tmdb_id FROM subscription s JOIN media_work w ON w.id = s.work_id WHERE s.id = ?
	`, subID).Scan(&tmdbID); err != nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}
	groups := make([]any, 0)
	if s.tmdbClient != nil {
		ctx, cancel := context.WithTimeout(r.Context(), 8*time.Second)
		if gs, err := s.tmdbClient.EpisodeGroups(ctx, tmdbID); err == nil {
			for _, g := range gs {
				groups = append(groups, g)
			}
		}
		cancel()
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"probed":        true,
		"tmdbId":        tmdbID,
		"episodeGroups": groups,
	})
}

func (s *Server) handleV6SeasonAliasesGroup(w http.ResponseWriter, r *http.Request) {
	subID := r.PathValue("id")
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}
	var req map[string]any
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "分组参数无效"})
		return
	}
	raw, _ := json.Marshal(req)
	now := time.Now().UTC().Format(time.RFC3339)
	_ = s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `
			INSERT INTO app_config (section, key, value_json, updated_at)
			VALUES ('season_alias_group', ?, ?, ?)
			ON CONFLICT(section, key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
		`, subID, string(raw), now)
		return err
	})
	WriteJSON(w, http.StatusOK, map[string]any{"status": "ok"})
}

func (s *Server) handleV6EpisodeMappingReject(w http.ResponseWriter, r *http.Request) {
	subID := r.PathValue("id")
	sourceTMDB, err := strconv.Atoi(strings.TrimSpace(r.PathValue("sourceTmdbId")))
	if err != nil || sourceTMDB <= 0 {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "无效的来源 TMDB ID"})
		return
	}
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}
	var workID string
	if err := s.store.Core.ReadDB().QueryRowContext(r.Context(), `SELECT work_id FROM subscription WHERE id = ?`, subID).Scan(&workID); err != nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}
	now := time.Now().UTC().Format(time.RFC3339)
	_ = s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		_, _ = tx.ExecContext(ctx, `
			UPDATE work_external_anchor SET state = 'withdrawn', revision = revision + 1, updated_at = ?
			WHERE primary_work_id = ? AND provider = 'tmdb_alias' AND external_id = ?
		`, now, workID, strconv.Itoa(sourceTMDB))
		_, _ = tx.ExecContext(ctx, `
			UPDATE episode_redirect SET state = 'withdrawn', updated_at = ?
			WHERE alias_provider = 'tmdb_alias' AND alias_external_id = ?
		`, now, strconv.Itoa(sourceTMDB))
		_, _ = tx.ExecContext(ctx, `
			UPDATE tmdb_sibling SET role = 'blocked', updated_at = ?
			WHERE owner_work_id = ? AND sibling_tmdb_id = ?
		`, now, workID, sourceTMDB)
		return nil
	})
	s.logEvent("INFO", "identity", fmt.Sprintf("已拒绝订阅 %s 对来源 TMDB %d 的映射", subID, sourceTMDB))
	WriteJSON(w, http.StatusOK, map[string]any{"status": "rejected", "sourceTmdbId": sourceTMDB})
}

// --- Episode Identities (/api/v1/episode-identities/...) ---

func (s *Server) resolvePrimaryWork(ctx context.Context, requestedTMDB int) (workID string, primaryTMDB int, title string, revision int) {
	primaryTMDB = requestedTMDB
	workID = fmt.Sprintf("tv:%d", requestedTMDB)
	title = fmt.Sprintf("TMDB %d", requestedTMDB)
	revision = 1

	if s.store == nil || s.store.Core == nil {
		return workID, primaryTMDB, title, revision
	}

	// Check if requestedTMDB is an active alias of another primary work
	var anchorPrimaryWorkID string
	if err := s.store.Core.ReadDB().QueryRowContext(ctx, `
		SELECT primary_work_id FROM work_external_anchor
		WHERE provider = 'tmdb_alias' AND external_id = ? AND state = 'active'
		LIMIT 1
	`, strconv.Itoa(requestedTMDB)).Scan(&anchorPrimaryWorkID); err == nil && anchorPrimaryWorkID != "" {
		workID = anchorPrimaryWorkID
		if err := s.store.Core.ReadDB().QueryRowContext(ctx,
			`SELECT primary_tmdb_id, title FROM media_work WHERE id = ?`, workID,
		).Scan(&primaryTMDB, &title); err != nil {
			if parts := strings.SplitN(workID, ":", 2); len(parts) == 2 {
				if id, convErr := strconv.Atoi(parts[1]); convErr == nil {
					primaryTMDB = id
				}
			}
		}
	} else {
		var foundID, foundTitle string
		if err := s.store.Core.ReadDB().QueryRowContext(ctx, `
			SELECT id, title FROM media_work
			WHERE primary_tmdb_id = ?
			ORDER BY CASE WHEN media_type = 'tv' THEN 0 ELSE 1 END
			LIMIT 1
		`, requestedTMDB).Scan(&foundID, &foundTitle); err == nil && foundID != "" {
			workID = foundID
			if strings.TrimSpace(foundTitle) != "" {
				title = foundTitle
			}
		} else if s.tmdbClient != nil {
			tctx, cancel := context.WithTimeout(ctx, 6*time.Second)
			if details, tErr := s.tmdbClient.TVDetails(tctx, requestedTMDB, false); tErr == nil && strings.TrimSpace(details.Name) != "" {
				title = details.Name
			}
			cancel()
		}
	}

	var sumRev int
	_ = s.store.Core.ReadDB().QueryRowContext(ctx, `
		SELECT COALESCE(SUM(revision), 0) FROM work_external_anchor
		WHERE primary_work_id = ? AND provider = 'tmdb_alias'
	`, workID).Scan(&sumRev)
	revision = 1 + sumRev
	return workID, primaryTMDB, title, revision
}

func (s *Server) handleV6EpisodeIdentityView(w http.ResponseWriter, r *http.Request) {
	requestedTMDB, err := strconv.Atoi(strings.TrimSpace(r.PathValue("tmdbId")))
	if err != nil || requestedTMDB <= 0 {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "无效的 TMDB ID"})
		return
	}
	ctx := r.Context()
	workID, primaryTMDB, primaryTitle, revision := s.resolvePrimaryWork(ctx, requestedTMDB)

	primaryNativeCount := 0
	if s.store != nil && s.store.Core != nil {
		_ = s.store.Core.ReadDB().QueryRowContext(ctx,
			`SELECT COUNT(*) FROM media_episode WHERE work_id = ?`, workID,
		).Scan(&primaryNativeCount)
	}

	members := []map[string]any{
		{
			"tmdbId":             primaryTMDB,
			"title":              primaryTitle,
			"primary":            true,
			"nativeEpisodeCount": primaryNativeCount,
			"mappedEpisodeCount": primaryNativeCount,
			"metadataComplete":   primaryNativeCount > 0,
			"metadataFresh":      true,
		},
	}

	associations := make([]map[string]any, 0)
	if s.store != nil && s.store.Core != nil {
		rows, qErr := s.store.Core.ReadDB().QueryContext(ctx, `
			SELECT id, external_id, title, episode_count, state, revision, updated_at
			FROM work_external_anchor
			WHERE primary_work_id = ? AND provider = 'tmdb_alias'
			ORDER BY updated_at DESC
		`, workID)
		if qErr == nil {
			defer rows.Close()
			for rows.Next() {
				var aid, extID, aTitle, st, updatedAt string
				var epCount, aRev int
				if rows.Scan(&aid, &extID, &aTitle, &epCount, &st, &aRev, &updatedAt) != nil {
					continue
				}
				secTMDB, _ := strconv.Atoi(extID)
				associations = append(associations, map[string]any{
					"id":              aid,
					"primaryTmdbId":   primaryTMDB,
					"secondaryTmdbId": secTMDB,
					"state":           st,
					"revision":        aRev,
					"updatedAt":       updatedAt,
				})
				if st == "active" && secTMDB > 0 {
					var mappedCnt int
					_ = s.store.Core.ReadDB().QueryRowContext(ctx, `
						SELECT COUNT(*) FROM episode_redirect WHERE anchor_id = ? AND state = 'active'
					`, aid).Scan(&mappedCnt)
					var secNativeCnt int
					_ = s.store.Core.ReadDB().QueryRowContext(ctx, `
						SELECT COUNT(*) FROM media_episode WHERE work_id = ?
					`, fmt.Sprintf("tv:%d", secTMDB)).Scan(&secNativeCnt)
					if secNativeCnt == 0 {
						secNativeCnt = epCount
					}
					if strings.TrimSpace(aTitle) == "" {
						aTitle = fmt.Sprintf("TMDB %d", secTMDB)
					}
					members = append(members, map[string]any{
						"tmdbId":             secTMDB,
						"title":              aTitle,
						"primary":            false,
						"nativeEpisodeCount": secNativeCnt,
						"mappedEpisodeCount": mappedCnt,
						"metadataComplete":   secNativeCnt > 0,
						"metadataFresh":      true,
					})
				}
			}
		}
	}

	WriteJSON(w, http.StatusOK, map[string]any{
		"seriesId":              workID,
		"requestedTmdbId":       requestedTMDB,
		"primaryTmdbId":         primaryTMDB,
		"revision":              revision,
		"commandsEnabled":       true,
		"executionSupported":    true,
		"executionState":        "ready",
		"members":               members,
		"associations":          associations,
		"associationsTruncated": false,
	})
}

func (s *Server) handleV6EpisodeIdentityEpisodes(w http.ResponseWriter, r *http.Request) {
	tmdbID, err := strconv.Atoi(strings.TrimSpace(r.PathValue("tmdbId")))
	if err != nil || tmdbID <= 0 {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "无效的 TMDB ID"})
		return
	}
	ctx := r.Context()
	_, primaryTMDB, _, revision := s.resolvePrimaryWork(ctx, tmdbID)
	nativeWorkID := fmt.Sprintf("tv:%d", tmdbID)

	seasonParam := strings.TrimSpace(r.URL.Query().Get("season"))
	episodeParam := strings.TrimSpace(r.URL.Query().Get("episode"))
	offset := 0
	if cur := strings.TrimSpace(r.URL.Query().Get("cursor")); cur != "" {
		if v, convErr := strconv.Atoi(cur); convErr == nil && v >= 0 {
			offset = v
		}
	}
	limit := 50
	if l, convErr := strconv.Atoi(strings.TrimSpace(r.URL.Query().Get("limit"))); convErr == nil && l > 0 && l <= 200 {
		limit = l
	}

	items := make([]map[string]any, 0)
	hasMore := false
	totalNative := 0

	if s.store != nil && s.store.Core != nil {
		_ = s.store.Core.ReadDB().QueryRowContext(ctx,
			`SELECT COUNT(*) FROM media_episode WHERE work_id = ?`, nativeWorkID,
		).Scan(&totalNative)

		// Load active redirects for this tmdbID if it is an alias
		type redirTarget struct {
			EpisodeID string
			Season    int
			Episode   int
		}
		redirects := make(map[string]redirTarget)
		if tmdbID != primaryTMDB {
			rRows, rErr := s.store.Core.ReadDB().QueryContext(ctx, `
				SELECT er.alias_season, er.alias_episode, er.canonical_episode_id, e.season_number, e.episode_number
				FROM episode_redirect er
				JOIN media_episode e ON e.id = er.canonical_episode_id
				WHERE er.alias_provider = 'tmdb_alias' AND er.alias_external_id = ? AND er.state = 'active'
			`, strconv.Itoa(tmdbID))
			if rErr == nil {
				defer rRows.Close()
				for rRows.Next() {
					var aSn, aEp, tSn, tEp int
					var canonID string
					if rRows.Scan(&aSn, &aEp, &canonID, &tSn, &tEp) == nil {
						redirects[fmt.Sprintf("%d:%d", aSn, aEp)] = redirTarget{
							EpisodeID: canonID, Season: tSn, Episode: tEp,
						}
					}
				}
			}
		}

		where := "WHERE work_id = ?"
		args := []any{nativeWorkID}
		if seasonParam != "" {
			if sn, convErr := strconv.Atoi(seasonParam); convErr == nil {
				where += " AND season_number = ?"
				args = append(args, sn)
			}
		}
		if episodeParam != "" {
			if en, convErr := strconv.Atoi(episodeParam); convErr == nil {
				where += " AND episode_number = ?"
				args = append(args, en)
			}
		}
		args = append(args, limit+1, offset)

		rows, qErr := s.store.Core.ReadDB().QueryContext(ctx,
			`SELECT id, season_number, episode_number, COALESCE(title, ''), COALESCE(air_date, '')
			 FROM media_episode `+where+`
			 ORDER BY season_number ASC, episode_number ASC
			 LIMIT ? OFFSET ?`,
			args...,
		)
		if qErr == nil {
			defer rows.Close()
			for rows.Next() {
				var epID, epTitle, airDate string
				var sn, en int
				if rows.Scan(&epID, &sn, &en, &epTitle, &airDate) != nil {
					continue
				}
				if len(items) == limit {
					hasMore = true
					break
				}
				mappingState := "native"
				var target any
				if tmdbID == primaryTMDB {
					target = map[string]any{
						"episodeId": epID,
						"output": map[string]any{
							"tmdbId":  primaryTMDB,
							"season":  sn,
							"episode": en,
						},
					}
				} else if rt, ok := redirects[fmt.Sprintf("%d:%d", sn, en)]; ok {
					mappingState = "mapped"
					target = map[string]any{
						"episodeId": rt.EpisodeID,
						"output": map[string]any{
							"tmdbId":  primaryTMDB,
							"season":  rt.Season,
							"episode": rt.Episode,
						},
					}
				} else {
					mappingState = "unmapped"
				}
				var airDateVal any
				if airDate != "" {
					airDateVal = airDate
				}
				items = append(items, map[string]any{
					"native": map[string]any{
						"tmdbId":  tmdbID,
						"season":  sn,
						"episode": en,
					},
					"title":        epTitle,
					"airDate":      airDateVal,
					"mappingState": mappingState,
					"target":       target,
				})
			}
		}
	}

	var nextCursor any
	if hasMore {
		nextCursor = strconv.Itoa(offset + limit)
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"tmdbId":           tmdbID,
		"primaryTmdbId":    primaryTMDB,
		"workRevision":     revision,
		"metadataRevision": revision,
		"metadataComplete": totalNative > 0,
		"metadataFresh":    true,
		"items":            items,
		"nextCursor":       nextCursor,
	})
}

func (s *Server) handleV6EpisodeIdentitySync(w http.ResponseWriter, r *http.Request) {
	tmdbID, err := strconv.Atoi(strings.TrimSpace(r.PathValue("tmdbId")))
	if err != nil || tmdbID <= 0 {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "无效的 TMDB ID"})
		return
	}
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "存储未就绪"})
		return
	}

	syncedEpisodes := 0
	workID := fmt.Sprintf("tv:%d", tmdbID)
	now := time.Now().UTC().Format(time.RFC3339)

	if s.tmdbClient != nil {
		ctx, cancel := context.WithTimeout(r.Context(), 20*time.Second)
		details, dErr := s.tmdbClient.TVDetails(ctx, tmdbID, true)
		if dErr == nil {
			var yearVal any
			if y := yearFromDate(details.FirstAirDate); y != nil {
				yearVal = y
			}
			_ = s.store.Core.Write(r.Context(), func(wctx context.Context, tx *sql.Tx) error {
				_, err := tx.ExecContext(wctx, `
					INSERT INTO media_work (id, media_type, primary_tmdb_id, title, original_title, year, airing_status, poster_path, updated_at)
					VALUES (?, 'tv', ?, ?, ?, ?, ?, ?, ?)
					ON CONFLICT(id) DO UPDATE SET
						title = excluded.title,
						original_title = excluded.original_title,
						airing_status = excluded.airing_status,
						poster_path = CASE WHEN excluded.poster_path != '' THEN excluded.poster_path ELSE media_work.poster_path END,
						updated_at = excluded.updated_at
				`, workID, tmdbID, details.Name, details.OriginalName, yearVal, details.Status, details.PosterPath, now)
				return err
			})

			seasonsSynced := 0
			for _, sn := range details.Seasons {
				if sn.SeasonNumber <= 0 {
					continue
				}
				if seasonsSynced >= 10 {
					break
				}
				eps, eErr := s.tmdbClient.TVSeasonEpisodes(ctx, tmdbID, sn.SeasonNumber)
				if eErr != nil {
					continue
				}
				seasonsSynced++
				_ = s.store.Core.Write(r.Context(), func(wctx context.Context, tx *sql.Tx) error {
					for _, ep := range eps {
						epID := fmt.Sprintf("%s:S%02dE%02d", workID, ep.SeasonNumber, ep.EpisodeNumber)
						_, _ = tx.ExecContext(wctx, `
							INSERT INTO media_episode (id, work_id, season_number, episode_number, air_date, title, runtime_minutes)
							VALUES (?, ?, ?, ?, ?, ?, ?)
							ON CONFLICT(work_id, season_number, episode_number) DO UPDATE SET
								air_date = CASE WHEN excluded.air_date != '' THEN excluded.air_date ELSE media_episode.air_date END,
								title = CASE WHEN excluded.title != '' THEN excluded.title ELSE media_episode.title END,
								runtime_minutes = COALESCE(excluded.runtime_minutes, media_episode.runtime_minutes)
						`, epID, workID, ep.SeasonNumber, ep.EpisodeNumber, ep.AirDate, ep.Name, ep.Runtime)
						syncedEpisodes++
					}
					return nil
				})
			}
		}
		cancel()
	}

	jobID := "sync_" + randomHex(6)
	s.logEvent("INFO", "identity", fmt.Sprintf("已同步 TMDB %d 剧集资料（写入 %d 集）", tmdbID, syncedEpisodes))
	WriteJSON(w, http.StatusAccepted, map[string]any{
		"jobId":        jobID,
		"state":        "succeeded",
		"deduplicated": false,
		"syncedCount":  syncedEpisodes,
	})
}

type epCoordinate struct {
	TMDBID  int `json:"tmdbId"`
	Season  int `json:"season"`
	Episode int `json:"episode"`
}

type assocPairInput struct {
	Source epCoordinate `json:"source"`
	Target epCoordinate `json:"target"`
}

func (s *Server) handleV6EpisodeIdentityAssociate(w http.ResponseWriter, r *http.Request) {
	assocID := strings.TrimSpace(r.PathValue("associationId"))
	if assocID == "" {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "缺少关联 ID"})
		return
	}
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "存储未就绪"})
		return
	}

	var req struct {
		PrimaryTMDBID             int              `json:"primaryTmdbId"`
		SecondaryTMDBID           int              `json:"secondaryTmdbId"`
		ConfirmedPrimaryTMDBID    int              `json:"confirmedPrimaryTmdbId"`
		ExpectedPrimaryRevision   int              `json:"expectedPrimaryRevision"`
		ExpectedSecondaryRevision int              `json:"expectedSecondaryRevision"`
		Pairs                     []assocPairInput `json:"pairs"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "关联参数格式无效"})
		return
	}
	if req.PrimaryTMDBID <= 0 || req.SecondaryTMDBID <= 0 || req.PrimaryTMDBID == req.SecondaryTMDBID {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "主条目与关联条目的 TMDB ID 不能相同且必须有效"})
		return
	}
	if req.ConfirmedPrimaryTMDBID != 0 && req.ConfirmedPrimaryTMDBID != req.PrimaryTMDBID {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "确认的主 TMDB ID 不一致"})
		return
	}

	ctx := r.Context()
	primaryWorkID, resolvedPrimary, _, currentRev := s.resolvePrimaryWork(ctx, req.PrimaryTMDBID)
	if resolvedPrimary != req.PrimaryTMDBID {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "所选主条目已被关联为其他作品的别名"})
		return
	}
	if req.ExpectedPrimaryRevision > 0 && req.ExpectedPrimaryRevision != currentRev {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "作品资料已变化，请刷新后重试"})
		return
	}

	// Cycle guard: ensure secondary is not itself a primary with active child anchors
	secWorkID := fmt.Sprintf("tv:%d", req.SecondaryTMDBID)
	var childAnchors int
	_ = s.store.Core.ReadDB().QueryRowContext(ctx, `
		SELECT COUNT(*) FROM work_external_anchor
		WHERE primary_work_id = ? AND provider = 'tmdb_alias' AND state = 'active'
	`, secWorkID).Scan(&childAnchors)
	if childAnchors > 0 {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "另一条目自身已有关联子条目，请先撤回其关联"})
		return
	}

	secTitle := fmt.Sprintf("TMDB %d", req.SecondaryTMDBID)
	var dbSecTitle string
	if s.store.Core.ReadDB().QueryRowContext(ctx, `SELECT title FROM media_work WHERE id = ?`, secWorkID).Scan(&dbSecTitle) == nil && dbSecTitle != "" {
		secTitle = dbSecTitle
	} else if s.tmdbClient != nil {
		tctx, cancel := context.WithTimeout(ctx, 6*time.Second)
		if details, tErr := s.tmdbClient.TVDetails(tctx, req.SecondaryTMDBID, false); tErr == nil && details.Name != "" {
			secTitle = details.Name
		}
		cancel()
	}

	now := time.Now().UTC().Format(time.RFC3339)
	secExtID := strconv.Itoa(req.SecondaryTMDBID)

	err := s.store.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		// Ensure primary work exists
		_, _ = tx.ExecContext(wctx, `
			INSERT OR IGNORE INTO media_work (id, media_type, primary_tmdb_id, title, updated_at)
			VALUES (?, 'tv', ?, ?, ?)
		`, primaryWorkID, req.PrimaryTMDBID, fmt.Sprintf("TMDB %d", req.PrimaryTMDBID), now)

		// Withdraw any prior active anchor for the same external_id before activating assocID
		_, _ = tx.ExecContext(wctx, `
			UPDATE work_external_anchor SET state = 'withdrawn', revision = revision + 1, updated_at = ?
			WHERE provider = 'tmdb_alias' AND external_id = ? AND state = 'active' AND id != ?
		`, now, secExtID, assocID)

		_, err := tx.ExecContext(wctx, `
			INSERT INTO work_external_anchor
				(id, primary_work_id, provider, external_id, title, aliases_json, first_air_date, episode_count, state, revision, snapshot_json, audit_json, created_at, updated_at)
			VALUES (?, ?, 'tmdb_alias', ?, ?, '[]', '', ?, 'active', 1, '{}', '{}', ?, ?)
			ON CONFLICT(id) DO UPDATE SET
				primary_work_id = excluded.primary_work_id,
				title = excluded.title,
				episode_count = excluded.episode_count,
				state = 'active',
				revision = work_external_anchor.revision + 1,
				updated_at = excluded.updated_at
		`, assocID, primaryWorkID, secExtID, secTitle, len(req.Pairs), now, now)
		if err != nil {
			return err
		}

		for _, pair := range req.Pairs {
			canonEpID := fmt.Sprintf("%s:S%02dE%02d", primaryWorkID, pair.Target.Season, pair.Target.Episode)
			_, _ = tx.ExecContext(wctx, `
				INSERT OR IGNORE INTO media_episode (id, work_id, season_number, episode_number)
				VALUES (?, ?, ?, ?)
			`, canonEpID, primaryWorkID, pair.Target.Season, pair.Target.Episode)
			var existingCanonID string
			if tx.QueryRowContext(wctx,
				`SELECT id FROM media_episode WHERE work_id = ? AND season_number = ? AND episode_number = ?`,
				primaryWorkID, pair.Target.Season, pair.Target.Episode,
			).Scan(&existingCanonID) == nil && existingCanonID != "" {
				canonEpID = existingCanonID
			}

			redirID := fmt.Sprintf("redir_%s_%d_%d", assocID, pair.Source.Season, pair.Source.Episode)
			_, _ = tx.ExecContext(wctx, `
				UPDATE episode_redirect SET state = 'withdrawn', updated_at = ?
				WHERE alias_provider = 'tmdb_alias' AND alias_external_id = ? AND alias_season = ? AND alias_episode = ? AND state = 'active' AND id != ?
			`, now, secExtID, pair.Source.Season, pair.Source.Episode, redirID)
			_, err := tx.ExecContext(wctx, `
				INSERT INTO episode_redirect
					(id, anchor_id, alias_provider, alias_external_id, alias_season, alias_episode, canonical_episode_id, state, updated_at)
				VALUES (?, ?, 'tmdb_alias', ?, ?, ?, ?, 'active', ?)
				ON CONFLICT(id) DO UPDATE SET
					canonical_episode_id = excluded.canonical_episode_id,
					state = 'active',
					updated_at = excluded.updated_at
			`, redirID, assocID, secExtID, pair.Source.Season, pair.Source.Episode, canonEpID, now)
			if err != nil {
				return err
			}
		}
		return nil
	})
	if err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}

	s.logEvent("INFO", "identity", fmt.Sprintf("已保存作品关联 TMDB %d -> 主 TMDB %d（%d 对逐集映射）", req.SecondaryTMDBID, req.PrimaryTMDBID, len(req.Pairs)))
	WriteJSON(w, http.StatusOK, map[string]any{
		"associationId": assocID,
		"state":         "active",
		"rematch":       len(req.Pairs),
		"held":          0,
		"unchanged":     0,
	})
}

func (s *Server) handleV6EpisodeIdentityWithdraw(w http.ResponseWriter, r *http.Request) {
	assocID := strings.TrimSpace(r.PathValue("associationId"))
	if assocID == "" || s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "关联记录不存在"})
		return
	}

	var req struct {
		ExpectedRevision int `json:"expectedRevision"`
	}
	_ = json.NewDecoder(r.Body).Decode(&req)

	var currentRev int
	var extID string
	if err := s.store.Core.ReadDB().QueryRowContext(r.Context(),
		`SELECT revision, external_id FROM work_external_anchor WHERE id = ?`, assocID,
	).Scan(&currentRev, &extID); err != nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "关联记录不存在"})
		return
	}
	if req.ExpectedRevision > 0 && req.ExpectedRevision != currentRev {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "关联版本已变化，请刷新后重试"})
		return
	}

	now := time.Now().UTC().Format(time.RFC3339)
	var affectedRedirs int64
	err := s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		if _, err := tx.ExecContext(ctx, `
			UPDATE work_external_anchor SET state = 'withdrawn', revision = revision + 1, updated_at = ?
			WHERE id = ?
		`, now, assocID); err != nil {
			return err
		}
		res, err := tx.ExecContext(ctx, `
			UPDATE episode_redirect SET state = 'withdrawn', updated_at = ?
			WHERE anchor_id = ? AND state = 'active'
		`, now, assocID)
		if err != nil {
			return err
		}
		affectedRedirs, _ = res.RowsAffected()
		return nil
	})
	if err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}

	s.logEvent("INFO", "identity", fmt.Sprintf("已撤回作品关联 %s（TMDB %s，影响 %d 条逐集映射）", assocID, extID, affectedRedirs))
	WriteJSON(w, http.StatusOK, map[string]any{
		"associationId": assocID,
		"state":         "withdrawn",
		"rematch":       affectedRedirs,
		"held":          0,
		"unchanged":     0,
	})
}

func (s *Server) handleV6SourceNumberingPreview(w http.ResponseWriter, r *http.Request) {
	tmdbID, err := strconv.Atoi(strings.TrimSpace(r.PathValue("tmdbId")))
	if err != nil || tmdbID <= 0 {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "无效的 TMDB ID"})
		return
	}
	workID := fmt.Sprintf("tv:%d", tmdbID)
	reviews := make([]map[string]any, 0)
	if s.store != nil && s.store.Core != nil {
		rows, qErr := s.store.Core.ReadDB().QueryContext(r.Context(), `
			SELECT id, source_origin, source_season, source_ep_start, source_ep_end
			FROM numbering_segment_rule
			WHERE work_id = ? AND state = 'active'
			ORDER BY source_season ASC, source_ep_start ASC
		`, workID)
		if qErr == nil {
			defer rows.Close()
			for rows.Next() {
				var rid, origin string
				var sSn, sStart, sEnd int
				if rows.Scan(&rid, &origin, &sSn, &sStart, &sEnd) == nil {
					cnt := sEnd - sStart + 1
					if cnt < 1 {
						cnt = 1
					}
					reviews = append(reviews, map[string]any{
						"reviewId":     rid,
						"releaseLabel": origin,
						"sourceSeason": sSn,
						"firstEpisode": sStart,
						"lastEpisode":  sEnd,
						"episodeCount": cnt,
					})
				}
			}
		}
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"proposals":    []any{},
		"releaseLabel": "",
		"reviews":      reviews,
	})
}

func (s *Server) handleV6SourceNumberingRevoke(w http.ResponseWriter, r *http.Request) {
	tmdbID, err := strconv.Atoi(strings.TrimSpace(r.PathValue("tmdbId")))
	reviewID := strings.TrimSpace(r.PathValue("reviewId"))
	if err != nil || tmdbID <= 0 || reviewID == "" {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "参数无效"})
		return
	}
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "编号记录不存在"})
		return
	}
	workID := fmt.Sprintf("tv:%d", tmdbID)
	now := time.Now().UTC().Format(time.RFC3339)
	var affected int64
	err = s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		res, err := tx.ExecContext(ctx, `
			UPDATE numbering_segment_rule SET state = 'withdrawn', updated_at = ?
			WHERE id = ? AND work_id = ? AND state = 'active'
		`, now, reviewID, workID)
		if err != nil {
			return err
		}
		affected, _ = res.RowsAffected()
		return nil
	})
	if err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	if affected == 0 {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "编号记录不存在或已撤回"})
		return
	}
	s.logEvent("INFO", "identity", fmt.Sprintf("已撤回 TMDB %d 来源编号规则 %s", tmdbID, reviewID))
	WriteJSON(w, http.StatusOK, map[string]any{"revoked": true})
}
