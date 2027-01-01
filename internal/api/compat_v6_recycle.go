package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"net/http"
	"strconv"
	"strings"
	"time"
)

// The durable asset state wins over UI metadata. Old releases recorded
// restore/confirm as completed without verifying or moving any file.
func recycleState(status, raw string) (state string, version int) {
	state, version = "protected", 1
	if status == "recycled" {
		state = "recycled"
	}
	if raw == "" {
		return
	}
	var m persistedRecycleMeta
	if json.Unmarshal([]byte(raw), &m) != nil || m.Version <= 0 {
		return "legacy_unverified", 0
	}
	switch m.State {
	case "kept", "review", "protected":
		if status == "replaced" {
			return m.State, m.Version
		}
	case "recycled":
		if status == "recycled" {
			return state, m.Version
		}
	}
	return "legacy_unverified", m.Version
}

var errRecycleConflict = errors.New("recycle decision conflict")
var errRecycleReceiptInvalid = errors.New("invalid recycle receipt")

type recycleQuerier interface {
	QueryRowContext(context.Context, string, ...any) *sql.Row
}

func readRecycleOp(ctx context.Context, db recycleQuerier, entry, id string) (persistedRecycleOp, error) {
	var op persistedRecycleOp
	var raw string
	err := db.QueryRowContext(ctx, `SELECT value_json FROM app_config WHERE section='recycle_ops' AND key=?`, entry+":"+id).Scan(&raw)
	if err != nil {
		return op, err
	}
	if json.Unmarshal([]byte(raw), &op) != nil || op.ID != id || op.EntryID != entry || op.Version < 2 || op.UpdatedAt == "" {
		return op, errRecycleReceiptInvalid
	}
	return op, nil
}

func recycleReceiptView(op persistedRecycleOp) map[string]any {
	// Legacy keep was a local decision saved in the same transaction; the old
	// restore/confirm states are not proof that anything happened to a file.
	state := "legacy_unverified"
	var result any
	if op.Verb == "keep" && op.State == "kept" {
		state = "kept"
		result = map[string]any{"id": op.ID, "version": op.Version}
	}
	return map[string]any{"entry": map[string]any{"id": op.EntryID, "state": state}, "result": result,
		"id": op.ID, "entryId": op.EntryID, "verb": op.Verb, "state": state, "version": op.Version, "updatedAt": op.UpdatedAt}
}

func recycleError(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, sql.ErrNoRows):
		WriteJSON(w, 404, map[string]string{"detail": "未找到这条回收记录或操作回执"})
	case errors.Is(err, errRecycleConflict), errors.Is(err, errVersionBusy):
		WriteJSON(w, 409, map[string]string{"detail": "回收状态或请求版本已变化，请刷新后核对"})
	default:
		WriteJSON(w, 503, map[string]string{"detail": "暂时无法核实回收记录，未确认操作结果"})
	}
}

func (s *Server) handleV6RecycleDecision(verb string) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		id := strings.TrimSpace(r.PathValue("key"))
		if id == "" {
			recycleError(w, sql.ErrNoRows)
			return
		}
		if s.store == nil || s.store.Core == nil {
			recycleError(w, errRecycleReceiptInvalid)
			return
		}
		var req struct {
			OperationID string `json:"operationId"`
			Version     int    `json:"version"`
		}
		decodeErr := json.NewDecoder(r.Body).Decode(&req)
		opID := strings.TrimSpace(req.OperationID)
		if verb != "keep" {
			// No executor exists. Only replay the read-only, deliberately
			// unverified projection of an exact historical request.
			if decodeErr == nil && req.Version > 0 && opID != "" && len(opID) <= 128 {
				old, err := readRecycleOp(r.Context(), s.store.Core.ReadDB(), id, opID)
				if err == nil {
					if old.Verb != verb || old.Version-1 != req.Version {
						recycleError(w, errRecycleConflict)
						return
					}
					WriteJSON(w, 200, recycleReceiptView(old))
					return
				} else if !errors.Is(err, sql.ErrNoRows) {
					recycleError(w, err)
					return
				}
			}
			WriteJSON(w, 409, map[string]string{"detail": "恢复和回收暂未开放。没有修改云端文件、播放入口或洗版规则。"})
			return
		}
		if decodeErr != nil || req.Version <= 0 {
			WriteJSON(w, 400, map[string]string{"detail": "缺少有效的操作版本"})
			return
		}
		if opID == "" || len(opID) > 128 || strings.ContainsAny(opID, ":/") {
			WriteJSON(w, 400, map[string]string{"detail": "缺少有效的操作标识"})
			return
		}

		var op persistedRecycleOp
		err := s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
			previous, err := readRecycleOp(ctx, tx, id, opID)
			if err == nil {
				if previous.Verb != verb || previous.State != "kept" || previous.Version-1 != req.Version {
					return errRecycleConflict
				}
				op = previous
				return nil
			}
			if !errors.Is(err, sql.ErrNoRows) {
				return err
			}
			if e := rejectPendingVersionRestore(ctx, tx); e != nil {
				return e
			}
			var status, raw string
			err = tx.QueryRowContext(ctx, `SELECT a.status,CASE WHEN c.key IS NULL THEN '' WHEN c.value_json='' THEN '{}' ELSE c.value_json END FROM media_asset a
       LEFT JOIN app_config c ON c.key=a.id AND c.section='recycle_state' WHERE a.id=?`, id).Scan(&status, &raw)
			if err != nil {
				return err
			}
			state, ver := recycleState(status, raw)
			if status != "replaced" || ver != req.Version || (state != "protected" && state != "review") {
				return errRecycleConflict
			}
			now := time.Now().UTC().Format(time.RFC3339Nano)
			m := persistedRecycleMeta{State: "kept", Version: ver + 1, UpdatedAt: now}
			op = persistedRecycleOp{ID: opID, EntryID: id, Verb: "keep", State: m.State, Version: m.Version, UpdatedAt: now}
			meta, _ := json.Marshal(m)
			receipt, _ := json.Marshal(op)
			_, err = tx.ExecContext(ctx, `INSERT INTO app_config(section,key,value_json,updated_at) VALUES('recycle_state',?,?,?)
    ON CONFLICT(section,key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at`, id, string(meta), now)
			if err != nil {
				return err
			}
			_, err = tx.ExecContext(ctx, `INSERT INTO app_config(section,key,value_json,updated_at) VALUES('recycle_ops',?,?,?)`, id+":"+opID, string(receipt), now)
			return err
		})
		if err != nil {
			recycleError(w, err)
			return
		}
		WriteJSON(w, 200, recycleReceiptView(op))
	}
}

func (s *Server) handleV6RecycleOperationReceipt(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Core == nil {
		recycleError(w, errRecycleReceiptInvalid)
		return
	}
	op, err := readRecycleOp(r.Context(), s.store.Core.ReadDB(), r.PathValue("key"), r.PathValue("operation_id"))
	if err != nil {
		recycleError(w, err)
		return
	}
	q := r.URL.Query()
	if q.Has("decision") && q.Get("decision") != op.Verb || q.Has("version") && q.Get("version") != strconv.Itoa(op.Version-1) {
		recycleError(w, errRecycleConflict)
		return
	}
	WriteJSON(w, 200, recycleReceiptView(op))
}
