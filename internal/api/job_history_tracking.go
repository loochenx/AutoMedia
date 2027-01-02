package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"time"
)

var errJobStoreUnavailable = errors.New("job store unavailable")

const visibleJobHistory = `NOT EXISTS (SELECT 1 FROM job_history_hidden AS h WHERE h.job_id=job_run.id AND h.status=job_run.status AND h.updated_at=job_run.updated_at)`

func jobReadError(w http.ResponseWriter) {
	WriteJSON(w, 503, map[string]string{"detail": "暂时无法读取作业"})
}

func (s *Server) hideTerminalJobHistory(w http.ResponseWriter, r *http.Request, failed bool) {
	if s.store == nil || s.store.Runtime == nil {
		jobReadError(w)
		return
	}
	where := "status IN ('succeeded','cancelled')"
	if failed {
		where = "status='failed'"
	}
	var changed int64
	err := s.store.Runtime.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		result, err := tx.ExecContext(ctx, `INSERT INTO job_history_hidden(job_id,status,updated_at)
      SELECT id,status,updated_at FROM job_run WHERE `+where+` AND `+visibleJobHistory+`
      ON CONFLICT(job_id) DO UPDATE SET status=excluded.status,updated_at=excluded.updated_at`)
		if err != nil {
			return err
		}
		changed, err = result.RowsAffected()
		return err
	})
	if err != nil {
		WriteJSON(w, 503, map[string]string{"detail": "暂时无法清理任务列表"})
		return
	}
	WriteJSON(w, 200, map[string]any{"hiddenJobs": changed, "deleted": 0, "deletedJobs": 0, "hiddenMediaTasks": 0, "clearedAt": time.Now().UTC().Format(time.RFC3339Nano)})
}

// Only persistent jobs and media orders are trackable. Detail and the follow
// drawer use the same lookup/precedence; the drawer never exposes raw payloads.
func (s *Server) readTrackedJob(ctx context.Context, id string, detail bool) (map[string]any, error) {
	if s.store == nil || s.store.Runtime == nil {
		return nil, errJobStoreUnavailable
	}
	raw := strings.TrimPrefix(id, "job:")
	if raw == "" {
		return nil, sql.ErrNoRows
	}
	if !strings.HasPrefix(id, "media:") {
		var stored, lane, kind, status, payload, lastErr, created, updated string
		var reconcileSearch bool
		err := s.store.Runtime.ReadDB().QueryRowContext(ctx, `SELECT id,lane,job_kind,status,COALESCE(payload_json,'{}'),COALESCE(last_error,''),created_at,updated_at, `+reconcileSearchSQL+` FROM job_run`+lookupJobSQL, raw, id, raw).Scan(&stored, &lane, &kind, &status, &payload, &lastErr, &created, &updated, &reconcileSearch)
		if err == nil {
			item := formatV6JobRow(stored, lane, kind, status, payload, lastErr, created, updated, reconcileSearch)
			if detail {
				var result map[string]any
				if kind != "pack_scan" && kind != "temp_import_run" && kind != "pack_delivery" && kind != "temp_import_group_action" {
					_ = json.Unmarshal([]byte(payload), &result)
				}
				if kind == "temp_import_group_action" {
					var a groupActionReceipt
					if json.Unmarshal([]byte(payload), &a) == nil && a.RunID != "" && a.GroupID != "" {
						item["importGroup"] = map[string]string{"runId": a.RunID, "groupId": a.GroupID, "phase": a.Phase}
					}
				}
				item["result"] = result
			}
			return item, nil
		}
		if !errors.Is(err, sql.ErrNoRows) {
			return nil, err
		}
	}
	if !strings.HasPrefix(id, "job:") && !strings.HasPrefix(id, "media:") {
		return nil, sql.ErrNoRows
	}
	raw = strings.TrimPrefix(raw, "media:")
	if raw == "" {
		return nil, sql.ErrNoRows
	}
	tc, err := s.readPersistedOrder(ctx, raw)
	if err != nil {
		return nil, err
	}
	item := s.formatTaskObject(tc)
	item["id"], item["module"], item["kind"] = id, "media", "acquisition_order"
	// A wash/import trigger ref identifies its own operation, not a subscription.
	if tc.TriggerType != "subscription" {
		item["subscriptionId"] = nil
	}
	if tc.WorkTitle == "" {
		item["title"] = "媒体获取任务"
	}
	item["canRetry"], item["canCancel"], item["cancelRequested"] = false, false, false
	item["domainTaskId"], item["summary"], item["pipelineState"], item["pipelineStage"] = tc.ID, tc.FailureReason, tc.Status, tc.Stage
	item["source"] = tc.TriggerType
	if detail {
		item["events"] = []any{}
	}
	return item, nil
}
