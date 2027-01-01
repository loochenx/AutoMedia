package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"net/http"
	"time"
)

type playerRuntime struct {
	Enabled     bool `json:"enabled"`
	AllowRemove bool `json:"allowRemove"`
	AutoFollow  bool `json:"autoFollow"`
}

const playerRuntimeKey = "protocol_v1"

func readPlayerRuntime(ctx context.Context, q playerQuery) (playerRuntime, error) {
	var raw string
	err := q.QueryRowContext(ctx, `SELECT value_json FROM app_config WHERE section='player_subscriptions' AND key=?`, playerRuntimeKey).Scan(&raw)
	if errors.Is(err, sql.ErrNoRows) {
		return playerRuntime{}, nil
	}
	if err != nil {
		return playerRuntime{}, err
	}
	var cfg *playerRuntime
	if err = json.Unmarshal([]byte(raw), &cfg); err != nil || cfg == nil {
		return playerRuntime{}, errors.New("corrupt player configuration")
	}
	if !cfg.Enabled && (cfg.AllowRemove || cfg.AutoFollow) {
		return playerRuntime{}, errors.New("invalid player configuration")
	}
	return *cfg, nil
}

// Only unadopted, player-owned active subscriptions are paused on disable or
// revoke. The guard is set inside this serialized transaction, never across I/O.
func pausePlayerSubscriptions(ctx context.Context, tx *sql.Tx, principal string) error {
	var bad int
	if err := tx.QueryRowContext(ctx, `SELECT count(*) FROM player_subscription_origin WHERE player_write!=0`).Scan(&bad); err != nil {
		return err
	}
	if bad != 0 {
		return errors.New("player write guard unexpectedly set")
	}

	if _, err := tx.ExecContext(ctx, `UPDATE player_subscription_origin SET player_write=1 WHERE managed=0 AND (?='' OR principal_id=?)`, principal, principal); err != nil {
		return err
	}
	if _, err := tx.ExecContext(ctx, `UPDATE subscription SET status='paused',updated_at=? WHERE status='active' AND id IN(SELECT subscription_id FROM player_subscription_origin WHERE player_write=1)`, time.Now().UTC().Format(time.RFC3339Nano)); err != nil {
		return err
	}
	if _, err := tx.ExecContext(ctx, `UPDATE player_subscription_origin SET player_write=0 WHERE player_write=1`); err != nil {
		return err
	}
	if err := tx.QueryRowContext(ctx, `SELECT count(*) FROM player_subscription_origin o JOIN subscription s ON s.id=o.subscription_id WHERE o.player_write!=0 OR (o.managed=0 AND (?='' OR o.principal_id=?) AND s.status='active')`, principal, principal).Scan(&bad); err != nil {
		return err
	}
	if bad != 0 {
		return errors.New("player pause not persisted")
	}
	return nil
}
func revokePlayers(ctx context.Context, tx *sql.Tx, principal string) error {
	var expected int
	if err := tx.QueryRowContext(ctx, `SELECT count(*) FROM player_principal WHERE ?='' OR id=?`, principal, principal).Scan(&expected); err != nil {
		return err
	}
	res, err := tx.ExecContext(ctx, `UPDATE player_principal SET generation=generation+1 WHERE ?='' OR id=?`, principal, principal)
	if err != nil {
		return err
	}
	if n, e := res.RowsAffected(); e != nil || n != int64(expected) {
		return errors.New("player generation not updated")
	}
	if _, err := tx.ExecContext(ctx, `DELETE FROM player_session WHERE ?='' OR principal_id=?`, principal, principal); err != nil {
		return err
	}
	var remaining int
	if err := tx.QueryRowContext(ctx, `SELECT count(*) FROM player_session WHERE ?='' OR principal_id=?`, principal, principal).Scan(&remaining); err != nil {
		return err
	}
	if remaining != 0 {
		return errors.New("player sessions not revoked")
	}
	return pausePlayerSubscriptions(ctx, tx, principal)
}

type playerDeviceView struct {
	ID       string `json:"id"`
	Username string `json:"username"`
	Enabled  bool   `json:"enabled"`
	Sessions int    `json:"sessions"`
}

func (s *Server) handlePlayerDevices(w http.ResponseWriter, r *http.Request) {
	playerNoStore(w)
	if s.store == nil || s.store.Core == nil {
		playerError(w, errors.New("store unavailable"))
		return
	}
	rows, err := s.store.Core.ReadDB().QueryContext(r.Context(), `SELECT p.id,p.username,p.enabled,(SELECT count(*) FROM player_session WHERE principal_id=p.id AND generation=p.generation AND expires_at>?) FROM player_principal p ORDER BY username`, time.Now().Unix())
	if err != nil {
		playerError(w, err)
		return
	}
	defer rows.Close()
	devices := []playerDeviceView{}
	for rows.Next() {
		var v playerDeviceView
		if err = rows.Scan(&v.ID, &v.Username, &v.Enabled, &v.Sessions); err != nil {
			playerError(w, err)
			return
		}
		devices = append(devices, v)
	}
	if err = rows.Err(); err != nil {
		playerError(w, err)
		return
	}
	WriteJSON(w, 200, devices)
}
func (s *Server) handlePlayerDeviceCreate(w http.ResponseWriter, r *http.Request) {
	s.changePlayerDevice(w, r, false)
}
func (s *Server) handlePlayerDeviceRotate(w http.ResponseWriter, r *http.Request) {
	s.changePlayerDevice(w, r, true)
}
func (s *Server) changePlayerDevice(w http.ResponseWriter, r *http.Request, rotate bool) {
	if !s.playerReady(w, r) {
		return
	}
	var req struct {
		Username string `json:"username"`
	}
	if !rotate {
		if err := readPlayerJSON(w, r, &req); err != nil || !playerNamePattern.MatchString(req.Username) {
			playerError(w, errPlayerInput)
			return
		}
	}
	// Independent generated password; not set by or derived from console login.
	password, err := playerSecret()
	if err != nil {
		playerError(w, err)
		return
	}
	if !s.v6.startCredentialCheck(w) {
		return
	}
	defer func() { <-s.v6.credentialChecks }()
	salt, err := playerSalt()
	if err != nil {
		playerError(w, err)
		return
	}
	verifier, err := consoleVerifier(password, salt)
	if err != nil {
		playerError(w, err)
		return
	}
	id, err := playerSecret()
	if err != nil {
		playerError(w, err)
		return
	}
	if rotate {
		id = r.PathValue("id")
	}
	err = s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		if err := s.requireCurrentPlayerAdmin(ctx, tx, r); err != nil {
			return err
		}
		if rotate {
			if e := tx.QueryRowContext(ctx, `SELECT username FROM player_principal WHERE id=? AND enabled=1`, id).Scan(&req.Username); e != nil {
				return e
			}
			if e := revokePlayers(ctx, tx, id); e != nil {
				return e
			}
			if _, e := tx.ExecContext(ctx, `UPDATE player_principal SET salt=?,verifier=? WHERE id=?`, salt, verifier, id); e != nil {
				return e
			}
		} else {
			var found int
			if e := tx.QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM player_principal WHERE username=?)`, req.Username).Scan(&found); e != nil {
				return e
			}
			if found != 0 {
				return errPlayerConflict
			}
			if _, e := tx.ExecContext(ctx, `INSERT INTO player_principal(id,username,salt,verifier,created_at) VALUES(?,?,?,?,?)`, id, req.Username, salt, verifier, time.Now().UTC().Format(time.RFC3339Nano)); e != nil {
				return e
			}
		}
		var ok int
		if e := tx.QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM player_principal WHERE id=? AND username=? AND salt=? AND verifier=? AND enabled=1)`, id, req.Username, salt, verifier).Scan(&ok); e != nil {
			return e
		}
		if ok != 1 {
			return errors.New("credential not persisted")
		}
		return nil
	})
	if err != nil {
		playerError(w, err)
		return
	}
	WriteJSON(w, 200, map[string]any{"id": id, "username": req.Username, "password": password})
}
func (s *Server) handlePlayerDeviceRevoke(w http.ResponseWriter, r *http.Request) {
	if !s.playerReady(w, r) {
		return
	}
	id := r.PathValue("id")
	err := s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		if err := s.requireCurrentPlayerAdmin(ctx, tx, r); err != nil {
			return err
		}
		var found string
		if e := tx.QueryRowContext(ctx, `SELECT id FROM player_principal WHERE id=?`, id).Scan(&found); e != nil {
			return e
		}
		if e := revokePlayers(ctx, tx, id); e != nil {
			return e
		}
		if _, e := tx.ExecContext(ctx, `UPDATE player_principal SET enabled=0 WHERE id=?`, id); e != nil {
			return e
		}
		var enabled bool
		if e := tx.QueryRowContext(ctx, `SELECT enabled FROM player_principal WHERE id=?`, id).Scan(&enabled); e != nil {
			return e
		}
		if enabled {
			return errors.New("device disable not persisted")
		}
		return nil
	})
	if err != nil {
		playerError(w, err)
		return
	}
	WriteJSON(w, 200, map[string]string{"status": "revoked"})
}
