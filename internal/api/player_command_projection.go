package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"log/slog"
	"time"

	"automedia/internal/storage/db"
)

var errProjectionNotCommitted = errors.New("player receipt acknowledgement not persisted")

const playerProjectionBatch = 100
const playerProjectionBurst = 4

// Project already committed local declarations, not acquisition. Projection
// failure is recoverable and can never regenerate an external operation.
func (s *Server) projectPlayerCommands(ctx context.Context) {
	if s.store == nil || s.store.Core == nil || s.store.Runtime == nil {
		return
	}
	if _, err := s.drainPlayerCommands(ctx, s.store); err != nil {
		slog.Warn("player subscription receipt projection deferred")
	}
}
func (s *Server) drainPlayerCommands(ctx context.Context, store *db.DualStore) (bool, error) {
	for !s.playerProjectionMu.TryLock() {
		select {
		case <-ctx.Done():
			return true, ctx.Err()
		case <-store.Core.Done():
			return false, db.ErrClosed
		case <-time.After(10 * time.Millisecond):
		}
	}
	defer s.playerProjectionMu.Unlock()
	for i := 0; i < playerProjectionBurst; i++ {
		n, e := flushPlayerCommands(ctx, store)
		if e != nil {
			return true, e
		}
		if n < playerProjectionBatch {
			return false, nil
		}
	}
	return true, nil
}
func (s *Server) startPlayerProjection(store *db.DualStore) bool {
	if store == nil || store.Core == nil || store.Runtime == nil {
		return false
	}
	s.playerProjectionWorkerMu.Lock()
	if s.playerProjectionStore == store {
		s.playerProjectionWorkerMu.Unlock()
		return false
	}
	if s.playerProjectionCancel != nil {
		s.playerProjectionCancel()
	}
	workerCtx, cancelWorker := context.WithCancel(context.Background())
	s.playerProjectionStore = store
	s.playerProjectionCancel = cancelWorker
	s.playerProjectionWorkerMu.Unlock()
	// One store-lifetime continuation covers old backlog and failures even
	// without subsequent API mutations. Burst size and failure delay are bounded.
	go func() {
		wait := 2 * time.Second
		for {
			timer := time.NewTimer(wait)
			select {
			case <-workerCtx.Done():
				timer.Stop()
				return
			case <-store.Core.Done():
				timer.Stop()
				return
			case <-store.Runtime.Done():
				timer.Stop()
				return
			case <-timer.C:
			}
			ctx, cancel := context.WithTimeout(workerCtx, 20*time.Second)
			more, err := s.drainPlayerCommands(ctx, store)
			cancel()
			if err != nil {
				slog.Warn("player subscription receipt projection deferred")
				wait = max(30*time.Second, min(5*time.Minute, wait*2))
			} else if more {
				wait = 2 * time.Second
			} else {
				wait = 30 * time.Second
			}
		}
	}()
	return true
}
func flushPlayerCommands(ctx context.Context, store *db.DualStore) (int, error) {
	type cmd struct{ id, sub, verb, status, created string }
	rows, e := store.Core.ReadDB().QueryContext(ctx, `SELECT id,subscription_id,verb,subscription_status,created_at FROM player_command WHERE projected=0 ORDER BY created_at,id LIMIT ?`, playerProjectionBatch)
	if e != nil {
		return 0, e
	}
	var cmds []cmd
	for rows.Next() {
		var c cmd
		if e = rows.Scan(&c.id, &c.sub, &c.verb, &c.status, &c.created); e != nil {
			rows.Close()
			return 0, e
		}
		cmds = append(cmds, c)
	}
	e = rows.Err()
	rows.Close()
	if e != nil {
		return 0, e
	}
	var conflict error
	for _, c := range cmds {
		payload, _ := json.Marshal(map[string]any{"subscription_id": c.sub, "source": "player", "summary": "已保存播放器订阅变更（不代表获取完成）", "action": c.verb, "subscription_status": c.status})
		e = store.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
			if _, e := tx.ExecContext(ctx, `INSERT INTO job_run(id,lane,job_kind,dedupe_key,payload_json,status,created_at,updated_at) VALUES(?,'express','player_subscription_change',?,?,'succeeded',?,?) ON CONFLICT(id) DO NOTHING`, c.id, c.id, string(payload), c.created, c.created); e != nil {
				return e
			}
			var found string
			return tx.QueryRowContext(ctx, `SELECT id FROM job_run WHERE id=? AND job_kind='player_subscription_change' AND payload_json=? AND status='succeeded'`, c.id, string(payload)).Scan(&found)
		})
		if errors.Is(e, sql.ErrNoRows) {
			conflict = errProjectionNotCommitted
			continue
		}
		if e != nil {
			return 0, e
		}
		e = store.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
			if _, e := tx.ExecContext(ctx, `UPDATE player_command SET projected=1 WHERE id=?`, c.id); e != nil {
				return e
			}
			var projected bool
			if e := tx.QueryRowContext(ctx, `SELECT projected FROM player_command WHERE id=?`, c.id).Scan(&projected); e != nil {
				return e
			}
			if !projected {
				return errProjectionNotCommitted
			}
			return nil
		})
		if e != nil {
			return 0, e
		}
	}
	return len(cmds), conflict
}
