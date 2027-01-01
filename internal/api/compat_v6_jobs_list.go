package api

import (
	"encoding/base64"
	"encoding/json"
	"net/http"
	"strconv"
	"strings"
)

type jobPageCursor struct {
	CreatedAt string `json:"t"`
	ID        string `json:"i"`
}

func (s *Server) handleV6JobsList(w http.ResponseWriter, r *http.Request) {
	items := make([]map[string]any, 0)
	if s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, 200, map[string]any{"items": items, "nextCursor": nil})
		return
	}
	q := r.URL.Query()
	limit := 100
	if n, err := strconv.Atoi(q.Get("limit")); err == nil && n > 0 && n <= 200 {
		limit = n
	}
	query := `SELECT id,lane,job_kind,status,COALESCE(payload_json,'{}'),COALESCE(last_error,''),created_at,updated_at, ` + reconcileSearchSQL + ` FROM job_run WHERE ` + visibleJobHistory
	args := []any{}
	if raw := strings.TrimSpace(q.Get("states")); raw != "" {
		// Only the bounded set of persisted job_run states can match. Requests for
		// order-only waiting states must not accidentally broaden to every job.
		requested := map[string]bool{}
		for _, word := range strings.Split(raw, ",") {
			requested[strings.TrimSpace(word)] = true
		}
		var placeholders []string
		for _, st := range []string{"queued", "running", "succeeded", "failed", "cancelled"} {
			if requested[st] {
				placeholders = append(placeholders, "?")
				args = append(args, st)
			}
		}
		if len(placeholders) == 0 {
			query += " AND 0"
		} else {
			query += " AND status IN (" + strings.Join(placeholders, ",") + ")"
		}
	}
	predicate, functionArgs := jobFunctionPredicate(q.Get("function"))
	query += predicate
	args = append(args, functionArgs...)
	if raw := q.Get("cursor"); raw != "" {
		if len(raw) > 2048 {
			WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "分页位置无效，请刷新后重试"})
			return
		}
		var cur jobPageCursor
		b, err := base64.RawURLEncoding.DecodeString(raw)
		if err != nil || json.Unmarshal(b, &cur) != nil || cur.ID == "" || cur.CreatedAt == "" {
			WriteJSON(w, 400, map[string]string{"detail": "分页位置无效，请刷新后重试"})
			return
		}
		query += " AND (created_at,id) < (?,?)"
		args = append(args, cur.CreatedAt, cur.ID)
	}
	query += " ORDER BY created_at DESC,id DESC LIMIT ?"
	rows, err := s.store.Runtime.ReadDB().QueryContext(r.Context(), query, append(args, limit+1)...)
	if err != nil {
		WriteJSON(w, 500, map[string]string{"detail": "任务列表读取失败"})
		return
	}
	defer rows.Close()
	var last jobPageCursor
	var next any
	for rows.Next() {
		if len(items) == limit {
			b, _ := json.Marshal(last)
			next = base64.RawURLEncoding.EncodeToString(b)
			break
		}
		var id, lane, kind, status, payload, lastErr, created, updated string
		var reconcileSearch bool
		if err := rows.Scan(&id, &lane, &kind, &status, &payload, &lastErr, &created, &updated, &reconcileSearch); err != nil {
			WriteJSON(w, 500, map[string]string{"detail": "任务列表读取失败"})
			return
		}
		items = append(items, formatV6JobRow(id, lane, kind, status, payload, lastErr, created, updated, reconcileSearch))
		last = jobPageCursor{ID: id, CreatedAt: created}
	}
	if rows.Err() != nil {
		WriteJSON(w, 500, map[string]string{"detail": "任务列表读取失败"})
		return
	}
	WriteJSON(w, 200, map[string]any{"items": items, "nextCursor": next})
}
