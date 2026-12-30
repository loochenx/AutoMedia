package api

import (
	"database/sql"
	"errors"
	"net/http"
	"strings"
)

type diagnosticFact struct {
	Source string `json:"source"`
	ID     string `json:"id"`
	Stage  string `json:"stage,omitempty"`
	State  string `json:"state"`
	At     string `json:"at"`
}

// Only export persisted, schema-constrained states of this job/order and its
// explicitly linked transfers. Never copy arbitrary payloads, failures, paths,
// links, permit data or provider responses into an export.
func (s *Server) handleV7JobDiagnostics(w http.ResponseWriter, r *http.Request) {
	id := strings.TrimSpace(r.PathValue("id"))
	w.Header().Set("Cache-Control", "no-store")
	unavailable := func() {
		WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"detail": "暂时无法读取诊断记录"})
	}
	if s.store == nil || s.store.Runtime == nil {
		unavailable()
		return
	}
	ctx := r.Context()
	db := s.store.Runtime.ReadDB()
	var fact diagnosticFact
	err := sql.ErrNoRows
	strictOrder := strings.HasPrefix(id, "order:")
	if !strictOrder && !strings.HasPrefix(id, "media:") {
		err = db.QueryRowContext(ctx, `SELECT id,status,updated_at FROM job_run`+lookupJobSQL, strings.TrimPrefix(id, "job:"), id, strings.TrimPrefix(id, "job:")).Scan(&fact.ID, &fact.State, &fact.At)
	}
	facts := []diagnosticFact{}
	report := map[string]any{"id": id}
	switch {
	case err == nil:
		fact.Source = "job"
		facts = append(facts, fact)
	case errors.Is(err, sql.ErrNoRows):
		raw := strings.TrimPrefix(strings.TrimPrefix(id, "job:"), "media:")
		// The detail page can be opened by an episode alias; tie all further
		// reads to the resolved order ID, never to another order of that episode.
		if strictOrder {
			err = db.QueryRowContext(ctx, `SELECT id,stage,status,updated_at FROM acquisition_order WHERE id=?`, strings.TrimPrefix(id, "order:")).Scan(&fact.ID, &fact.Stage, &fact.State, &fact.At)
		} else if strings.HasPrefix(id, "media:") || strings.HasPrefix(id, "job:") {
			err = db.QueryRowContext(ctx, `SELECT id,stage,status,updated_at FROM acquisition_order`+lookupOrderSQL, raw, raw, raw).Scan(&fact.ID, &fact.Stage, &fact.State, &fact.At)
		}
		if errors.Is(err, sql.ErrNoRows) {
			WriteJSON(w, http.StatusNotFound, map[string]string{"detail": "作业不存在"})
			return
		}
		if err != nil {
			unavailable()
			return
		}
		fact.Source = "task"
		report["taskId"] = fact.ID
		facts = append(facts, fact)
		rows, err := db.QueryContext(ctx, `SELECT e.id,e.state,e.updated_at FROM order_transfer_link l JOIN transfer_execution e ON e.id=l.transfer_id WHERE l.order_id=? ORDER BY e.updated_at,e.id`, fact.ID)
		if err != nil {
			unavailable()
			return
		}
		defer rows.Close()
		for rows.Next() {
			f := diagnosticFact{Source: "transfer", Stage: "transfer_snapshot"}
			if err := rows.Scan(&f.ID, &f.State, &f.At); err != nil {
				unavailable()
				return
			}
			facts = append(facts, f)
		}
		if rows.Err() != nil {
			unavailable()
			return
		}
	default:
		unavailable()
		return
	}
	report["entries"] = facts
	if r.URL.Query().Get("download") == "true" {
		w.Header().Set("Content-Disposition", `attachment; filename="automedia-diagnostics.json"`)
	}
	WriteJSON(w, http.StatusOK, report)
}
