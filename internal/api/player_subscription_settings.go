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

func sendPlayerSettings(w http.ResponseWriter, r *http.Request, cfg storedPlayerPreferences) {
	// No player-facing auth or subscription consumer is registered by this build.
	// Legacy response keys never advertise active capabilities; desired flags are separate.
	WriteJSON(w, http.StatusOK, map[string]any{
		"runtimeStatus": "unavailable", "enabled": false, "allowRemove": false,
		"storedEnabled": cfg.Enabled, "storedAllowRemove": cfg.AllowRemove,
		"name": cfg.Name, "username": consolePrincipal(r).Username, "tokenLifetimeDays": cfg.TokenLifetimeDays,
	})
}

func playerRuntimeUnavailable(w http.ResponseWriter) {
	WriteJSON(w, http.StatusNotImplemented, map[string]string{
		"code": "player_runtime_unavailable", "detail": "当前版本未接入播放器订阅和登录管理，本次操作未执行。",
	})
}

func (s *Server) handleV6PlayerSubscriptionsGet(w http.ResponseWriter, r *http.Request) {
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, 503, map[string]string{"detail": "存储未就绪"})
		return
	}
	cfg, _, err := readPlayerPreferences(r.Context(), s.store.Core.ReadDB())
	if err != nil {
		WriteJSON(w, 500, map[string]string{"detail": "无法读取播放器订阅设置"})
		return
	}
	sendPlayerSettings(w, r, cfg)
}

func (s *Server) handleV6PlayerSubscriptionsPut(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Enabled     *bool `json:"enabled"`
		AllowRemove bool  `json:"allowRemove"`
	}
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4096))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&req); err != nil || req.Enabled == nil || dec.Decode(new(any)) != io.EOF {
		WriteJSON(w, 400, map[string]string{"detail": "播放器订阅参数无效"})
		return
	}
	if *req.Enabled || req.AllowRemove {
		playerRuntimeUnavailable(w)
		return
	}
	if s.store == nil || s.store.Core == nil {
		WriteJSON(w, 503, map[string]string{"detail": "存储未就绪"})
		return
	}

	// Only explicit deactivation of existing local preferences is supported.
	// No synthetic sessions/receipts, no inserted default row, no change on replay.
	var cfg storedPlayerPreferences
	err := s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		before, _, err := readPlayerPreferences(ctx, tx)
		if err != nil {
			return err
		}
		if !before.Enabled && !before.AllowRemove {
			cfg = before
			return nil
		}
		now := time.Now().UTC().Format(time.RFC3339Nano)
		res, err := tx.ExecContext(ctx, `UPDATE app_config SET value_json=json_set(value_json,'$.enabled',json('false'),'$.allowRemove',json('false'),'$.updatedAt',?),updated_at=? WHERE section='player_subscriptions' AND key='settings'`, now, now)
		if err != nil {
			return err
		}
		if n, err := res.RowsAffected(); err != nil || n != 1 {
			return errors.New("player preferences not updated")
		}
		var found bool
		cfg, found, err = readPlayerPreferences(ctx, tx)
		if err == nil && (!found || cfg.Enabled || cfg.AllowRemove) {
			return errors.New("player preferences not cleared")
		}
		return err
	})
	if err != nil {
		WriteJSON(w, 500, map[string]string{"detail": "未能关闭旧版播放器订阅设置"})
		return
	}
	sendPlayerSettings(w, r, cfg)
}

func (s *Server) handleV6PlayerSubscriptionsRevoke(w http.ResponseWriter, _ *http.Request) {
	// A local timestamp cannot prove revocation of a player token. In particular
	// do not revoke console sessions, write a timestamp or emit a success event.
	playerRuntimeUnavailable(w)
}
