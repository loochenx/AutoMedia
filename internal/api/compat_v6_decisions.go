package api

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/http"
	"strconv"
	"strings"
	"time"

	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/pansou"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/storage/pathmap"
)

type v6TaskContext struct {
	ID                 string
	WorkID             string
	CanonicalEpisodeID string
	WorkTitle          string
	TMDBID             int
	SubscriptionID     string
	Season             int
	Episode            int
	TriggerType        string
	TriggerRefID       string
	Lane               string
	Stage              string
	Status             string
	SelectedResourceID string
	FailureCode        string
	FailureReason      string
	RetryCount         int
	CreatedAt          string
	UpdatedAt          string
	HasOrderRow        bool
}

func (s *Server) registerV6DecisionRoutes() {
	// Decision Inbox & Review Queues
	s.mux.HandleFunc("GET /api/v1/reviews/inbox", s.withV6Auth(s.handleV6ReviewsInbox))
	s.mux.HandleFunc("GET /api/v1/reviews/page", s.withV6Auth(s.handleV6ReviewsPage))
	s.mux.HandleFunc("GET /api/v1/reviews", s.withV6Auth(s.handleV6ReviewsList))

	// Task Detail, Candidates, Selection & Manual Controls
	s.mux.HandleFunc("POST /api/v1/tasks/batch-retry", s.withV6Auth(s.handleV6TasksBatchRetry))
	s.mux.HandleFunc("GET /api/v1/tasks/{taskId}", s.withV6Auth(s.handleV6TaskDetail))
	s.mux.HandleFunc("GET /api/v1/tasks/{taskId}/candidates", s.withV6Auth(s.handleV6TaskCandidates))
	s.mux.HandleFunc("POST /api/v1/tasks/{taskId}/candidates/refresh", s.withV6Auth(s.handleV6TaskCandidatesRefresh))
	s.mux.HandleFunc("POST /api/v1/tasks/{taskId}/candidates/check", s.withV6Auth(s.handleV6TaskCandidatesCheck))
	s.mux.HandleFunc("POST /api/v1/tasks/{taskId}/select-candidate", s.withV6Auth(s.handleV6TaskSelectCandidate))
	s.mux.HandleFunc("POST /api/v1/tasks/{taskId}/retry", s.withV6Auth(s.handleV6TaskRetry))
	s.mux.HandleFunc("POST /api/v1/tasks/{taskId}/cancel", s.withV6Auth(s.handleV6TaskCancel))
	s.mux.HandleFunc("GET /api/v1/tasks/{taskId}/transfer-files", s.withV6Auth(s.handleV6TaskTransferFiles))
	s.mux.HandleFunc("GET /api/v1/tasks/{taskId}/prior-file-preflight", s.withV6Auth(s.handleV6TaskPriorFilePreflight))
	s.mux.HandleFunc("POST /api/v1/tasks/{taskId}/confirm-file", s.withV6Auth(s.handleV6TaskShadowWriteAction("confirm_file", "确认转存文件")))
	s.mux.HandleFunc("POST /api/v1/tasks/{taskId}/adopt-existing", s.withV6Auth(s.handleV6TaskShadowWriteAction("adopt_existing", "采纳已有文件")))
	s.mux.HandleFunc("POST /api/v1/tasks/{taskId}/replace-source", s.withV6Auth(s.handleV6TaskShadowWriteAction("replace_source", "替换来源重下")))
	s.mux.HandleFunc("POST /api/v1/tasks/{taskId}/recheck-transfer-files", s.withV6Auth(s.handleV6RecheckOriginal))

	s.mux.HandleFunc("GET /api/v1/jobs/{id}/diagnostics", s.withV6Auth(s.handleV7JobDiagnostics))
	s.mux.HandleFunc("GET /api/v1/jobs/{id}/transfer-facts", s.withV6Auth(s.handleV6TransferFacts))
	// Transfer Batch Details
	s.mux.HandleFunc("GET /api/v1/transfers", s.withV6Auth(s.handleV6TransfersList))
	s.mux.HandleFunc("GET /api/v1/transfers/{id}", s.withV6Auth(s.handleV6TransferDetail))

	// Manual Pack Fill
	s.mux.HandleFunc("GET /api/v1/subscriptions/{id}/pack/scan", s.withV6Auth(s.handleV6PackScanResume))
	s.mux.HandleFunc("POST /api/v1/subscriptions/{id}/pack/scan", s.withV6Auth(s.handleV6PackScanStart))
	s.mux.HandleFunc("GET /api/v1/subscriptions/{id}/pack/scan/{jobId}", s.withV6Auth(s.handleV6PackScanStatus))
	s.mux.HandleFunc("POST /api/v1/subscriptions/{id}/pack/commit", s.withV6Auth(s.handleV6PackCommit))
	s.mux.HandleFunc("GET /api/v1/subscriptions/{id}/pack/operations/{operationId}", s.withV6Auth(s.handleV6PackOperationStatus))
}

// Shared by task details and diagnostics: an exact ID wins; a legacy episode alias
// resolves deterministically even when multiple updates have second precision.
const lookupOrderSQL = ` WHERE id=? OR canonical_episode_id=? ORDER BY (id=?) DESC,updated_at DESC,id DESC LIMIT 1`
const lookupJobSQL = ` WHERE id IN (?,?) ORDER BY (id=?) DESC LIMIT 1`

func (s *Server) resolveTaskContext(ctx context.Context, taskID string) (v6TaskContext, bool) {
	taskID = strings.TrimPrefix(strings.TrimPrefix(strings.TrimSpace(taskID), "job:"), "media:")
	if taskID == "" || s.store == nil {
		return v6TaskContext{}, false
	}

	var tc v6TaskContext
	if s.store.Runtime != nil {
		err := s.store.Runtime.ReadDB().QueryRowContext(ctx, `
			SELECT id, work_id, canonical_episode_id, trigger_type, trigger_ref_id, lane, stage, status,
			       selected_resource_id, failure_code, failure_reason, retry_count, created_at, updated_at
			FROM acquisition_order`+lookupOrderSQL, taskID, taskID, taskID).Scan(
			&tc.ID, &tc.WorkID, &tc.CanonicalEpisodeID, &tc.TriggerType, &tc.TriggerRefID,
			&tc.Lane, &tc.Stage, &tc.Status, &tc.SelectedResourceID, &tc.FailureCode,
			&tc.FailureReason, &tc.RetryCount, &tc.CreatedAt, &tc.UpdatedAt,
		)
		if err == nil {
			tc.HasOrderRow = true
		}
	}

	if s.store.Core != nil {
		if tc.HasOrderRow {
			_ = s.store.Core.ReadDB().QueryRowContext(ctx,
				`SELECT title, primary_tmdb_id FROM media_work WHERE id = ?`, tc.WorkID,
			).Scan(&tc.WorkTitle, &tc.TMDBID)
			_ = s.store.Core.ReadDB().QueryRowContext(ctx,
				`SELECT season_number, episode_number FROM media_episode WHERE id = ?`, tc.CanonicalEpisodeID,
			).Scan(&tc.Season, &tc.Episode)
			if tc.TriggerRefID != "" {
				tc.SubscriptionID = tc.TriggerRefID
			} else {
				_ = s.store.Core.ReadDB().QueryRowContext(ctx,
					`SELECT id FROM subscription WHERE work_id = ? AND status != 'archived' ORDER BY created_at DESC LIMIT 1`,
					tc.WorkID,
				).Scan(&tc.SubscriptionID)
			}
			return tc, true
		}

		// Fallback: treat taskId as canonical_episode_id (e.g. from /subscriptions/gaps)
		var workID, workTitle string
		var tmdbID, sn, en int
		err := s.store.Core.ReadDB().QueryRowContext(ctx, `
			SELECT e.work_id, w.title, w.primary_tmdb_id, e.season_number, e.episode_number
			FROM media_episode e
			JOIN media_work w ON w.id = e.work_id
			WHERE e.id = ?
		`, taskID).Scan(&workID, &workTitle, &tmdbID, &sn, &en)
		if err == nil {
			now := time.Now().UTC().Format(time.RFC3339)
			tc = v6TaskContext{
				ID:                 taskID,
				WorkID:             workID,
				CanonicalEpisodeID: taskID,
				WorkTitle:          workTitle,
				TMDBID:             tmdbID,
				Season:             sn,
				Episode:            en,
				TriggerType:        "subscription",
				Lane:               "unattended",
				Stage:              "select",
				Status:             "waiting_resource",
				CreatedAt:          now,
				UpdatedAt:          now,
				HasOrderRow:        false,
			}
			_ = s.store.Core.ReadDB().QueryRowContext(ctx,
				`SELECT id FROM subscription WHERE work_id = ? AND status='active' AND (season_number IS NULL OR season_number=?) ORDER BY created_at DESC LIMIT 1`,
				workID, sn,
			).Scan(&tc.SubscriptionID)
			tc.TriggerRefID = tc.SubscriptionID
			return tc, true
		}
	}

	if tc.HasOrderRow {
		return tc, true
	}
	return v6TaskContext{}, false
}

func (s *Server) formatTaskObject(tc v6TaskContext) map[string]any {
	var subID any
	if tc.SubscriptionID != "" {
		subID = tc.SubscriptionID
	}
	var failCode, failReason, selectedRes any
	if tc.FailureCode != "" {
		failCode = tc.FailureCode
	}
	if tc.FailureReason != "" {
		failReason = tc.FailureReason
	}
	if tc.SelectedResourceID != "" {
		selectedRes = tc.SelectedResourceID
	}
	return map[string]any{
		"id":                 tc.ID,
		"workId":             tc.WorkID,
		"canonicalEpisodeId": tc.CanonicalEpisodeID,
		"subscriptionId":     subID,
		"title":              tc.WorkTitle,
		"tmdbId":             tc.TMDBID,
		"season":             tc.Season,
		"episode":            tc.Episode,
		"triggerType":        tc.TriggerType,
		"lane":               tc.Lane,
		"stage":              tc.Stage,
		"state":              tc.Status,
		"status":             tc.Status,
		"selectedResourceId": selectedRes,
		"failureCode":        failCode,
		"failureReason":      failReason,
		"retryCount":         tc.RetryCount,
		"shadowMode":         s.isShadowMode(),
		"createdAt":          tc.CreatedAt,
		"updatedAt":          tc.UpdatedAt,
	}
}

func transferLabelForType(transferType string) string {
	switch transferType {
	case "magnet":
		return "磁力链接"
	case "ed2k":
		return "ed2k 链接"
	default:
		return "115 分享"
	}
}

func classifyCoverageKind(coverageLabel string) (string, int) {
	c := strings.ToUpper(strings.TrimSpace(coverageLabel))
	if c == "" {
		return "unknown", 0
	}
	if strings.Contains(c, "-") || strings.Contains(c, "全") || strings.Contains(c, "PACK") {
		return "season_pack", 0
	}
	var sn, ep int
	if _, err := fmt.Sscanf(c, "S%dE%d", &sn, &ep); err == nil && ep > 0 {
		return "single_episode", 1
	}
	return "unknown", 0
}

func (s *Server) loadTaskCandidates(ctx context.Context, tc v6TaskContext) []map[string]any {
	out := make([]map[string]any, 0)
	if s.store == nil || s.store.Runtime == nil || tc.WorkID == "" {
		return out
	}

	rows, err := s.store.Runtime.ReadDB().QueryContext(ctx, `
		SELECT id, title, work_title, share_url, access_code, link_type, provider, source_name,
		       matched, blocked, resolve_reason, coverage_label, link_state, published_at, checked_at, updated_at
		FROM discovered_resource
		WHERE work_id = ?
		ORDER BY matched DESC, blocked ASC,
		         CASE link_state WHEN 'available' THEN 0 WHEN 'unchecked' THEN 1 WHEN 'suspected' THEN 2 ELSE 3 END,
		         updated_at DESC
		LIMIT 50
	`, tc.WorkID)
	if err != nil {
		return out
	}
	defer rows.Close()

	for rows.Next() {
		var id, title, workTitle, shareURL, accessCode, linkType, prov, sourceName, reason, cov, state, pubAt, checkedAt, updatedAt string
		var matched, blocked int
		if rows.Scan(&id, &title, &workTitle, &shareURL, &accessCode, &linkType, &prov, &sourceName, &matched, &blocked, &reason, &cov, &state, &pubAt, &checkedAt, &updatedAt) != nil {
			continue
		}
		tType := transferTypeForLink(linkType)
		covKind, covCount := classifyCoverageKind(cov)
		var blockCode any
		if blocked == 1 {
			blockCode = "blocked_sibling"
		} else if state == "permanent_invalid" {
			blockCode = "dead_link"
		}
		displayName := title
		if workTitle != "" && cov != "" {
			displayName = workTitle + " · " + cov
		}
		out = append(out, map[string]any{
			"id":                            id,
			"resourceId":                    id,
			"title":                         title,
			"displayName":                   displayName,
			"source":                        sourceName,
			"provider":                      prov,
			"shareURL":                      shareURL,
			"accessCode":                    accessCode,
			"transferType":                  tType,
			"transferLabel":                 transferLabelForType(tType),
			"linkState":                     state,
			"linkCheckApplicable":           linkType == "pan115_share",
			"coverageKind":                  covKind,
			"coverageLabel":                 cov,
			"coveredEpisodeCount":           covCount,
			"matched":                       matched == 1,
			"blocked":                       blocked == 1,
			"resolveReason":                 reason,
			"requiresNumberingConfirmation": false,
			"selectionBlockCode":            blockCode,
			"selected":                      tc.SelectedResourceID != "" && tc.SelectedResourceID == id,
			"publishedAt":                   pubAt,
			"checkedAt":                     checkedAt,
			"updatedAt":                     updatedAt,
		})
	}
	return out
}

// This predicate is shared by the two projections below: an order can only
// cede its inbox decision to a transfer that actually appears in the inbox.
const unresolvedTransferDecision = `(t.state='unknown_remote' OR
    (t.state IN ('failed','cancelled') AND t.error_code='unknown_remote') OR
    (t.state='polling' AND EXISTS (
        SELECT 1 FROM order_transfer_link held_link
        JOIN acquisition_order held_order ON held_order.id=held_link.order_id
        WHERE held_link.transfer_id=t.id
          AND held_order.status='waiting_user' AND held_order.failure_code='unknown_remote')))`

func (s *Server) handleV6ReviewsInbox(w http.ResponseWriter, r *http.Request) {
	ctx := r.Context()
	now := time.Now().UTC().Format(time.RFC3339)
	decisionIDFilter := strings.TrimSpace(r.URL.Query().Get("decisionId"))
	limit := 40
	if l, err := strconv.Atoi(r.URL.Query().Get("limit")); err == nil && l > 0 && l <= 100 {
		limit = l
	}
	offset := 0
	if cur := strings.TrimSpace(r.URL.Query().Get("cursor")); cur != "" && decisionIDFilter == "" {
		if o, err := strconv.Atoi(cur); err == nil && o >= 0 {
			offset = o
		}
	}

	unavailable := func() {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "暂时无法读取待办，请刷新后重试"})
	}
	pageItems := make([]map[string]any, 0, limit)
	counts := map[string]int{"all": 0, "episode": 0, "transfer": 0, "conflict": 0}
	total := 0
	// Count the entire eligible projection, not just a capped SQL prefix. Keep
	// numeric cursor semantics (one-based position after each item) shared by
	// list, next and return; only expand metadata for rows on the requested page.
	accept := func(bucket string, matches bool) bool {
		counts[bucket]++
		counts["all"]++
		if !matches {
			return false
		}
		total++
		return total > offset && total-offset <= limit
	}
	var aliasTransferID string
	if s.store != nil && s.store.Runtime != nil {
		archived := make(map[string]bool)
		if s.store.Core != nil {
			subRows, err := s.store.Core.ReadDB().QueryContext(ctx, `SELECT id FROM subscription WHERE status='archived'`)
			if err != nil {
				unavailable()
				return
			}
			for subRows.Next() {
				var id string
				if err := subRows.Scan(&id); err != nil {
					subRows.Close()
					unavailable()
					return
				}
				archived[id] = true
			}
			err = subRows.Err()
			subRows.Close()
			if err != nil {
				unavailable()
				return
			}
		}

		// Read both halves from one SQLite snapshot. Without this, an order
		// changing while the two queries run can lose its decision entirely.
		tx, err := s.store.Runtime.ReadDB().BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
		if err != nil {
			unavailable()
			return
		}
		defer tx.Rollback()
		// 1. Pending / failed acquisition orders
		rows, err := tx.QueryContext(ctx, `
			SELECT o.id, o.work_id, o.canonical_episode_id, o.trigger_type, o.trigger_ref_id, o.stage, o.status,
			       o.failure_code, o.failure_reason, o.updated_at,
			       COALESCE((SELECT t.id
			          FROM order_transfer_link l JOIN transfer_execution t ON t.id=l.transfer_id
			          WHERE l.order_id=o.id AND o.failure_code='unknown_remote' AND `+unresolvedTransferDecision+`
			          ORDER BY t.updated_at DESC,t.id ASC LIMIT 1), '')
			FROM acquisition_order o
			WHERE o.status IN ('waiting_user', 'failed')
			ORDER BY o.updated_at DESC, o.id ASC
		`)
		if err != nil {
			unavailable()
			return
		}
		{
			defer rows.Close()
			for rows.Next() {
				var id, workID, epID, trigType, trigRef, stage, status, failCode, failReason, updatedAt, ownedTransfer string
				if rows.Scan(&id, &workID, &epID, &trigType, &trigRef, &stage, &status, &failCode, &failReason, &updatedAt, &ownedTransfer) != nil {
					unavailable()
					return
				}
				if ownedTransfer != "" {
					// Old job/media decision bookmarks still lead to the same held
					// evidence; the list and its totals contain only the transfer.
					if decisionIDFilter == "job:"+id || decisionIDFilter == "media:"+id || decisionIDFilter == id {
						aliasTransferID = ownedTransfer
					}
					continue
				}
				if archived[trigRef] {
					continue
				}
				kind := "job"
				itemID := "job:" + id
				if trigType == "auto_upgrade" || trigType == "manual_wash" {
					kind = "upgrade"
				}
				if trigType == "subscription" && failCode != "unknown_remote" {
					kind = "media"
					itemID = "media:" + id
				}
				if decisionIDFilter == "job:"+id {
					itemID = decisionIDFilter
				}
				var transferReview any
				bucket := "episode"
				if stage == "transfer" || strings.Contains(failCode, "transfer") {
					bucket = "transfer"
					transferReview = "files"
				}
				if !accept(bucket, decisionIDFilter == "" || decisionIDFilter == itemID || decisionIDFilter == id) {
					continue
				}
				workTitle := workID
				var tmdbID, sn, en int
				subID := trigRef
				if s.store.Core != nil {
					_ = s.store.Core.ReadDB().QueryRowContext(ctx,
						`SELECT title, primary_tmdb_id FROM media_work WHERE id = ?`, workID,
					).Scan(&workTitle, &tmdbID)
					_ = s.store.Core.ReadDB().QueryRowContext(ctx,
						`SELECT season_number, episode_number FROM media_episode WHERE id = ?`, epID,
					).Scan(&sn, &en)
					if subID == "" {
						_ = s.store.Core.ReadDB().QueryRowContext(ctx,
							`SELECT id FROM subscription WHERE work_id = ? AND status != 'archived' ORDER BY created_at DESC LIMIT 1`,
							workID,
						).Scan(&subID)
					}
				}
				title := workTitle
				if sn > 0 || en > 0 {
					title = fmt.Sprintf("%s S%02dE%02d", workTitle, sn, en)
				}
				reason := strings.TrimSpace(failReason)
				if reason == "" {
					if status == "waiting_user" {
						reason = "等待人工确认资源或选源"
					} else {
						reason = "获取失败，需要人工处理或重试"
					}
				}
				if kind == "media" {
					reason = "source_choice"
				}
				item := map[string]any{
					"id":                 itemID,
					"cursor":             strconv.Itoa(counts["all"]),
					"kind":               kind,
					"ownerId":            id,
					"itemId":             nil,
					"title":              title,
					"reason":             reason,
					"updatedAt":          updatedAt,
					"fileEvidence":       nil,
					"transferReview":     transferReview,
					"numberingEpisodeId": epID,
				}
				if subID != "" {
					item["subscriptionId"] = subID
				}
				if sn > 0 {
					item["season"] = sn
				}
				if en > 0 {
					item["episode"] = en
				}
				if tmdbID > 0 {
					item["numberingTmdbId"] = tmdbID
				}
				pageItems = append(pageItems, item)
			}
			if rows.Err() != nil {
				unavailable()
				return
			}
			rows.Close()
		}

		// Terminal attempts remain in transfer history. Polling alone is
		// background progress; only a held order makes it a human review.
		tRows, tErr := tx.QueryContext(ctx, `
			SELECT t.id, t.updated_at
			FROM transfer_execution t
			WHERE `+unresolvedTransferDecision+`
			ORDER BY t.updated_at DESC, t.id ASC
		`)
		if tErr != nil {
			unavailable()
			return
		}
		{
			defer tRows.Close()
			for tRows.Next() {
				var id, updatedAt string
				if tRows.Scan(&id, &updatedAt) != nil {
					unavailable()
					return
				}
				itemID := "transfer:" + id
				matches := decisionIDFilter == "" || decisionIDFilter == itemID || decisionIDFilter == id || aliasTransferID == id
				if !accept("transfer", matches) {
					continue
				}
				if aliasTransferID == id {
					itemID = decisionIDFilter
				}
				pageItems = append(pageItems, map[string]any{
					"id":             itemID,
					"cursor":         strconv.Itoa(counts["all"]),
					"kind":           "import",
					"ownerId":        id,
					"itemId":         nil,
					"title":          "转存批次 " + id,
					"reason":         "original_request",
					"updatedAt":      updatedAt,
					"fileEvidence":   nil,
					"transferReview": "timeout",
				})
			}
			if tRows.Err() != nil {
				unavailable()
				return
			}
			tRows.Close()
		}
		if err := tx.Commit(); err != nil {
			unavailable()
			return
		}
	}

	var nextCursor any
	if offset < total && limit < total-offset {
		nextCursor = strconv.Itoa(offset + limit)
	}

	WriteJSON(w, http.StatusOK, map[string]any{
		"asOf":       now,
		"items":      pageItems,
		"nextCursor": nextCursor,
		"total":      total,
		"counts":     counts,
	})
}

func (s *Server) loadResourceReviews(ctx context.Context, upgradeOnly bool) []map[string]any {
	items := make([]map[string]any, 0)
	if s.store == nil || s.store.Runtime == nil {
		return items
	}
	query := `
		SELECT id, work_id, canonical_episode_id, trigger_type, stage, failure_code, failure_reason
		FROM acquisition_order
		WHERE status = 'waiting_user'
	`
	if upgradeOnly {
		query += ` AND trigger_type IN ('auto_upgrade', 'manual_wash')`
	}
	query += ` ORDER BY updated_at DESC, id ASC LIMIT 200`

	rows, err := s.store.Runtime.ReadDB().QueryContext(ctx, query)
	if err != nil {
		return items
	}
	defer rows.Close()
	for rows.Next() {
		var id, workID, epID, trigType, stage, failCode, failReason string
		if rows.Scan(&id, &workID, &epID, &trigType, &stage, &failCode, &failReason) != nil {
			continue
		}
		category := "file_selection"
		switch {
		case trigType == "auto_upgrade" || trigType == "manual_wash":
			category = "version_choice"
		case strings.Contains(failCode, "identity") || strings.Contains(failCode, "conflict"):
			category = "identity_conflict"
		case strings.Contains(failCode, "spec"):
			category = "media_spec"
		}
		reason := strings.TrimSpace(failReason)
		if reason == "" {
			reason = "等待人工确认资源或选源"
		}
		items = append(items, map[string]any{
			"id":       id,
			"category": category,
			"path":     epID,
			"reason":   reason,
			"run_id":   nil,
		})
	}
	return items
}

func (s *Server) handleV6ReviewsPage(w http.ResponseWriter, r *http.Request) {
	now := time.Now().UTC().Format(time.RFC3339)
	limit := 50
	if l, err := strconv.Atoi(r.URL.Query().Get("limit")); err == nil && l > 0 && l <= 100 {
		limit = l
	}
	offset := 0
	if cur := strings.TrimSpace(r.URL.Query().Get("cursor")); cur != "" {
		if o, err := strconv.Atoi(cur); err == nil && o >= 0 {
			offset = o
		}
	}
	all := s.loadResourceReviews(r.Context(), false)
	total := len(all)
	if offset > total {
		offset = total
	}
	end := offset + limit
	if end > total {
		end = total
	}
	var nextCursor any
	if end < total {
		nextCursor = strconv.Itoa(end)
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"asOf":       now,
		"items":      all[offset:end],
		"nextCursor": nextCursor,
		"total":      total,
	})
}

func (s *Server) handleV6ReviewsList(w http.ResponseWriter, r *http.Request) {
	upgradeOnly := strings.EqualFold(strings.TrimSpace(r.URL.Query().Get("scope")), "upgrade")
	WriteJSON(w, http.StatusOK, s.loadResourceReviews(r.Context(), upgradeOnly))
}

func (s *Server) handleV6TaskDetail(w http.ResponseWriter, r *http.Request) {
	tc, ok := s.resolveTaskContext(r.Context(), r.PathValue("taskId"))
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "任务不存在"})
		return
	}
	WriteJSON(w, http.StatusOK, s.formatTaskObject(tc))
}

func (s *Server) handleV6TaskCandidates(w http.ResponseWriter, r *http.Request) {
	tc, ok := s.resolveTaskContext(r.Context(), r.PathValue("taskId"))
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "任务不存在"})
		return
	}
	WriteJSON(w, http.StatusOK, s.loadTaskCandidates(r.Context(), tc))
}

func deterministicResourceID(workID, shareURL string) string {
	sum := sha256.Sum256([]byte(workID + "\x00" + strings.TrimSpace(shareURL)))
	return "res_" + hex.EncodeToString(sum[:8])
}

func (s *Server) handleV6TaskCandidatesRefresh(w http.ResponseWriter, r *http.Request) {
	tc, ok := s.resolveTaskContext(r.Context(), r.PathValue("taskId"))
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "任务不存在"})
		return
	}
	psClient := s.getPansouClient()
	if psClient == nil || psClient.BaseURL() == "" {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "盘搜服务未配置，请先在设置中配置 PanSou 地址"})
		return
	}
	queryTitle := strings.TrimSpace(tc.WorkTitle)
	if queryTitle == "" {
		queryTitle = tc.WorkID
	}

	ctx, cancel := context.WithTimeout(r.Context(), 20*time.Second)
	defer cancel()
	hits, err := psClient.Search(ctx, queryTitle, true)
	if err != nil {
		WriteJSON(w, http.StatusBadGateway, map[string]string{"detail": "盘搜刷新候选失败：" + pansouOperationError(err)})
		return
	}

	beforeCount := len(s.loadTaskCandidates(r.Context(), tc))
	now := time.Now().UTC().Format(time.RFC3339)
	changed := false

	if s.store != nil && s.store.Runtime != nil && len(hits) > 0 {
		_ = s.store.Runtime.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
			for i, h := range hits {
				if i >= 30 {
					break
				}
				rid := deterministicResourceID(tc.WorkID, h.Link)
				linkState := "unchecked"
				var negReason string
				if tx.QueryRowContext(ctx, `SELECT reason_code FROM link_negative_cache WHERE canonical_link_key = ?`, h.Link).Scan(&negReason) == nil && negReason != "" {
					linkState = "permanent_invalid"
				}
				covLabel := ""
				if tc.Season > 0 && tc.Episode > 0 {
					epTag := fmt.Sprintf("S%02dE%02d", tc.Season, tc.Episode)
					if strings.Contains(strings.ToUpper(h.Title), epTag) {
						covLabel = epTag
					}
				}
				res, execErr := tx.ExecContext(ctx, `
					INSERT INTO discovered_resource (
						id, work_id, work_title, subscription_id, title, share_url, access_code,
						link_type, provider, source_name, matched, blocked, resolve_reason,
						coverage_label, link_state, published_at, checked_at, created_at, updated_at
					) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pansou', ?, 1, 0, 'candidate_refresh', ?, ?, ?, '', ?, ?)
					ON CONFLICT(id) DO UPDATE SET
						title = excluded.title,
						source_name = excluded.source_name,
						updated_at = excluded.updated_at
				`, rid, tc.WorkID, tc.WorkTitle, tc.SubscriptionID, h.Title, h.Link, h.Password,
					h.LinkType, h.Source, covLabel, linkState, h.PublishedAt, now, now)
				if execErr == nil {
					if aff, _ := res.RowsAffected(); aff > 0 {
						changed = true
					}
				}
			}
			return nil
		})
	}

	cands := s.loadTaskCandidates(r.Context(), tc)
	if len(cands) != beforeCount {
		changed = true
	}
	matchedCount := 0
	for _, c := range cands {
		if m, _ := c["matched"].(bool); m {
			matchedCount++
		}
	}
	s.logEvent("info", "decision", fmt.Sprintf("任务 %s 刷新候选完成：盘搜返回 %d 条，当前候选 %d 条", tc.ID, len(hits), len(cands)))

	WriteJSON(w, http.StatusOK, map[string]any{
		"candidateCount":    len(cands),
		"candidates":        cands,
		"catalogMatchCount": matchedCount,
		"changed":           changed,
		"task":              s.formatTaskObject(tc),
	})
}

func (s *Server) handleV6TaskCandidatesCheck(w http.ResponseWriter, r *http.Request) {
	tc, ok := s.resolveTaskContext(r.Context(), r.PathValue("taskId"))
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "任务不存在"})
		return
	}
	psClient := s.getPansouClient()
	if psClient == nil || psClient.BaseURL() == "" {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "盘搜校验服务未配置"})
		return
	}

	cands := s.loadTaskCandidates(r.Context(), tc)
	checkItems := make([]map[string]string, 0)
	urlToID := make(map[string]string)
	skipped := 0
	skippedTypesSet := make(map[string]bool)

	for _, c := range cands {
		applicable, _ := c["linkCheckApplicable"].(bool)
		tType, _ := c["transferType"].(string)
		shareURL, _ := c["shareURL"].(string)
		cid, _ := c["id"].(string)
		if !applicable || shareURL == "" {
			skipped++
			if tType != "" {
				skippedTypesSet[tType] = true
			}
			continue
		}
		if len(checkItems) >= 15 {
			break
		}
		checkItems = append(checkItems, map[string]string{"url": shareURL, "type": tType})
		urlToID[shareURL] = cid
	}

	skippedTypes := make([]string, 0, len(skippedTypesSet))
	for k := range skippedTypesSet {
		skippedTypes = append(skippedTypes, k)
	}

	checkedCount := 0
	if len(checkItems) > 0 {
		ctx, cancel := context.WithTimeout(r.Context(), 15*time.Second)
		results, err := psClient.CheckLinks(ctx, checkItems)
		cancel()
		if err != nil {
			WriteJSON(w, http.StatusBadGateway, map[string]string{"detail": "候选链接校验失败：" + pansouOperationError(err)})
			return
		}
		checkedCount = len(results)
		now := time.Now().UTC().Format(time.RFC3339)
		if s.store != nil && s.store.Runtime != nil {
			_ = s.store.Runtime.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
				for _, res := range results {
					newState := "unchecked"
					switch strings.ToLower(res.State) {
					case "ok", "valid", "available":
						newState = "available"
					case "bad", "invalid", "dead":
						newState = "permanent_invalid"
						_, _ = tx.ExecContext(ctx,
							`INSERT OR REPLACE INTO link_negative_cache (canonical_link_key, reason_code, expires_at, created_at) VALUES (?, 'pansou_dead', NULL, ?)`,
							res.URL, now,
						)
					case "locked", "uncertain":
						newState = "suspected"
					}
					if rid, exists := urlToID[res.URL]; exists {
						_, _ = tx.ExecContext(ctx,
							`UPDATE discovered_resource SET link_state = ?, checked_at = ?, updated_at = ? WHERE id = ?`,
							newState, now, now, rid,
						)
					}
				}
				return nil
			})
		}
	}

	updatedCands := s.loadTaskCandidates(r.Context(), tc)
	WriteJSON(w, http.StatusOK, map[string]any{
		"candidates":           updatedCands,
		"checked":              checkedCount,
		"skipped":              skipped,
		"skippedTransferTypes": skippedTypes,
	})
}

func (s *Server) upsertOrderFromTask(ctx context.Context, tx *sql.Tx, tc *v6TaskContext, stage, status, selectedResID, failCode, failReason string, incRetry bool, clearLock bool) error {
	if status == "queued" {
		if s.store == nil || s.store.Core == nil {
			return fmt.Errorf("无法核对历史转存记录")
		}
		var held bool
		err := s.store.Core.ReadDB().QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM historical_episode_protection h WHERE (h.work_id=? AND (h.season_number=0 OR (h.season_number=? AND h.episode_number=?))) OR EXISTS(SELECT 1 FROM media_episode e WHERE e.id=? AND e.work_id=h.work_id AND (h.season_number=0 OR (e.season_number=h.season_number AND e.episode_number=h.episode_number))))`,
			tc.WorkID, tc.Season, tc.Episode, tc.CanonicalEpisodeID).Scan(&held)
		if err != nil || held {
			return fmt.Errorf("历史转存结果未核实，不能重新提交")
		}
	}
	now := time.Now().UTC().Format(time.RFC3339Nano)
	if tc.HasOrderRow {
		if tc.FailureCode == "unknown_remote" || tc.Status == "running" || (tc.Status == "queued" && status != "cancelled") || tc.Status == "succeeded" || tc.Status == "cancelled" {
			return fmt.Errorf("当前任务不能重复提交或取消，请先核对原记录")
		}
		newRetry := tc.RetryCount
		if incRetry {
			newRetry++
		}
		var lockVal any = tc.CanonicalEpisodeID
		if clearLock || status == "succeeded" || status == "failed" || status == "cancelled" {
			lockVal = nil
		}
		res, err := tx.ExecContext(ctx, `
			UPDATE acquisition_order
			SET stage = ?, status = ?, selected_resource_id = ?, failure_code = ?, failure_reason = ?,
			    retry_count = ?, active_lock_key = ?, updated_at = ?
			WHERE id = ? AND status=? AND updated_at=?
		`, stage, status, selectedResID, failCode, failReason, newRetry, lockVal, now, tc.ID, tc.Status, tc.UpdatedAt)
		if err != nil {
			return err
		}
		if n, err := res.RowsAffected(); err != nil || n != 1 {
			return fmt.Errorf("任务已变化，请刷新后重试")
		}
		tc.Stage = stage
		tc.Status = status
		tc.SelectedResourceID = selectedResID
		tc.FailureCode = failCode
		tc.FailureReason = failReason
		tc.RetryCount = newRetry
		tc.UpdatedAt = now
		return nil
	}

	orderID := "ord_" + randomHex(8)
	var lockVal any = tc.CanonicalEpisodeID
	if clearLock || status == "succeeded" || status == "failed" || status == "cancelled" {
		lockVal = nil
	}
	retryCnt := 0
	if incRetry {
		retryCnt = 1
	}
	_, err := tx.ExecContext(ctx, `
		INSERT INTO acquisition_order (
			id, work_id, canonical_episode_id, trigger_type, trigger_ref_id, lane, stage, status,
			selected_resource_id, active_lock_key, failure_code, failure_reason, retry_count, created_at, updated_at
		) VALUES (?, ?, ?, 'subscription', ?, 'express', ?, ?, ?, ?, ?, ?, ?, ?, ?)
	`, orderID, tc.WorkID, tc.CanonicalEpisodeID, tc.SubscriptionID, stage, status,
		selectedResID, lockVal, failCode, failReason, retryCnt, now, now)
	if err != nil {
		return err
	}
	tc.ID = orderID
	tc.Lane = "express"
	tc.Stage = stage
	tc.Status = status
	tc.SelectedResourceID = selectedResID
	tc.FailureCode = failCode
	tc.FailureReason = failReason
	tc.RetryCount = retryCnt
	tc.CreatedAt = now
	tc.UpdatedAt = now
	tc.HasOrderRow = true
	return nil
}

func recordOrderEvent(ctx context.Context, tx *sql.Tx, tc v6TaskContext, eventType, summary string, detail map[string]any) {
	raw, _ := json.Marshal(detail)
	_, _ = tx.ExecContext(ctx, `
		INSERT INTO order_event (order_id, canonical_episode_id, stage, event_type, summary, detail_json, created_at)
		VALUES (?, ?, ?, ?, ?, ?, ?)
	`, tc.ID, tc.CanonicalEpisodeID, tc.Stage, eventType, summary, string(raw), time.Now().UTC().Format(time.RFC3339))
}

func (s *Server) handleV6TaskSelectCandidate(w http.ResponseWriter, r *http.Request) {
	tc, ok := s.resolveTaskContext(r.Context(), r.PathValue("taskId"))
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "任务不存在"})
		return
	}
	var req struct {
		CandidateID              string `json:"candidateId"`
		Force                    bool   `json:"force"`
		ConfirmReviewedNumbering bool   `json:"confirmReviewedNumbering"`
		ExpectedDecisionAt       string `json:"expectedDecisionAt"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || strings.TrimSpace(req.CandidateID) == "" {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "请指定候选资源 ID"})
		return
	}
	candID := strings.TrimSpace(req.CandidateID)

	if req.ExpectedDecisionAt != "" && tc.HasOrderRow && tc.UpdatedAt != "" && req.ExpectedDecisionAt != tc.UpdatedAt {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "任务状态已更新，请刷新后重试"})
		return
	}

	if s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "运行态存储未就绪"})
		return
	}

	var candTitle, linkState string
	var blocked int
	err := s.store.Runtime.ReadDB().QueryRowContext(r.Context(),
		`SELECT title, link_state, blocked FROM discovered_resource WHERE id = ? AND work_id=?`, candID, tc.WorkID,
	).Scan(&candTitle, &linkState, &blocked)
	if err != nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "候选资源不存在"})
		return
	}
	if blocked == 1 || linkState == "permanent_invalid" {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "候选资源已被拦截或已失效，请重新选择"})
		return
	}

	shadow := s.isShadowMode()
	if !shadow && s.orch == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "后台调度服务未就绪"})
		return
	}
	targetStage := "transfer"
	targetStatus := "queued"
	failCode := ""
	failReason := ""
	respStatus := "queued"
	msg := "已选定候选资源并加入转存队列"
	eventType := "candidate_selected"

	if shadow {
		targetStage = "select"
		targetStatus = "waiting_user"
		failCode = "shadow_mode_guarded"
		failReason = "影子只读模式已记录候选资源选择，未向 115 发起转存"
		respStatus = "shadow_recorded"
		msg = "影子只读模式已记录选源意向，未触碰 115 网盘"
		eventType = "candidate_selected_shadow"
	}

	err = s.store.Runtime.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		// Preserve the episode reservation until the scoped worker settles it.
		if err := s.upsertOrderFromTask(ctx, tx, &tc, targetStage, targetStatus, candID, failCode, failReason, false, shadow); err != nil {
			return err
		}
		recordOrderEvent(ctx, tx, tc, eventType, msg, map[string]any{
			"candidateId":              candID,
			"candidateTitle":           candTitle,
			"force":                    req.Force,
			"confirmReviewedNumbering": req.ConfirmReviewedNumbering,
			"shadowMode":               shadow,
		})
		return nil
	})
	if err != nil {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": err.Error()})
		return
	}
	jobID := ""
	if !shadow {
		jobID, err = s.orch.EnqueueOrder(r.Context(), tc.SubscriptionID, tc.ID, tc.CanonicalEpisodeID, "manual_select", jobcenter.LaneExpress)
		if err != nil {
			WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": err.Error()})
			return
		}
	}
	s.logEvent("info", "decision", fmt.Sprintf("任务 %s 选定候选 %s（shadow=%v）", tc.ID, candID, shadow))
	WriteJSON(w, http.StatusOK, map[string]any{
		"status":      respStatus,
		"jobId":       jobID,
		"shadowMode":  shadow,
		"candidateId": candID,
		"message":     msg,
		"task":        s.formatTaskObject(tc),
	})
}

func (s *Server) handleV6TaskRetry(w http.ResponseWriter, r *http.Request) {
	tc, ok := s.resolveTaskContext(r.Context(), r.PathValue("taskId"))
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "任务不存在"})
		return
	}
	if s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "运行态存储未就绪"})
		return
	}
	if !s.isShadowMode() && s.orch == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "后台调度服务未就绪"})
		return
	}

	targetStatus := "queued"
	failCode := ""
	failReason := ""
	if s.isShadowMode() {
		targetStatus = "waiting_resource"
		failCode = "shadow_mode_guarded"
		failReason = "影子只读模式已重置重试状态，仅允许只读盘搜"
	}

	err := s.store.Runtime.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		if err := s.upsertOrderFromTask(ctx, tx, &tc, "search", targetStatus, "", failCode, failReason, true, s.isShadowMode()); err != nil {
			return err
		}
		recordOrderEvent(ctx, tx, tc, "manual_retry", "人工触发任务重试", map[string]any{"shadowMode": s.isShadowMode()})
		return nil
	})
	if err != nil {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": err.Error()})
		return
	}
	jobID := ""
	if !s.isShadowMode() {
		jobID, err = s.orch.EnqueueOrder(r.Context(), tc.SubscriptionID, tc.ID, tc.CanonicalEpisodeID, "manual_retry", jobcenter.LaneExpress)
		if err != nil {
			WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": err.Error()})
			return
		}
	}
	s.logEvent("info", "decision", fmt.Sprintf("任务 %s 已触发重试（retryCount=%d, job=%s）", tc.ID, tc.RetryCount, jobID))
	WriteJSON(w, http.StatusOK, map[string]any{
		"status":     tc.Status,
		"jobId":      jobID,
		"shadowMode": s.isShadowMode(),
		"task":       s.formatTaskObject(tc),
	})
}

func (s *Server) handleV6TaskCancel(w http.ResponseWriter, r *http.Request) {
	tc, ok := s.resolveTaskContext(r.Context(), r.PathValue("taskId"))
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "任务不存在"})
		return
	}
	if s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "运行态存储未就绪"})
		return
	}

	err := s.store.Runtime.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		if err := s.upsertOrderFromTask(ctx, tx, &tc, tc.Stage, "cancelled", tc.SelectedResourceID, "", "", false, true); err != nil {
			return err
		}
		recordOrderEvent(ctx, tx, tc, "manual_cancel", "人工取消任务", map[string]any{"shadowMode": s.isShadowMode()})
		return nil
	})
	if err != nil {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": err.Error()})
		return
	}

	s.logEvent("info", "decision", fmt.Sprintf("任务 %s 已取消", tc.ID))
	WriteJSON(w, http.StatusOK, map[string]any{
		"status": "cancelled",
		"task":   s.formatTaskObject(tc),
	})
}

func (s *Server) handleV6TasksBatchRetry(w http.ResponseWriter, r *http.Request) {
	var req struct {
		TaskIDs []string `json:"taskIds"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || len(req.TaskIDs) == 0 {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "请提供至少一个任务 ID"})
		return
	}
	if s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "运行态存储未就绪"})
		return
	}
	if !s.isShadowMode() && s.orch == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "后台调度服务未就绪"})
		return
	}

	retried := make([]string, 0, len(req.TaskIDs))
	skipped := 0
	targetStatus := "queued"
	failCode := ""
	failReason := ""
	if s.isShadowMode() {
		targetStatus = "waiting_resource"
		failCode = "shadow_mode_guarded"
		failReason = "影子只读模式已批量重置重试状态"
	}

	seen := make(map[string]bool)
	for _, rawID := range req.TaskIDs {
		tc, ok := s.resolveTaskContext(r.Context(), rawID)
		if !ok || seen[tc.ID] {
			skipped++
			continue
		}
		err := s.store.Runtime.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
			if err := s.upsertOrderFromTask(ctx, tx, &tc, "search", targetStatus, "", failCode, failReason, true, s.isShadowMode()); err != nil {
				return err
			}
			recordOrderEvent(ctx, tx, tc, "batch_retry", "批量重试任务", map[string]any{"shadowMode": s.isShadowMode()})
			return nil
		})
		if err != nil {
			skipped++
			continue
		}
		seen[tc.ID] = true
		if !s.isShadowMode() {
			if _, err := s.orch.EnqueueOrder(r.Context(), tc.SubscriptionID, tc.ID, tc.CanonicalEpisodeID, "batch_retry", jobcenter.LaneUnattended); err != nil {
				skipped++
				continue
			}
		}
		retried = append(retried, tc.ID)
	}

	s.logEvent("info", "decision", fmt.Sprintf("批量重试完成：成功 %d 条，跳过 %d 条", len(retried), skipped))
	WriteJSON(w, http.StatusOK, map[string]any{
		"retried": len(retried),
		"taskIds": retried,
		"skipped": skipped,
	})
}

func (s *Server) handleV6TaskTransferFiles(w http.ResponseWriter, r *http.Request) {
	tc, ok := s.resolveTaskContext(r.Context(), r.PathValue("taskId"))
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "任务不存在"})
		return
	}
	var latestID, latestVersion string
	files := make([]map[string]any, 0)

	if s.store != nil && s.store.Runtime != nil && tc.HasOrderRow {
		rows, err := s.store.Runtime.ReadDB().QueryContext(r.Context(), `
			SELECT t.id, t.state, t.received_files_json,t.updated_at
			FROM transfer_execution t
			JOIN order_transfer_link l ON l.transfer_id = t.id
			WHERE l.order_id = ?
			ORDER BY t.updated_at DESC
		`, tc.ID)
		if err == nil {
			defer rows.Close()
			for rows.Next() {
				var tid, tState, rawFiles, version string
				if rows.Scan(&tid, &tState, &rawFiles, &version) != nil {
					continue
				}
				if latestID == "" {
					latestID = tid
					latestVersion = version
				}
				var parsed []map[string]any
				if json.Unmarshal([]byte(rawFiles), &parsed) == nil {
					for i, f := range parsed {
						if _, hasID := f["id"]; !hasID {
							f["id"] = fmt.Sprintf("%s:%d", tid, i)
						}
						f["fileId"] = f["id"]
						f["size"] = f["sizeBytes"]
						f["transferId"] = tid
						f["transferState"] = tState
						files = append(files, f)
					}
				}
			}
		}
	}

	WriteJSON(w, http.StatusOK, map[string]any{
		"taskId":   tc.ID,
		"files":    files,
		"verified": false,
		"recovery": map[string]any{
			"taskId": tc.ID, "taskVersion": tc.UpdatedAt, "transferId": emptyToNil(latestID), "transferVersion": emptyToNil(latestVersion),
			"status": "blocked", "reasonCode": "read_only", "reason": "当前仅可查看已保存的转存记录，未核验远端文件。",
			"canReplaceSource": false, "canRecheckFiles": false, "confirmableFileIds": []string{},
		},
		"shadowMode": s.isShadowMode(),
	})
}

func (s *Server) handleV6TaskPriorFilePreflight(w http.ResponseWriter, r *http.Request) {
	tc, ok := s.resolveTaskContext(r.Context(), r.PathValue("taskId"))
	if !ok {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "任务不存在"})
		return
	}
	hasLocal := false
	if s.store != nil && s.store.Core != nil {
		var cnt int
		_ = s.store.Core.ReadDB().QueryRowContext(r.Context(),
			`SELECT COUNT(*) FROM media_asset WHERE episode_id = ? AND status = 'active'`,
			tc.CanonicalEpisodeID,
		).Scan(&cnt)
		hasLocal = cnt > 0
	}
	reasonCode := "no_local_candidate"
	reason := "媒体库中未检测到该集的已有文件"
	if hasLocal {
		reasonCode = "exact_reader_unavailable"
		reason = "影子只读模式已保护，当前未启用 115 精确文件导入检查"
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"localCandidate": hasLocal,
		"canImport":      false,
		"reasonCode":     reasonCode,
		"reason":         reason,
	})
}

func (s *Server) handleV6RecheckOriginal(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Runtime == nil || s.orch == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "后台核对服务未就绪"})
		return
	}
	tc, ok := s.resolveTaskContext(r.Context(), r.PathValue("taskId"))
	var req struct {
		TaskVersion     string `json:"taskVersion"`
		TransferID      string `json:"transferId"`
		TransferVersion string `json:"transferVersion"`
	}
	if !ok || s.isShadowMode() || json.NewDecoder(r.Body).Decode(&req) != nil || req.TaskVersion != tc.UpdatedAt || req.TransferVersion == "" {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "缺少原转存记录或当前仅可查看"})
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 30*time.Second)
	defer cancel()
	if req.TransferID == "" {
		_ = s.store.Runtime.ReadDB().QueryRowContext(ctx, `SELECT t.id FROM transfer_execution t JOIN order_transfer_link l ON l.transfer_id=t.id WHERE l.order_id=? AND t.state='unknown_remote' AND t.updated_at=? ORDER BY t.rowid DESC LIMIT 1`, tc.ID, req.TransferVersion).Scan(&req.TransferID)
	}
	_, err := s.orch.RecheckTransfer(ctx, tc.ID, req.TransferID, req.TransferVersion)
	if err != nil {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": err.Error()})
		return
	}
	w.WriteHeader(http.StatusNoContent)
}

// Receipts must refer to this exact delivery, even if a later attempt succeeded.
func (s *Server) deliveryReceipt(ctx context.Context, episode, order, transfer string) string {
	if s.store == nil || s.store.Core == nil {
		return ""
	}
	var id string
	_ = s.store.Core.ReadDB().QueryRowContext(ctx, `SELECT id FROM media_asset WHERE episode_id=? AND strm_path!=''
    AND json_extract(provider_meta_json,'$.order_id')=? AND json_extract(provider_meta_json,'$.transfer_id')=? LIMIT 1`, episode, order, transfer).Scan(&id)
	return id
}

func (s *Server) handleV6TransferFacts(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "运行态存储未就绪"})
		return
	}
	tc, ok := s.resolveTaskContext(r.Context(), r.PathValue("id"))
	if !ok || !tc.HasOrderRow {
		WriteJSON(w, 404, map[string]string{"detail": "任务不存在"})
		return
	}
	var transfer, state string
	requested := r.URL.Query().Get("batch")
	err := s.store.Runtime.ReadDB().QueryRowContext(r.Context(), `SELECT t.id,t.state FROM transfer_execution t JOIN order_transfer_link l ON t.id=l.transfer_id
        WHERE l.order_id=? AND (?='' OR t.id=?) ORDER BY t.rowid DESC LIMIT 1`, tc.ID, requested, requested).Scan(&transfer, &state)
	if err != nil && err != sql.ErrNoRows {
		WriteJSON(w, 503, map[string]string{"detail": "暂时无法读取转存记录"})
		return
	}
	facts := map[string]any{"scope": "no_linked_request", "reason": "unconfirmed", "submission": "unknown", "cloud": "unknown", "fileIdentity": "unknown",
		"inventory": "unverified", "inventoryCheckedAt": nil, "receiptAt": nil, "lastProviderAt": nil, "lastProviderState": nil, "linkedTransferId": emptyToNil(transfer)}
	if transfer != "" {
		facts["scope"] = "request"
		if state == "cleaned" || state == "ready" {
			facts["submission"] = "accepted"
			facts["reason"] = "response"
			facts["cloud"] = "completed"
		}
		if state == "polling" {
			facts["cloud"] = "processing"
		}
		if s.deliveryReceipt(r.Context(), tc.CanonicalEpisodeID, tc.ID, transfer) != "" {
			facts["fileIdentity"] = "matched"
		}
	}
	if s.store.Core != nil {
		var present int
		if err := s.store.Core.ReadDB().QueryRowContext(r.Context(), `SELECT COUNT(*) FROM media_asset WHERE episode_id=? AND status='active'`, tc.CanonicalEpisodeID).Scan(&present); err == nil && present > 0 {
			facts["inventory"] = "present"
		}
	}
	WriteJSON(w, 200, facts)
}

func (s *Server) handleV6TaskShadowWriteAction(actionCode, label string) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		taskID := r.PathValue("taskId")
		if _, ok := s.resolveTaskContext(r.Context(), taskID); !ok {
			WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "任务不存在"})
			return
		}
		WriteJSON(w, http.StatusConflict, map[string]any{
			"detail": fmt.Sprintf("当前仅可查看记录，未执行「%s」", label),
			"reviewRejection": map[string]string{
				"outcome": "not_submitted", "taskId": taskID, "operation": strings.ReplaceAll(actionCode, "_", "-"),
				"requestId": r.Header.Get("X-AutoMedia-Review-Request"),
			},
		})
	}
}

func (s *Server) handleV6TransfersList(w http.ResponseWriter, r *http.Request) {
	items := make([]map[string]any, 0)
	if s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, http.StatusOK, map[string]any{"items": items, "nextCursor": nil, "total": 0})
		return
	}
	limit := 50
	if l, err := strconv.Atoi(r.URL.Query().Get("limit")); err == nil && l > 0 && l <= 100 {
		limit = l
	}
	stateFilter := strings.TrimSpace(r.URL.Query().Get("state"))
	where := "WHERE 1=1"
	args := make([]any, 0)
	if stateFilter != "" && stateFilter != "all" {
		where += " AND state = ?"
		args = append(args, stateFilter)
	}

	var total int
	_ = s.store.Runtime.ReadDB().QueryRowContext(r.Context(), "SELECT COUNT(*) FROM transfer_execution "+where, args...).Scan(&total)
	queryArgs := append(append([]any{}, args...), limit)
	rows, err := s.store.Runtime.ReadDB().QueryContext(r.Context(), `
		SELECT id, provider, transfer_mode, source_url, isolated_dir_path, state, error_code, error_message, created_at, updated_at
		FROM transfer_execution `+where+`
		ORDER BY updated_at DESC
		LIMIT ?
	`, queryArgs...)
	if err == nil {
		defer rows.Close()
		for rows.Next() {
			var id, prov, mode, srcURL, dirPath, state, errCode, errMsg, createdAt, updatedAt string
			if rows.Scan(&id, &prov, &mode, &srcURL, &dirPath, &state, &errCode, &errMsg, &createdAt, &updatedAt) == nil {
				items = append(items, map[string]any{
					"id":              id,
					"provider":        prov,
					"transferMode":    mode,
					"sourceUrl":       srcURL,
					"isolatedDirPath": dirPath,
					"state":           state,
					"failure_code":    emptyToNil(errCode),
					"errorMessage":    emptyToNil(errMsg),
					"createdAt":       createdAt,
					"updatedAt":       updatedAt,
				})
			}
		}
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"items":      items,
		"nextCursor": nil,
		"total":      total,
	})
}

func emptyToNil(s string) any {
	if strings.TrimSpace(s) == "" {
		return nil
	}
	return s
}

// Only project a recognized error from the local adapter. Provider free text can
// contain a private link, access code, or filename, and is not a UI label.
func localTransferFailureCategory(message string) string {
	for _, known := range []struct{ prefix, category string }{
		{pan115.ErrShareExpired.Error(), "share_expired"},
		{pan115.ErrAccessCodeInvalid.Error(), "invalid_access_code"},
		{pan115.ErrOfflineRejected.Error(), "offline_rejected"},
	} {
		if message == known.prefix || strings.HasPrefix(message, known.prefix+":") {
			return known.category
		}
	}
	return ""
}

func (s *Server) handleV6TransferDetail(w http.ResponseWriter, r *http.Request) {
	transferID := strings.TrimSpace(r.PathValue("id"))
	if transferID == "" || s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "转存批次不存在"})
		return
	}

	var id, state, errCode, errMessage, rawFiles, version string
	err := s.store.Runtime.ReadDB().QueryRowContext(r.Context(), `
		SELECT id, state, error_code, error_message, received_files_json,updated_at
		FROM transfer_execution
		WHERE id = ?
	`, transferID).Scan(&id, &state, &errCode, &errMessage, &rawFiles, &version)
	if err != nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "转存批次不存在"})
		return
	}

	items := make([]map[string]any, 0)
	var rawParsed []map[string]any
	if json.Unmarshal([]byte(rawFiles), &rawParsed) == nil {
		for i, f := range rawParsed {
			fid, _ := f["id"].(string)
			if fid == "" {
				fid = fmt.Sprintf("%s:file:%d", id, i)
			}
			fpath, _ := f["path"].(string)
			if fpath == "" {
				fpath, _ = f["name"].(string)
			}
			fstate, _ := f["state"].(string)
			if fstate == "" {
				fstate = "received"
			}
			items = append(items, map[string]any{
				"id":    fid,
				"path":  fpath,
				"state": fstate,
			})
		}
	}

	linked := make([]map[string]any, 0)
	var workTitle any
	var singleSeason, singleEpisode any
	receiptCount := 0
	hasHeldOrder := false
	subReq, subDeliv, upgReq, upgDeliv, upgRev := 0, 0, 0, 0, 0

	lRows, lErr := s.store.Runtime.ReadDB().QueryContext(r.Context(), `
		SELECT o.id, o.work_id, o.canonical_episode_id, o.trigger_type, o.status, o.failure_code,o.updated_at
		FROM acquisition_order o
		JOIN order_transfer_link l ON l.order_id = o.id
		WHERE l.transfer_id = ?
		ORDER BY o.created_at ASC
	`, transferID)
	unavailable := func() {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "暂时无法读取关联任务"})
	}
	if lErr != nil {
		unavailable()
		return
	}
	{
		defer lRows.Close()
		for lRows.Next() {
			var oid, wid, epID, trigType, oStatus, oFailCode, orderVersion string
			if lRows.Scan(&oid, &wid, &epID, &trigType, &oStatus, &oFailCode, &orderVersion) != nil {
				unavailable()
				return
			}
			hasHeldOrder = hasHeldOrder || (oStatus == "waiting_user" && oFailCode == "unknown_remote" && orderVersion != "")
			receipt := s.deliveryReceipt(r.Context(), epID, oid, transferID)
			if receipt != "" {
				receiptCount++
			}
			var sn, en int
			var wt string
			if s.store.Core != nil {
				_ = s.store.Core.ReadDB().QueryRowContext(r.Context(),
					`SELECT title FROM media_work WHERE id = ?`, wid,
				).Scan(&wt)
				_ = s.store.Core.ReadDB().QueryRowContext(r.Context(),
					`SELECT season_number, episode_number FROM media_episode WHERE id = ?`, epID,
				).Scan(&sn, &en)
			}
			if workTitle == nil && wt != "" {
				workTitle = wt
			}
			if trigType == "auto_upgrade" || trigType == "manual_wash" {
				upgReq++
				if oStatus == "succeeded" {
					upgDeliv++
				} else if oStatus == "waiting_user" {
					upgRev++
				}
			} else {
				subReq++
				if receipt != "" {
					subDeliv++
				}
			}
			linked = append(linked, map[string]any{
				"id":                  oid,
				"season":              sn,
				"episode":             en,
				"state":               oStatus,
				"failure_code":        emptyToNil(oFailCode),
				"delivery_receipt_id": emptyToNil(receipt),
				"taskVersion":         orderVersion,
			})
		}
		if lRows.Err() != nil {
			unavailable()
			return
		}
	}
	if len(linked) == 1 {
		singleSeason = linked[0]["season"]
		singleEpisode = linked[0]["episode"]
	}

	// No credential binding is persisted in runtime v1. Do not enable a
	// provider-read command merely because the old record has a CID.
	var recheckBlockReason any
	if state == "unknown_remote" || ((state == "failed" || state == "cancelled") && errCode == "unknown_remote") || (state == "polling" && hasHeldOrder) {
		recheckBlockReason = "original_account_unproven"
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"id":                 id,
		"work_title":         workTitle,
		"canRecheck":         false,
		"recheckBlockReason": recheckBlockReason,
		"transferVersion":    version,
		"failureCategory":    emptyToNil(localTransferFailureCategory(errMessage)),
		"single_season":      singleSeason,
		"single_episode":     singleEpisode,
		"state":              state,
		"failure_code":       emptyToNil(errCode),
		"summary": map[string]any{
			"files":                 len(items),
			"subscriptionRequests":  subReq,
			"deliveryReceipts":      receiptCount,
			"subscriptionDelivered": subDeliv,
			"upgradeRequests":       upgReq,
			"upgradeCandidates":     0,
			"upgradeReview":         upgRev,
			"upgradeDelivered":      upgDeliv,
			"truncated":             false,
		},
		"items":          items,
		"linked":         linked,
		"upgradeMembers": []any{},
	})
}

func (s *Server) subscriptionExists(ctx context.Context, subID string) bool {
	if s.store == nil || s.store.Core == nil || strings.TrimSpace(subID) == "" {
		return false
	}
	var exists int
	_ = s.store.Core.ReadDB().QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM subscription WHERE id = ?)`, subID).Scan(&exists)
	return exists == 1
}

func (s *Server) handleV6PackScanResume(w http.ResponseWriter, r *http.Request) {
	subID := r.PathValue("id")
	if !s.subscriptionExists(r.Context(), subID) {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"scan": nil,
	})
}

func (s *Server) handleV6PackScanStart(w http.ResponseWriter, r *http.Request) {
	subID := r.PathValue("id")
	if !s.subscriptionExists(r.Context(), subID) {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}
	var req struct {
		URL string `json:"url"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || strings.TrimSpace(req.URL) == "" {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "请输入有效的分享链接"})
		return
	}
	if s.isShadowMode() {
		WriteJSON(w, http.StatusConflict, map[string]string{
			"detail": "影子只读模式已保护：整包扫描需读取 115 分享链接，当前实例已禁用 115 交互",
		})
		return
	}
	if s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "运行态存储未就绪"})
		return
	}
	jobID := "pack_" + randomHex(8)
	now := time.Now().UTC().Format(time.RFC3339)
	payload, _ := json.Marshal(map[string]any{"subscriptionId": subID, "url": strings.TrimSpace(req.URL)})
	err := s.store.Runtime.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `
			INSERT INTO job_run (id, lane, job_kind, payload_json, status, priority, created_at, updated_at)
			VALUES (?, 'express', 'pack_scan', ?, 'queued', 50, ?, ?)
		`, jobID, string(payload), now, now)
		return err
	})
	if err != nil {
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": err.Error()})
		return
	}
	WriteJSON(w, http.StatusAccepted, map[string]any{
		"jobId": jobID,
	})
}

func (s *Server) handleV6PackScanStatus(w http.ResponseWriter, r *http.Request) {
	subID := r.PathValue("id")
	jobID := r.PathValue("jobId")
	if !s.subscriptionExists(r.Context(), subID) {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}
	if s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "扫描作业不存在"})
		return
	}
	var status, lastErr string
	err := s.store.Runtime.ReadDB().QueryRowContext(r.Context(),
		`SELECT status, COALESCE(last_error, '') FROM job_run WHERE id = ? AND job_kind = 'pack_scan'`,
		jobID,
	).Scan(&status, &lastErr)
	if err != nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "扫描作业不存在"})
		return
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"state":    status,
		"detail":   nil,
		"error":    emptyToNil(lastErr),
		"preview":  nil,
		"progress": nil,
	})
}

func (s *Server) handleV6PackCommit(w http.ResponseWriter, r *http.Request) {
	subID := r.PathValue("id")
	if !s.subscriptionExists(r.Context(), subID) {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}
	if s.isShadowMode() {
		WriteJSON(w, http.StatusConflict, map[string]string{
			"detail": "影子只读模式已保护：整包转存提交需写入 115 网盘，当前实例已禁用 115 写操作",
		})
		return
	}
	var req struct {
		URL         string           `json:"url"`
		OperationID string           `json:"operationId"`
		Selections  []map[string]any `json:"selections"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || strings.TrimSpace(req.URL) == "" {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "整包提交参数无效"})
		return
	}
	// The legacy pack ledger records a whole share; it cannot prove that a
	// per-file subset is all the provider will receive. A queue entry must not
	// be fabricated for a subscription scope containing held historical gaps.
	var held bool
	if err := s.store.Core.ReadDB().QueryRowContext(r.Context(), `SELECT EXISTS(SELECT 1 FROM subscription s JOIN historical_episode_protection e ON e.work_id=s.work_id
 WHERE s.id=?)`, subID).Scan(&held); err != nil || held {
		WriteJSON(w, 422, map[string]string{"detail": "无法确认整包是否涉及未核实的历史转存，未提交"})
		return
	}
	opID := strings.TrimSpace(req.OperationID)
	if opID == "" {
		opID = "op_" + randomHex(8)
	}
	if s.store.Runtime == nil || s.effectiveConfig.Revision < 1 {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "配置或运行记录不可用，未提交"})
		return
	}
	transferID := "tr_" + randomHex(8)
	target := pathmap.IsolatedTempDir(s.effectiveConfig.String("tempDir"), transferID)
	now := time.Now().UTC().Format(time.RFC3339)
	var inserted int64
	err := s.store.Runtime.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		res, err := tx.ExecContext(ctx, `
			INSERT INTO transfer_execution (
				id, provider, transfer_mode, canonical_link_key, source_url, idempotency_key,
				isolated_dir_path, state, created_at, updated_at
			) VALUES (?, 'pan115', 'share_receive', ?, ?, ?, ?, 'preparing', ?, ?)
			ON CONFLICT(idempotency_key) DO NOTHING
		`, transferID, strings.TrimSpace(req.URL), strings.TrimSpace(req.URL), "pack:"+opID, target, now, now)
		if err != nil {
			return err
		}
		inserted, err = res.RowsAffected()
		return err
	})
	if err != nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "无法确认提交结果，请查看原操作记录"})
		return
	}
	if inserted != 1 {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "这次操作已有记录，未重复提交"})
		return
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"episodeCount": len(req.Selections),
		"fileCount":    len(req.Selections),
		"targetDir":    target,
		"transferId":   transferID,
	})
}

func (s *Server) handleV6PackOperationStatus(w http.ResponseWriter, r *http.Request) {
	subID := r.PathValue("id")
	opID := strings.TrimSpace(r.PathValue("operationId"))
	if !s.subscriptionExists(r.Context(), subID) {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "订阅不存在"})
		return
	}
	if s.store == nil || s.store.Runtime == nil || opID == "" {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "整包操作不存在"})
		return
	}
	var transferID string
	err := s.store.Runtime.ReadDB().QueryRowContext(r.Context(),
		`SELECT id FROM transfer_execution WHERE idempotency_key = ? OR id = ? LIMIT 1`,
		"pack:"+opID, opID,
	).Scan(&transferID)
	if err != nil {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "整包操作不存在"})
		return
	}
	var epCnt int
	_ = s.store.Runtime.ReadDB().QueryRowContext(r.Context(),
		`SELECT COUNT(*) FROM order_transfer_link WHERE transfer_id = ?`, transferID,
	).Scan(&epCnt)
	WriteJSON(w, http.StatusOK, map[string]any{
		"transferId":   transferID,
		"episodeCount": epCnt,
	})
}

// Keep unused import check satisfied if pansou is used via s.getPansouClient().
var _ = (*pansou.Client)(nil)
