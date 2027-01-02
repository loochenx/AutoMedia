package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"time"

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
		WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": "重置追更风控状态失败"})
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

var (
	errUnknownRemoteNotFound = errors.New("task not found")
	errUnknownRemoteState    = errors.New("task not in waiting_user unknown_remote state")
)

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
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "请求体格式无效"})
		return
	}
	reason := strings.TrimSpace(req.Reason)
	if !req.Confirm || reason == "" {
		WriteJSON(w, http.StatusBadRequest, map[string]string{"detail": "请确认释放操作并填写原因"})
		return
	}

	var releasedTransfers int64
	now := time.Now().UTC().Format(time.RFC3339Nano)
	err := s.store.Runtime.Write(r.Context(), func(c context.Context, tx *sql.Tx) error {
		var epID, stage, status, failCode string
		qErr := tx.QueryRowContext(c, `
			SELECT canonical_episode_id, stage, status, failure_code
			FROM acquisition_order
			WHERE id = ?
		`, taskID).Scan(&epID, &stage, &status, &failCode)
		if errors.Is(qErr, sql.ErrNoRows) {
			return errUnknownRemoteNotFound
		}
		if qErr != nil {
			return qErr
		}
		if status != "waiting_user" || failCode != "unknown_remote" {
			return errUnknownRemoteState
		}

		res, uErr := tx.ExecContext(c, `
			UPDATE acquisition_order
			SET status = 'cancelled',
			    active_lock_key = NULL,
			    failure_code = 'abandoned_by_user',
			    failure_reason = ?,
			    updated_at = ?
			WHERE id = ? AND status = 'waiting_user' AND failure_code = 'unknown_remote'
		`, reason, now, taskID)
		if uErr != nil {
			return uErr
		}
		if n, rErr := res.RowsAffected(); rErr != nil || n != 1 {
			return errUnknownRemoteState
		}

		trRes, tErr := tx.ExecContext(c, `
			UPDATE transfer_execution
			SET state = 'failed',
			    error_code = 'abandoned_by_user',
			    error_message = ?,
			    updated_at = ?
			WHERE state = 'unknown_remote'
			  AND id IN (SELECT transfer_id FROM order_transfer_link WHERE order_id = ?)
			  AND NOT EXISTS (
			      SELECT 1
			      FROM order_transfer_link l2
			      JOIN acquisition_order o2 ON o2.id = l2.order_id
			      WHERE l2.transfer_id = transfer_execution.id
			        AND o2.id <> ?
			        AND o2.status = 'waiting_user'
			        AND o2.failure_code = 'unknown_remote'
			  )
		`, reason, now, taskID, taskID)
		if tErr != nil {
			return tErr
		}
		releasedTransfers, _ = trRes.RowsAffected()

		detailJSON, _ := json.Marshal(map[string]any{
			"reason":            reason,
			"releasedTransfers": releasedTransfers,
		})
		_, eErr := tx.ExecContext(c, `
			INSERT INTO order_event(order_id, canonical_episode_id, stage, event_type, summary, detail_json, created_at)
			VALUES(?, ?, ?, 'unknown_remote_released', ?, ?, ?)
		`, taskID, epID, stage, "人工确认释放 unknown_remote 待核对锁："+reason, string(detailJSON), now)
		return eErr
	})
	if err != nil {
		switch {
		case errors.Is(err, errUnknownRemoteNotFound):
			WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "任务不存在"})
		case errors.Is(err, errUnknownRemoteState):
			WriteJSON(w, http.StatusConflict, map[string]string{"detail": "当前任务不处于待核对远端状态，不可释放"})
		default:
			WriteJSON(w, http.StatusInternalServerError, map[string]string{"detail": "释放远端待核对锁失败"})
		}
		return
	}

	WriteJSON(w, http.StatusOK, map[string]any{
		"id":                taskID,
		"status":            "cancelled",
		"failureCode":       "abandoned_by_user",
		"releasedTransfers": releasedTransfers,
	})
}
