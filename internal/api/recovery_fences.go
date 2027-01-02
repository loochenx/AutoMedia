package api

import (
	"database/sql"
	"encoding/json"
	"errors"
	"net/http"
	"strings"

	"automedia/internal/runtime/airing"
)

func (s *Server) registerRecoveryFenceRoutes() {
	s.mux.HandleFunc("POST /api/v1/subscriptions/airing/reset", s.withV6Auth(s.handleV6AiringFenceReset))
	s.mux.HandleFunc("POST /api/v1/external-sources/protection/reset", s.withV6Auth(s.handleV6SourceProtectionReset))
	s.mux.HandleFunc("POST /api/v1/tasks/{taskId}/release-unknown-remote", s.withV6Auth(s.handleV6ReleaseUnknownRemote))
}

func (s *Server) handleV6AiringFenceReset(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "数据库暂不可用"})
		return
	}
	resetRows, err := airing.ResetChallengeStop(r.Context(), s.store.Core)
	if err != nil {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": err.Error()})
		return
	}
	WriteJSON(w, http.StatusOK, map[string]any{
		"ok":        true,
		"resetRows": resetRows,
	})
}

func (s *Server) handleV6SourceProtectionReset(w http.ResponseWriter, r *http.Request) {
	if s.orch == nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "调度服务未就绪"})
		return
	}
	if err := s.orch.ResetSourceProtection(r.Context()); err != nil {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": err.Error()})
		return
	}
	WriteJSON(w, http.StatusOK, map[string]any{"ok": true})
}

// A human reason is necessary but not sufficient evidence of a provider's
// non-acceptance. Without a source/account/CID-bound verified receipt and
// single-use authority this route must not erase either lock or remote facts.
func (s *Server) handleV6ReleaseUnknownRemote(w http.ResponseWriter, r *http.Request) {
	if s.isShadowMode() || s.store == nil || s.store.Runtime == nil {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "影子模式或运行库未就绪，不可释放远端待核对锁"})
		return
	}
	taskID := strings.TrimSpace(r.PathValue("taskId"))
	if taskID == "" {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "缺少任务标识"})
		return
	}
	var req struct {
		Confirm bool   `json:"confirm"`
		Reason  string `json:"reason"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || !req.Confirm || strings.TrimSpace(req.Reason) == "" {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "请确认操作并填写原因"})
		return
	}
	var status, failure string
	err := s.store.Runtime.ReadDB().QueryRowContext(r.Context(), `SELECT status,failure_code FROM acquisition_order WHERE id=?`, taskID).Scan(&status, &failure)
	if errors.Is(err, sql.ErrNoRows) {
		WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "任务不存在"})
		return
	}
	if err != nil {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "无法核对原任务证据"})
		return
	}
	if status != "waiting_user" || failure != "unknown_remote" {
		WriteJSON(w, http.StatusConflict, map[string]string{"detail": "当前任务不处于待核对远端状态，不可释放"})
		return
	}
	WriteJSON(w, http.StatusConflict, map[string]string{"detail": "远端是否受理仍未确认；保留原任务与防重证据，不支持凭原因解锁重提"})
}
