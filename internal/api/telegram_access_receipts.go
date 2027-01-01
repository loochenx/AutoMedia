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

// These are bounded synchronous operations on the local catalog, not remote
// Telegram calls. Persist only counts in a receipt, never a URL or access code.
func (s *Server) handleV6TelegramAccessCodesBackfill(w http.ResponseWriter, r *http.Request) {
	s.telegramAccessOperation(w, r, false)
}
func (s *Server) handleV6TelegramAccessCodesReconcile(w http.ResponseWriter, r *http.Request) {
	s.telegramAccessOperation(w, r, true)
}

func (s *Server) telegramAccessOperation(w http.ResponseWriter, r *http.Request, reconcile bool) {
	if s.isShadowMode() {
		WriteJSON(w, 409, map[string]string{"detail": "影子只读模式禁止修改 Telegram 提取码"})
		return
	}
	if s.store == nil || s.store.Runtime == nil {
		jobReadError(w)
		return
	}
	jobID, kind := "tgbf_"+randomHex(8), "access_codes_backfill"
	if reconcile {
		jobID, kind = "tgrc_"+randomHex(8), "access_codes_reconcile"
	}
	var result any
	err := s.store.Runtime.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		now := time.Now().UTC().Format(time.RFC3339Nano)
		query := `SELECT id, share_url, title, COALESCE(access_code,'') FROM discovered_resource WHERE provider='telegram' AND work_id='' AND link_type='pan115_share'`
		if !reconcile {
			query += " AND COALESCE(access_code,'')=''"
		}
		rows, err := tx.QueryContext(ctx, query+" ORDER BY id LIMIT 2000")
		if err != nil {
			return err
		}
		defer rows.Close()
		type item struct{ id, extracted, existing string }
		list := []item{}
		for rows.Next() {
			var id, u, t, existing string
			if err := rows.Scan(&id, &u, &t, &existing); err != nil {
				return err
			}
			list = append(list, item{id, extractAccessCodeFromURLOrTitle(u, t), existing})
		}
		if err := rows.Err(); err != nil {
			return err
		}
		if err := rows.Close(); err != nil {
			return err
		}
		changed, review := 0, 0
		for _, it := range list {
			if it.extracted == "" || strings.EqualFold(it.extracted, it.existing) {
				continue
			}
			if it.existing != "" {
				review++
				continue
			}
			res, err := tx.ExecContext(ctx, `UPDATE discovered_resource SET access_code=?,updated_at=? WHERE id=? AND COALESCE(access_code,'')=''`, it.extracted, now, it.id)
			if err != nil {
				return err
			}
			n, err := res.RowsAffected()
			if err != nil {
				return err
			}
			changed += int(n)
		}
		if reconcile {
			result = telegramAccessCodeReconcileStatus{State: "completed", JobID: &jobID, Processed: len(list), MessageCount: len(list), Corrected: changed, Review: review, UpdatedAt: now}
		} else {
			result = telegramAccessCodeBackfillStatus{State: "completed", JobID: &jobID, MissingOrigins: len(list), Recovered: changed, UpdatedAt: now}
		}
		payload, err := json.Marshal(result)
		if err != nil {
			return err
		}
		_, err = tx.ExecContext(ctx, `INSERT INTO job_run(id,lane,job_kind,status,payload_json,created_at,updated_at) VALUES(?,'express',?,'succeeded',?,?,?)`, jobID, "telegram_"+kind, string(payload), now, now)
		return err
	})
	if err != nil {
		WriteJSON(w, 503, map[string]string{"detail": "提取码操作未完成，请稍后重试"})
		return
	}
	WriteJSON(w, 202, result)
}

func (s *Server) handleV6TelegramAccessCodesStatus(w http.ResponseWriter, r *http.Request) {
	s.telegramAccessStatus(w, r, "access_codes_backfill", &telegramAccessCodeBackfillStatus{State: "idle"})
}
func (s *Server) handleV6TelegramAccessCodesReconcileStatus(w http.ResponseWriter, r *http.Request) {
	s.telegramAccessStatus(w, r, "access_codes_reconcile", &telegramAccessCodeReconcileStatus{State: "idle"})
}
func (s *Server) telegramAccessStatus(w http.ResponseWriter, r *http.Request, kind string, dst any) {
	if s.store == nil || s.store.Runtime == nil || s.store.Core == nil {
		jobReadError(w)
		return
	}
	var raw string
	err := s.store.Runtime.ReadDB().QueryRowContext(r.Context(), `SELECT payload_json FROM job_run WHERE job_kind=? AND status='succeeded' ORDER BY rowid DESC LIMIT 1`, "telegram_"+kind).Scan(&raw)
	if errors.Is(err, sql.ErrNoRows) {
		// Preserve pre-upgrade aggregate counts, but never advertise a legacy ID as
		// a trackable job: the old code overwrote this slot without creating a job.
		err = s.store.Core.ReadDB().QueryRowContext(r.Context(), `SELECT value_json FROM app_config WHERE section='telegram_tasks' AND key=?`, kind).Scan(&raw)
		if errors.Is(err, sql.ErrNoRows) {
			WriteJSON(w, 200, dst)
			return
		}
		if err != nil || json.Unmarshal([]byte(raw), dst) != nil {
			jobReadError(w)
			return
		}
		switch v := dst.(type) {
		case *telegramAccessCodeBackfillStatus:
			v.JobID = nil
		case *telegramAccessCodeReconcileStatus:
			v.JobID = nil
		}
	} else if err != nil || json.Unmarshal([]byte(raw), dst) != nil {
		jobReadError(w)
		return
	}
	WriteJSON(w, 200, dst)
}
