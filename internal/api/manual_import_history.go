package api

import (
	"database/sql"
	"encoding/json"
	"errors"
	"net/http"
	"strconv"
)

func (s *Server) handleHistoricalImportPreview(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Runtime == nil {
		problem(w, 503, "无法读取旧预演记录")
		return
	}
	id := r.PathValue("preview_id")
	var state, raw string
	err := s.store.Runtime.ReadDB().QueryRowContext(r.Context(), `SELECT status,summary_json FROM manual_import_history WHERE id=?`, id).Scan(&state, &raw)
	if errors.Is(err, sql.ErrNoRows) {
		problem(w, 404, "旧预演记录不存在")
		return
	}
	if err != nil {
		problem(w, 503, "无法读取旧预演记录")
		return
	}
	if state == "missing" {
		problem(w, 410, "已知旧预演缺少原始明细，仅供历史参考")
		return
	}
	var data struct {
		State string
		Items []json.RawMessage
	}
	if state != "ready" || json.Unmarshal([]byte(raw), &data) != nil || data.Items == nil {
		problem(w, 503, "旧预演记录已损坏")
		return
	}
	offset, limit := 0, 50
	if v := r.URL.Query().Get("offset"); v != "" {
		offset, err = strconv.Atoi(v)
		if err != nil || offset < 0 {
			problem(w, 400, "分页无效")
			return
		}
	}
	if v := r.URL.Query().Get("limit"); v != "" {
		limit, err = strconv.Atoi(v)
		if err != nil || limit < 1 || limit > 500 {
			problem(w, 400, "分页无效")
			return
		}
	}
	total := len(data.Items)
	offset = min(offset, total)
	WriteJSON(w, 200, map[string]any{"jobId": id, "state": data.State, "items": data.Items[offset:min(offset+limit, total)], "groups": []any{}, "total": total, "offset": offset, "limit": limit, "readOnly": true})
}

func (s *Server) unavailableHistoricalImportPreview(w http.ResponseWriter, _ *http.Request) {
	problem(w, 410, "旧预演仅供查看，请使用新的人工入库页面")
}
