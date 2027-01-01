package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"log/slog"
)

// Project already-committed local declarations into the ordinary task history.
// No provider / metadata calls; existing scheduler consumes active declarations
// in its normal authorized cycle. Deterministic job identity makes a crash
// between runtime write and core acknowledgement replay-safe.
func (s *Server) projectPlayerCommands(ctx context.Context) {
	if s.store == nil || s.store.Core == nil || s.store.Runtime == nil {
		return
	}
	if err := s.flushPlayerCommands(ctx); err != nil {
		slog.Warn("player subscription receipt projection deferred")
	}
}
func (s *Server) flushPlayerCommands(ctx context.Context) error {
	type cmd struct{ id, sub, verb, status, created string }
	rows, e := s.store.Core.ReadDB().QueryContext(ctx, `SELECT id,subscription_id,verb,subscription_status,created_at FROM player_command WHERE projected=0 ORDER BY created_at,id LIMIT 100`)
	if e != nil {
		return e
	}
	var cmds []cmd
	for rows.Next() {
		var c cmd
		if e = rows.Scan(&c.id, &c.sub, &c.verb, &c.status, &c.created); e != nil {
			rows.Close()
			return e
		}
		cmds = append(cmds, c)
	}
	e = rows.Err()
	rows.Close()
	if e != nil {
		return e
	}
	for _, c := range cmds {
		payload, _ := json.Marshal(map[string]any{"subscription_id": c.sub, "source": "player", "summary": "已保存播放器订阅变更（不代表获取完成）", "action": c.verb, "subscription_status": c.status})
		e = s.store.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
			if _, e := tx.ExecContext(ctx, `INSERT INTO job_run(id,lane,job_kind,dedupe_key,payload_json,status,created_at,updated_at) VALUES(?,'express','player_subscription_change',?,?,'succeeded',?,?) ON CONFLICT(id) DO NOTHING`, c.id, c.id, string(payload), c.created, c.created); e != nil {
				return e
			}
			var found string
			return tx.QueryRowContext(ctx, `SELECT id FROM job_run WHERE id=? AND job_kind='player_subscription_change' AND payload_json=? AND status='succeeded'`, c.id, string(payload)).Scan(&found)
		})
		if e != nil {
			return e
		}
		e = s.store.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
			_, e := tx.ExecContext(ctx, `UPDATE player_command SET projected=1 WHERE id=?`, c.id)
			return e
		})
		if e != nil {
			return e
		}
	}
	return nil
}
