package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"
)

type playerSubscription struct {
	ID                                    int64
	Sub, Work, Kind, Title, Status, Owner string
	TMDB                                  int64
	Year, Season                          sql.NullInt64
	Managed, Cancelled                    bool
	Poster                                string
}

const playerSelect = `SELECT ext.id,s.id,w.id,w.media_type,w.title,s.status,o.principal_id,w.primary_tmdb_id,w.year,s.season_number,o.managed,o.self_cancelled,w.poster_path FROM player_subscription_origin o JOIN subscription s ON s.id=o.subscription_id JOIN player_subscription_id ext ON ext.subscription_id=s.id JOIN media_work w ON w.id=s.work_id`

func scanPlayerSubscription(row interface{ Scan(...any) error }) (playerSubscription, error) {
	var p playerSubscription
	err := row.Scan(&p.ID, &p.Sub, &p.Work, &p.Kind, &p.Title, &p.Status, &p.Owner, &p.TMDB, &p.Year, &p.Season, &p.Managed, &p.Cancelled, &p.Poster)
	return p, err
}
func playerObject(p *playerSubscription) map[string]any {
	v := map[string]any{"id": nil, "name": nil, "year": nil, "type": nil, "media_source": nil, "media_id": nil, "tmdbid": nil, "season": nil, "poster": nil, "state": nil, "vote": 0.0, "total_episode": 0, "start_episode": 0, "lack_episode": 0}
	if p == nil {
		return v
	}
	v["id"] = p.ID
	v["name"] = p.Title
	v["media_source"] = "themoviedb"
	v["media_id"] = strconv.FormatInt(p.TMDB, 10)
	v["tmdbid"] = p.TMDB
	v["type"] = "电影"
	v["state"] = "N"
	if p.Kind == "tv" {
		v["type"] = "电视剧"
		v["start_episode"] = 1
		if p.Season.Valid {
			v["season"] = p.Season.Int64
		}
	}
	if p.Year.Valid && p.Year.Int64 >= 1000 && p.Year.Int64 <= 9999 {
		v["year"] = strconv.FormatInt(p.Year.Int64, 10)
	}
	if strings.HasPrefix(p.Poster, "/") && !strings.HasPrefix(p.Poster, "//") {
		v["poster"] = "https://image.tmdb.org/t/p/w342" + p.Poster
	}
	v["subscription_status"] = p.Status // legacy client may ignore; never claims acquisition done
	return v
}
func (s *Server) handlePlayerList(w http.ResponseWriter, r *http.Request) {
	if !s.playerReady(w, r) {
		return
	}
	ctx := r.Context()
	tx, err := s.store.Core.ReadDB().BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
	if err != nil {
		playerError(w, err)
		return
	}
	defer tx.Rollback()
	a, _, err := authenticatePlayer(ctx, tx, r)
	if err != nil {
		playerError(w, err)
		return
	}
	items := []map[string]any{}
	if a.Username == r.PathValue("username") {
		rows, e := tx.QueryContext(ctx, playerSelect+` WHERE o.principal_id=? AND s.status!='archived' ORDER BY ext.id`, a.ID)
		if e != nil {
			playerError(w, e)
			return
		}
		defer rows.Close()
		for rows.Next() {
			p, e := scanPlayerSubscription(rows)
			if e != nil {
				playerError(w, e)
				return
			}
			items = append(items, playerObject(&p))
		}
		if e = rows.Err(); e != nil {
			playerError(w, e)
			return
		}
	}
	WriteJSON(w, 200, items)
}
func (s *Server) handlePlayerLookup(w http.ResponseWriter, r *http.Request) {
	if !s.playerReady(w, r) {
		return
	}
	ctx := r.Context()
	tx, err := s.store.Core.ReadDB().BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
	if err != nil {
		playerError(w, err)
		return
	}
	defer tx.Rollback()
	a, _, err := authenticatePlayer(ctx, tx, r)
	if err != nil {
		playerError(w, err)
		return
	}
	query, qerr := url.ParseQuery(r.URL.RawQuery)
	if qerr != nil {
		playerError(w, errPlayerInput)
		return
	}
	i, err := playerLookupScope(r.PathValue("media_key"), query)
	if err != nil {
		playerError(w, err)
		return
	}
	if i.Season == nil {
		p, e := lookupPlayerUnscoped(ctx, tx, i, a.ID)
		if e != nil {
			playerError(w, e)
			return
		}
		WriteJSON(w, 200, playerObject(p))
		return
	}
	scope, err := resolvePlayerScope(ctx, tx, i)
	if playerScopeNotFound(err) {
		WriteJSON(w, 200, playerObject(nil))
		return
	}
	if err != nil {
		playerError(w, err)
		return
	}
	p, err := scanPlayerSubscription(tx.QueryRowContext(ctx, playerSelect+` WHERE w.id=? AND s.season_number IS ? AND o.principal_id=? AND s.status!='archived'`, scope.work, nullSeason(scope.season), a.ID))
	if playerScopeNotFound(err) {
		WriteJSON(w, 200, playerObject(nil))
		return
	}
	if err != nil {
		playerError(w, err)
		return
	}
	WriteJSON(w, 200, playerObject(&p))
}
func setPlayerStatus(ctx context.Context, tx *sql.Tx, sub, status string, cancelled bool) error {
	if _, err := tx.ExecContext(ctx, `UPDATE player_subscription_origin SET player_write=1,self_cancelled=? WHERE subscription_id=? AND managed=0`, cancelled, sub); err != nil {
		return err
	}
	if _, err := tx.ExecContext(ctx, `UPDATE subscription SET status=?,updated_at=? WHERE id=?`, status, time.Now().UTC().Format(time.RFC3339Nano), sub); err != nil {
		return err
	}
	if _, err := tx.ExecContext(ctx, `UPDATE player_subscription_origin SET player_write=0 WHERE subscription_id=?`, sub); err != nil {
		return err
	}
	var got string
	var own bool
	err := tx.QueryRowContext(ctx, `SELECT s.status,o.self_cancelled FROM subscription s JOIN player_subscription_origin o ON o.subscription_id=s.id WHERE s.id=? AND o.managed=0 AND o.player_write=0`, sub).Scan(&got, &own)
	if err != nil || got != status || own != cancelled {
		return errors.New("player status not persisted")
	}
	return nil
}
func recordPlayerCommand(ctx context.Context, tx *sql.Tx, principal, sub, verb, status string) (string, error) {
	secret, err := playerSecret()
	if err != nil {
		return "", err
	}
	id := "playercmd_" + secret
	_, err = tx.ExecContext(ctx, `INSERT INTO player_command(id,principal_id,subscription_id,verb,subscription_status,created_at) VALUES(?,?,?,?,?,?)`, id, principal, sub, verb, status, time.Now().UTC().Format(time.RFC3339Nano))
	if err != nil {
		return "", err
	}
	var check string
	err = tx.QueryRowContext(ctx, `SELECT id FROM player_command WHERE id=?`, id).Scan(&check)
	return id, err
}
func (s *Server) handlePlayerCreate(w http.ResponseWriter, r *http.Request) {
	if !s.playerReady(w, r) {
		return
	}
	var raw map[string]json.RawMessage
	if e := readPlayerJSON(w, r, &raw); e != nil {
		playerError(w, e)
		return
	}
	i, e := parsePlayerCreate(raw)
	if e != nil {
		playerError(w, e)
		return
	}
	var ext int64
	var status, cmd string
	e = s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		a, cfg, err := authenticatePlayer(ctx, tx, r)
		if err != nil {
			return err
		}
		scope, err := resolvePlayerScope(ctx, tx, i)
		if err != nil {
			return err
		}
		// Core model only permits one work per numeric TMDB ID, so never
		// upsert the title/type across collisions or trust names as ownership.
		var existing string
		err = tx.QueryRowContext(ctx, `SELECT id FROM subscription WHERE work_id=? AND season_number IS ?`, scope.work, nullSeason(scope.season)).Scan(&existing)
		if err != nil && !errors.Is(err, sql.ErrNoRows) {
			return err
		}
		var duplicate int
		if err = tx.QueryRowContext(ctx, `SELECT count(*) FROM subscription WHERE work_id=? AND (season_number IS ? OR (status!='archived' AND (season_number IS NULL OR ? IS NULL))) AND id!=?`, scope.work, nullSeason(scope.season), nullSeason(scope.season), existing).Scan(&duplicate); err != nil {
			return err
		}
		if duplicate > 0 {
			return errPlayerConflict
		}
		status = "paused"
		if cfg.AutoFollow && scope.known {
			status = "active"
		}
		if existing != "" {
			p, err := scanPlayerSubscription(tx.QueryRowContext(ctx, playerSelect+` WHERE s.id=?`, existing))
			if errors.Is(err, sql.ErrNoRows) {
				return errPlayerConflict
			}
			if err != nil {
				return err
			}
			if p.Owner != a.ID || p.Managed {
				return errPlayerConflict
			}
			ext = p.ID
			if p.Status != "archived" {
				status = p.Status
				err = tx.QueryRowContext(ctx, `SELECT id FROM player_command WHERE subscription_id=? AND principal_id=? ORDER BY rowid DESC LIMIT 1`, existing, a.ID).Scan(&cmd)
				return err
			}
			if !p.Cancelled {
				return errPlayerConflict
			}
			if err = setPlayerStatus(ctx, tx, existing, status, false); err != nil {
				return err
			}
			cmd, err = recordPlayerCommand(ctx, tx, a.ID, existing, "restore", status)
			return err
		}
		var work string
		err = tx.QueryRowContext(ctx, `SELECT id FROM media_work WHERE id=?`, scope.work).Scan(&work)
		if errors.Is(err, sql.ErrNoRows) {
			var year any
			if i.Year != nil {
				year = *i.Year
			}
			if _, err = tx.ExecContext(ctx, `INSERT INTO media_work(id,media_type,primary_tmdb_id,title,year,updated_at) VALUES(?,?,?,?,?,?)`, scope.work, i.Kind, i.ID, i.Title, year, time.Now().UTC().Format(time.RFC3339Nano)); err != nil {
				return err
			}
		} else if err != nil {
			return err
		}
		secret, err := playerSecret()
		if err != nil {
			return err
		}
		sub := "sub_" + secret
		now := time.Now().UTC().Format(time.RFC3339Nano)
		if _, err = tx.ExecContext(ctx, `INSERT INTO subscription(id,work_id,season_number,status,quality_policy_json,source_pref_json,created_at,updated_at) VALUES(?,?,?,?,'{"start_episode":1,"syncEpisodes":false}','{}',?,?)`, sub, scope.work, nullSeason(scope.season), status, now, now); err != nil {
			return err
		}
		if _, err = tx.ExecContext(ctx, `INSERT INTO player_subscription_origin(subscription_id,principal_id) VALUES(?,?)`, sub, a.ID); err != nil {
			return err
		}
		if _, err = tx.ExecContext(ctx, `INSERT INTO player_subscription_id(subscription_id) VALUES(?)`, sub); err != nil {
			return err
		}
		p, err := scanPlayerSubscription(tx.QueryRowContext(ctx, playerSelect+` WHERE s.id=? AND o.principal_id=? AND s.status=?`, sub, a.ID, status))
		if err != nil {
			return err
		}
		ext = p.ID
		cmd, err = recordPlayerCommand(ctx, tx, a.ID, sub, "create", status)
		return err
	})
	if e != nil {
		playerError(w, e)
		return
	}
	// The subscription is already durable. A failed local projection may be
	// recovered on next request/start; do not equate it with acquisition success.
	s.projectPlayerCommands(r.Context())
	data := map[string]any{"id": ext, "subscriptionStatus": status}
	if cmd != "" {
		data["receiptId"] = cmd
	}
	WriteJSON(w, 200, map[string]any{"success": true, "message": nil, "data": data})
}
func (s *Server) handlePlayerRemove(w http.ResponseWriter, r *http.Request) {
	if !s.playerReady(w, r) {
		return
	}
	query, qerr := url.ParseQuery(r.URL.RawQuery)
	if qerr != nil {
		playerError(w, errPlayerInput)
		return
	}
	i, e := playerLookupScope(r.PathValue("media_key"), query)
	if e != nil {
		playerError(w, e)
		return
	}
	e = s.store.Core.Write(r.Context(), func(ctx context.Context, tx *sql.Tx) error {
		a, cfg, err := authenticatePlayer(ctx, tx, r)
		if err != nil {
			return err
		}
		if !cfg.AllowRemove {
			return errPlayerDenied
		}
		scope, err := resolvePlayerScope(ctx, tx, i)
		if playerScopeNotFound(err) {
			return errPlayerNotFound
		}
		if err != nil {
			return err
		}
		p, err := scanPlayerSubscription(tx.QueryRowContext(ctx, playerSelect+` WHERE w.id=? AND s.season_number IS ? AND o.principal_id=?`, scope.work, nullSeason(scope.season), a.ID))
		if playerScopeNotFound(err) {
			return errPlayerNotFound
		}
		if err != nil {
			return err
		}
		if p.Managed {
			return errPlayerConflict
		}
		if p.Status == "archived" {
			if p.Cancelled {
				var verb, status string
				err = tx.QueryRowContext(ctx, `SELECT verb,subscription_status FROM player_command WHERE subscription_id=? AND principal_id=? ORDER BY rowid DESC LIMIT 1`, p.Sub, a.ID).Scan(&verb, &status)
				if err != nil {
					return err
				}
				if verb != "cancel" || status != "archived" {
					return errPlayerConflict
				}
				return nil
			}
			return errPlayerConflict
		}
		if err = setPlayerStatus(ctx, tx, p.Sub, "archived", true); err != nil {
			return err
		}
		_, err = recordPlayerCommand(ctx, tx, a.ID, p.Sub, "cancel", "archived")
		return err
	})
	if e != nil {
		playerError(w, e)
		return
	}
	s.projectPlayerCommands(r.Context())
	WriteJSON(w, 200, map[string]any{"success": true, "message": nil, "data": map[string]any{}})
}
