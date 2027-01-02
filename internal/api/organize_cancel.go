package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"time"
)

// Cancellation receipt resides in the same durable runtime record as the
// change, never in a separate database transaction.
type organizeCancelReceipt struct {
	Key            string `json:"key"`
	RequestVersion int    `json:"requestVersion"`
	ResultVersion  int    `json:"resultVersion"`
	WholeRun       bool   `json:"wholeRun"`
}

var errOrganizeAmbiguous = errors.New("整理项属于多个计划，请从具体计划重新打开")
var errOrganizeConflict = errors.New("整理计划状态或版本已变化，无法取消")

func findOrganizePlan(ctx context.Context, q numberQ, key, runScope string, whole bool) (persistedUpgradeRun, int, error) {
	if strings.TrimSpace(key) == "" {
		return persistedUpgradeRun{}, -1, sql.ErrNoRows
	}
	// Query exact IDs using SQLite JSON, not a truncated history listing.
	rows, err := q.QueryContext(ctx, `SELECT id,payload_json FROM job_run
WHERE job_kind='upgrade_run' AND json_valid(payload_json)
AND (?='' OR id=?)
AND (id=? OR (?=0 AND EXISTS(SELECT 1 FROM json_each(payload_json,'$.items') i WHERE json_extract(i.value,'$.id')=?)))
ORDER BY id LIMIT 2`, runScope, runScope, key, whole, key)
	if err != nil {
		return persistedUpgradeRun{}, -1, err
	}
	defer rows.Close()
	var found persistedUpgradeRun
	idx := -1
	for rows.Next() {
		if found.ID != "" {
			return persistedUpgradeRun{}, -1, errOrganizeAmbiguous
		}
		var id, raw string
		if err = rows.Scan(&id, &raw); err != nil {
			return found, -1, err
		}
		if err = json.Unmarshal([]byte(raw), &found); err != nil || found.ID != id {
			return persistedUpgradeRun{}, -1, fmt.Errorf("整理计划格式无效")
		}
		if key != found.ID {
			match := -1
			for i, it := range found.Items {
				if it["id"] == key {
					if match >= 0 {
						return persistedUpgradeRun{}, -1, errOrganizeAmbiguous
					}
					match = i
				}
			}
			if match < 0 {
				return persistedUpgradeRun{}, -1, sql.ErrNoRows
			}
			idx = match
		}
	}
	if err = rows.Err(); err != nil {
		return found, -1, err
	}
	if found.ID == "" {
		return found, -1, sql.ErrNoRows
	}
	return found, idx, nil
}

func (s *Server) handleV6OrganizePlanGet(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Runtime == nil {
		problem(w, 404, "整理计划不存在")
		return
	}
	key := strings.TrimSpace(r.PathValue("key"))
	run, idx, err := findOrganizePlan(r.Context(), s.store.Runtime.ReadDB(), key, r.URL.Query().Get("runId"), false)
	if err != nil {
		organizeProblem(w, err)
		return
	}
	var item any
	state := run.State
	if idx >= 0 {
		// A preview's embedded ownership labels are not authorization.
		if current, ok := run.Items[idx]["current"].(map[string]any); ok {
			current["ownership"] = "unknown"
		}
		item = run.Items[idx]
		if st, ok := run.Items[idx]["state"].(string); ok && st != "" {
			state = st
		}
	}
	WriteJSON(w, 200, map[string]any{"id": key, "runId": run.ID, "state": state, "version": run.Version, "item": item})
}

func organizeProblem(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, sql.ErrNoRows):
		problem(w, 404, "整理计划不存在")
	case errors.Is(err, errOrganizeConflict), errors.Is(err, errOrganizeAmbiguous):
		problem(w, 409, err.Error())
	default:
		problem(w, 500, "整理计划读取或取消失败")
	}
}

func (s *Server) handleV6OrganizePlanCancel(w http.ResponseWriter, r *http.Request) {
	s.cancelOrganizePlan(w, r, false)
}

func (s *Server) cancelOrganizePlan(w http.ResponseWriter, r *http.Request, whole bool) {
	if s.isShadowMode() || s.store == nil || s.store.Runtime == nil {
		problem(w, 409, "影子只读模式或运行库未就绪，不可取消整理计划")
		return
	}
	key := strings.TrimSpace(r.PathValue("key"))
	var req struct {
		OperationID string `json:"operationId"`
		Version     int    `json:"version"`
		RunID       string `json:"runId"`
	}
	if json.NewDecoder(http.MaxBytesReader(w, r.Body, 8192)).Decode(&req) != nil || strings.TrimSpace(req.OperationID) == "" || len(req.OperationID) > 256 || req.Version < 1 {
		problem(w, 400, "取消参数无效")
		return
	}
	if whole && req.RunID != "" && req.RunID != key {
		problem(w, 400, "整理计划与请求不匹配")
		return
	}
	var v int
	err := s.store.Runtime.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		run, idx, err := findOrganizePlan(ctx, tx, key, req.RunID, whole)
		if err != nil {
			return err
		}
		if rec, ok := run.CancelOps[req.OperationID]; ok {
			if rec.Key != key || rec.RequestVersion != req.Version || rec.WholeRun != (idx < 0) {
				return errOrganizeConflict
			}
			v = rec.ResultVersion
			return nil
		}
		if run.State != "preview" || run.Version != req.Version {
			return errOrganizeConflict
		}
		// Older authorization receipts were stored separately in Core.
		// An item/group with an existing authorization is no longer unused.
		if s.store.Core == nil {
			return errOrganizeConflict
		}
		var authorized bool
		itemID := ""
		if idx >= 0 {
			itemID = key
		}
		prefix := run.ID + ":"
		err = s.store.Core.ReadDB().QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM app_config WHERE section='upgrade_acq_receipts' AND substr(key,1,length(?))=? AND CASE WHEN json_valid(value_json) THEN (?='' OR COALESCE(json_extract(value_json,'$.itemId'),'') IN('',?)) ELSE 1 END)`, prefix, prefix, itemID, itemID).Scan(&authorized)
		if err != nil {
			return err
		}
		if authorized {
			return errOrganizeConflict
		}
		jobStatus := "succeeded"
		if idx >= 0 {
			it := run.Items[idx]
			// Only known unused preview states are cancelable. Existing explicit
			// cancellablePlanVersion is the scope fence, not any arbitrary asset.
			state, _ := it["state"].(string)
			cv, ok := it["cancellablePlanVersion"].(float64)
			if isUpgradeItemStale(it) || !ok || cv != float64(req.Version) || (state != "review" && state != "search" && state != "preview") {
				return errOrganizeConflict
			}
			if ds, ok := it["deliveries"].([]any); ok && len(ds) > 0 {
				return errOrganizeConflict
			}
			if as, ok := it["acquisitions"].([]any); ok && len(as) > 0 {
				return errOrganizeConflict
			}
			it["state"] = "cancelled"
			it["reason"] = "cancelled"
			if opts, ok := it["options"].([]any); ok {
				for _, o := range opts {
					if option, ok := o.(map[string]any); ok {
						option["selectable"] = false
					}
				}
			}
			delete(it, "cancellablePlanVersion")
			if state == "review" || state == "search" {
				if run.Review > 0 {
					run.Review--
				}
			}
		} else {
			for _, it := range run.Items {
				st, _ := it["state"].(string)
				if st == "running" || st == "executing" {
					return errOrganizeConflict
				}
				if as, ok := it["acquisitions"].([]any); ok && len(as) > 0 {
					return errOrganizeConflict
				}
				if ds, ok := it["deliveries"].([]any); ok && len(ds) > 0 {
					return errOrganizeConflict
				}
				delete(it, "cancellablePlanVersion")
			}
			run.State = "cancelled"
			jobStatus = "cancelled"
		}
		if idx >= 0 {
			closed := true
			for _, it := range run.Items {
				st, _ := it["state"].(string)
				if st != "cancelled" && st != "skipped" {
					closed = false
					break
				}
			}
			if closed {
				run.State = "cancelled"
				jobStatus = "cancelled"
			}
		}
		run.Version++
		v = run.Version
		for _, it := range run.Items {
			if _, ok := it["cancellablePlanVersion"]; ok {
				it["cancellablePlanVersion"] = v
			}
		}
		if run.CancelOps == nil {
			run.CancelOps = map[string]organizeCancelReceipt{}
		}
		run.CancelOps[req.OperationID] = organizeCancelReceipt{Key: key, RequestVersion: req.Version, ResultVersion: v, WholeRun: idx < 0}
		run.UpdatedAt = time.Now().UTC().Format(time.RFC3339Nano)
		raw, err := json.Marshal(run)
		if err != nil {
			return err
		}
		res, err := tx.ExecContext(ctx, `UPDATE job_run SET payload_json=?,status=?,updated_at=? WHERE id=? AND job_kind='upgrade_run' AND json_extract(payload_json,'$.version')=?`, string(raw), jobStatus, run.UpdatedAt, run.ID, req.Version)
		if err != nil {
			return err
		}
		n, err := res.RowsAffected()
		if err != nil {
			return err
		}
		if n != 1 {
			return errOrganizeConflict
		}
		return nil
	})
	if err != nil {
		organizeProblem(w, err)
		return
	}
	WriteJSON(w, 200, map[string]any{"id": key, "version": v})
}
