package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"time"
)

// These are persisted preferences, not issued tokens, provider receipts or sessions.
type storedPlayerPreferences struct {
	Enabled           bool   `json:"enabled"`
	AllowRemove       bool   `json:"allowRemove"`
	Name              string `json:"name"`
	TokenLifetimeDays int    `json:"tokenLifetimeDays"`
}

type playerSettingsReader interface {
	QueryRowContext(context.Context, string, ...any) *sql.Row
}

func readPlayerPreferences(ctx context.Context, q playerSettingsReader) (storedPlayerPreferences, bool, error) {
	var cfg storedPlayerPreferences
	var raw string
	err := q.QueryRowContext(ctx, `SELECT value_json FROM app_config WHERE section='player_subscriptions' AND key='settings'`).Scan(&raw)
	if err != nil && !errors.Is(err, sql.ErrNoRows) {
		return cfg, false, err
	}
	if err == nil {
		// Do not treat JSON null or a damaged record as an empty configuration.
		var value *storedPlayerPreferences
		if err := json.Unmarshal([]byte(raw), &value); err != nil || value == nil {
			return cfg, false, errors.New("invalid stored player subscription settings")
		}
		cfg = *value
	}
	if cfg.Name == "" {
		cfg.Name = "AutoMedia"
	}
	if cfg.TokenLifetimeDays <= 0 {
		cfg.TokenLifetimeDays = 30
	}
	return cfg, err == nil, nil
}

func (s *Server) sendPlayerSettings(w http.ResponseWriter, r *http.Request, cfg storedPlayerPreferences) {
	current, err := readPlayerRuntime(r.Context(), s.store.Core.ReadDB())
	if err != nil {
		playerError(w, err)
		return
	}
	runtimeStatus := "disabled"
	if current.Enabled {
		runtimeStatus = "enabled"
	}
	if s.v6 == nil || s.v6.authDisabled {
		runtimeStatus = "unavailable"
		current = playerRuntime{}
	}
	var receipt any
	var id, verb, status, created string
	var projected bool
	err = s.store.Core.ReadDB().QueryRowContext(r.Context(), `SELECT id,verb,subscription_status,created_at,projected FROM player_command ORDER BY rowid DESC LIMIT 1`).Scan(&id, &verb, &status, &created, &projected)
	if err == nil {
		receipt = map[string]any{"id": id, "action": verb, "subscriptionStatus": status, "createdAt": created, "projected": projected}
	} else if !errors.Is(err, sql.ErrNoRows) {
		playerError(w, err)
		return
	}
	WriteJSON(w, 200, map[string]any{"lastReceipt": receipt, "runtimeStatus": runtimeStatus, "enabled": current.Enabled, "allowRemove": current.AllowRemove, "autoFollow": current.AutoFollow,
		"storedEnabled": cfg.Enabled, "storedAllowRemove": cfg.AllowRemove, "name": cfg.Name, "username": consolePrincipal(r).Username, "tokenLifetimeDays": 30,
		"secureTransport": playerSecure(r)})
}
func (s *Server) handleV6PlayerSubscriptionsGet(w http.ResponseWriter, r *http.Request) {
	playerNoStore(w)
	if s.store == nil || s.store.Core == nil {
		playerError(w, errors.New("store unavailable"))
		return
	}
	cfg, _, err := readPlayerPreferences(r.Context(), s.store.Core.ReadDB())
	if err != nil {
		playerError(w, err)
		return
	}
	s.sendPlayerSettings(w, r, cfg)
}
func (s *Server) handleV6PlayerSubscriptionsPut(w http.ResponseWriter, r *http.Request) {
	playerNoStore(w)
	var req struct {
		Enabled     *bool `json:"enabled"`
		AllowRemove bool  `json:"allowRemove"`
		AutoFollow  bool  `json:"autoFollow"`
	}
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4096))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&req); err != nil || req.Enabled == nil || dec.Decode(new(any)) != io.EOF || !*req.Enabled && (req.AllowRemove || req.AutoFollow) {
		WriteJSON(w, 400, map[string]string{"detail": "播放器订阅参数无效"})
		return
	}
	if !s.playerReady(w, r) {
		return
	}
	next := playerRuntime{*req.Enabled, req.AllowRemove, req.AutoFollow}
	var legacy storedPlayerPreferences
	err := s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		if err := s.requireCurrentPlayerAdmin(ctx, tx, r); err != nil {
			return err
		}
		old, e := readPlayerRuntime(ctx, tx)
		if e != nil {
			return e
		}
		legacy, _, e = readPlayerPreferences(ctx, tx)
		if e != nil {
			return e
		}
		now := time.Now().UTC().Format(time.RFC3339Nano)
		if !next.Enabled && (legacy.Enabled || legacy.AllowRemove) {
			if _, e = tx.ExecContext(ctx, `UPDATE app_config SET value_json=json_set(value_json,'$.enabled',json('false'),'$.allowRemove',json('false')),updated_at=? WHERE section='player_subscriptions' AND key='settings'`, now); e != nil {
				return e
			}
			legacy, _, e = readPlayerPreferences(ctx, tx)
			if e != nil || legacy.Enabled || legacy.AllowRemove {
				return errors.New("legacy disable not persisted")
			}
		}
		if next == old {
			return nil
		}
		raw, _ := json.Marshal(next)
		if _, e = tx.ExecContext(ctx, `INSERT INTO app_config(section,key,value_json,updated_at) VALUES('player_subscriptions',?,?,?) ON CONFLICT(section,key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at`, playerRuntimeKey, string(raw), now); e != nil {
			return e
		}
		saved, e := readPlayerRuntime(ctx, tx)
		if e != nil || saved != next {
			return errors.New("player configuration not persisted")
		}
		// Atomic protocol changes fence every still player-owned declaration.
		// Keep app_config free of triggers: the offline disabled-config
		// migration verifies that isolation surface.
		var expected int
		if e = tx.QueryRowContext(ctx, `SELECT count(*) FROM player_subscription_origin WHERE managed=0`).Scan(&expected); e != nil {
			return e
		}
		res, e := tx.ExecContext(ctx, `UPDATE player_authorization_revision SET generation=generation+1 WHERE subscription_id IN(SELECT subscription_id FROM player_subscription_origin WHERE managed=0)`)
		if e != nil {
			return e
		}
		if n, e := res.RowsAffected(); e != nil || n != int64(expected) {
			return errors.New("player authorization generation not persisted")
		}
		if !next.Enabled {
			return revokePlayers(ctx, tx, "")
		}
		if old.AutoFollow && !next.AutoFollow {
			return pausePlayerSubscriptions(ctx, tx, "")
		}
		return nil
	})
	if err != nil {
		playerError(w, err)
		return
	}
	s.sendPlayerSettings(w, r, legacy)
}
func (s *Server) handleV6PlayerSubscriptionsRevoke(w http.ResponseWriter, r *http.Request) {
	if !s.playerReady(w, r) {
		return
	}
	err := s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		if err := s.requireCurrentPlayerAdmin(ctx, tx, r); err != nil {
			return err
		}
		return revokePlayers(ctx, tx, "")
	})
	if err != nil {
		playerError(w, err)
		return
	}
	WriteJSON(w, 200, map[string]string{"status": "revoked"})
}
