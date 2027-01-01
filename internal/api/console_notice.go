package api

import (
	"context"
	"database/sql"
	"errors"
	"net/http"
	"strconv"
	"strings"
)

func evidencePage(w http.ResponseWriter, r *http.Request, defaultLimit int) (int, int, bool) {
	limit, offset := defaultLimit, 0
	for _, v := range []struct {
		key      string
		value    *int
		min, max int
	}{{"limit", &limit, 1, 100}, {"offset", &offset, 0, 1 << 30}} {
		if r.URL.Query().Has(v.key) {
			n, e := strconv.Atoi(r.URL.Query().Get(v.key))
			if e != nil || n < v.min || n > v.max {
				problem(w, 400, "分页参数无效")
				return 0, 0, false
			}
			*v.value = n
		}
	}
	return limit, offset, true
}
func noticeError(w http.ResponseWriter) { problem(w, 503, "暂时无法读取或保存通知") }
func (s *Server) handleV6Notifications(w http.ResponseWriter, r *http.Request) {
	limit, offset, ok := evidencePage(w, r, 20)
	if !ok {
		return
	}
	if s.store == nil || s.store.Runtime == nil {
		noticeError(w)
		return
	}
	ctx := r.Context()
	tx, e := s.store.Runtime.ReadDB().BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
	if e != nil {
		noticeError(w)
		return
	}
	defer tx.Rollback()
	var total, unread int
	var snapshot int64
	e = tx.QueryRowContext(ctx, `SELECT count(*),coalesce(sum(1-seen),0),coalesce(max(seq),0) FROM console_notice WHERE hidden=0`).Scan(&total, &unread, &snapshot)
	if e != nil {
		noticeError(w)
		return
	}
	rows, e := tx.QueryContext(ctx, `SELECT seq,subject,fact,observed_at,seen,CASE WHEN subject LIKE 'job:%' THEN EXISTS(SELECT 1 FROM job_run WHERE id=substr(subject,5)) ELSE EXISTS(SELECT 1 FROM acquisition_order WHERE id=substr(subject,7)) END FROM console_notice WHERE hidden=0 ORDER BY seq DESC LIMIT ? OFFSET ?`, limit, offset)
	if e != nil {
		noticeError(w)
		return
	}
	items := []map[string]any{}
	for rows.Next() {
		var seq int64
		var subj, fact, at string
		var seen, canOpen bool
		if e = rows.Scan(&seq, &subj, &fact, &at, &seen, &canOpen); e != nil {
			rows.Close()
			noticeError(w)
			return
		}
		title := "任务执行失败"
		switch fact {
		case "waiting_user":
			title = "获取任务需要处理"
		case "succeeded":
			title = "获取任务已完成"
		}
		label := "获取任务"
		if strings.HasPrefix(subj, "job:") {
			label = "后台作业"
		}
		items = append(items, map[string]any{"id": "notice:" + strconv.FormatInt(seq, 10), "jobId": subj, "canOpen": canOpen, "title": title, "functionLabel": label, "updatedAt": at, "unread": !seen})
	}
	e = rows.Err()
	rows.Close()
	if e != nil || tx.Commit() != nil {
		noticeError(w)
		return
	}
	conditions := []map[string]any{}
	if s.panCoord != nil && s.panCoord.State().Open {
		conditions = append(conditions, map[string]any{"id": "pan115:global:circuit", "tone": "warning", "message": "115 触发风控冷却，后台请求已暂停", "href": "/config?tab=115"})
	}
	WriteJSON(w, 200, map[string]any{"items": items, "unread": unread, "unreadCount": unread, "conditions": conditions, "total": total, "through": snapshot, "decisionInbox": true, "decisionDeepLinks": true})
}
func (s *Server) handleV6NotificationItemAck(w http.ResponseWriter, r *http.Request) {
	s.noticeAck(w, r, true)
}
func (s *Server) handleV6NotificationsAck(w http.ResponseWriter, r *http.Request) {
	s.noticeAck(w, r, false)
}
func (s *Server) noticeAck(w http.ResponseWriter, r *http.Request, single bool) {
	if s.store == nil || s.store.Runtime == nil {
		noticeError(w)
		return
	}
	var id int64
	var err error
	where := "1=1"
	args := []any{}
	if single {
		raw := r.PathValue("id")
		id, err = strconv.ParseInt(strings.TrimPrefix(raw, "notice:"), 10, 64)
		if !strings.HasPrefix(raw, "notice:") || err != nil || id <= 0 {
			problem(w, 404, "通知不存在")
			return
		}
		where = "seq=?"
		args = append(args, id)
	} else if r.URL.Query().Has("through") {
		bound, err := strconv.ParseInt(r.URL.Query().Get("through"), 10, 64)
		if err != nil || bound < 0 {
			problem(w, 400, "通知范围无效")
			return
		}
		where = "seq<=?"
		args = append(args, bound)
	}
	set := "seen=1"
	if r.Method == "DELETE" || strings.HasSuffix(r.URL.Path, "/clear") {
		set = "hidden=1,seen=1"
	}
	var unread int
	err = s.store.Runtime.Write(r.Context(), func(c context.Context, tx *sql.Tx) error {
		res, e := tx.ExecContext(c, "UPDATE console_notice SET "+set+" WHERE "+where, args...)
		if e != nil {
			return e
		}
		n, e := res.RowsAffected()
		if e != nil {
			return e
		}
		if single && n == 0 {
			return sql.ErrNoRows
		}
		return tx.QueryRowContext(c, "SELECT count(*) FROM console_notice WHERE hidden=0 AND seen=0").Scan(&unread)
	})
	if errors.Is(err, sql.ErrNoRows) {
		problem(w, 404, "通知不存在")
		return
	}
	if err != nil {
		noticeError(w)
		return
	}
	WriteJSON(w, 200, map[string]any{"status": "ok", "id": r.PathValue("id"), "unread": unread, "unreadCount": unread})
}
