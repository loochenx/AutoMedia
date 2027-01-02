package airing

import (
	"automedia/internal/adapter/tmdb"
	"automedia/internal/pipeline"
	"automedia/internal/storage/db"
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"time"
)

// RefreshSubscription handles explicit creation and manual reconciliation.
// Fetch outside the writer and compare with retained identity evidence before
// registering any episode. Never turn a disputed observation into a new order.
func RefreshSubscription(ctx context.Context, store *db.SingleWriterPool, client *tmdb.Client, sub string, tmdbID int, season *int) (int, error) {
	var paused bool
	err := store.ReadDB().QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM app_config WHERE section='airing_pacing' AND (key='challenge_stop' OR (key='paused_until' AND CAST(value_json AS INTEGER)>?)))`, time.Now().Unix()).Scan(&paused)
	if err != nil || paused {
		return 0, err
	}
	manifest, err := client.AiringManifest(ctx, tmdbID)
	if err != nil {
		return 0, err
	}
	snapshots := map[int][]tmdb.AiringEpisode{}
	for _, ref := range manifest.Seasons {
		if ref.SeasonNumber < 1 || season != nil && ref.SeasonNumber != *season || ref.EpisodeCount <= 0 {
			continue
		}
		if _, exists := snapshots[ref.SeasonNumber]; exists {
			return 0, tmdb.ErrInvalidResponse
		}
		eps, err := client.SeasonAiring(ctx, tmdbID, ref.SeasonNumber, ref.ID)
		if err != nil {
			return 0, err
		}
		if len(eps) != ref.EpisodeCount {
			return 0, tmdb.ErrInvalidResponse
		}
		snapshots[ref.SeasonNumber] = eps
	}
	if len(snapshots) == 0 {
		return 0, tmdb.ErrInvalidResponse
	}
	written := 0
	err = store.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		var work string
		var start int
		if err := tx.QueryRowContext(c, `WITH owners AS (`+active+`) SELECT s.work_id,`+pipeline.ScopeStartSQL+` FROM subscription s JOIN owners a ON a.work=s.work_id AND a.scope IS s.season_number WHERE s.id=? AND s.status='active' AND a.tid=? AND a.scope IS ?`, sub, tmdbID, season).Scan(&work, &start); err != nil {
			return err
		}
		var year any
		if d, err := time.Parse(time.DateOnly, manifest.FirstAirDate); err == nil {
			year = d.Year()
		}
		if _, err := tx.ExecContext(c, `UPDATE media_work SET poster_path=CASE WHEN poster_path='' THEN ? ELSE poster_path END, original_title=CASE WHEN original_title='' THEN ? ELSE original_title END, year=coalesce(year,?) WHERE id=?`, manifest.PosterPath, manifest.OriginalName, year, work); err != nil {
			return err
		}
		index, err := readIdentityIndex(c, tx, work, -2)
		if err != nil {
			return err
		}
		for sn, eps := range snapshots {
			for _, ep := range eps {
				index.add(ep.ID, Gap{sn, ep.Number})
			}
		}
		for sn, eps := range snapshots {
			t := &target{work: work, id: tmdbID, season: sn, count: len(eps), old: "[]"}
			if err := tx.QueryRowContext(c, "SELECT payload FROM airing_observation WHERE work_id=? AND season=?", work, sn).Scan(&t.old); err != nil && err != sql.ErrNoRows {
				return err
			}
			raw, _, err := observations(eps, t, time.Now(), index)
			if err != nil {
				return err
			}
			var checked []observedEpisode
			if err := json.Unmarshal(raw, &checked); err != nil {
				return err
			}
			details := map[int]tmdb.AiringEpisode{}
			for _, ep := range eps {
				details[ep.ID] = ep
			}
			for _, v := range checked {
				if v.Number < start || v.unresolved() || v.Disputed || index.overflow || index.collides(v.ID, Gap{sn, v.Number}) {
					continue
				}
				v.Name, v.Runtime = details[v.ID].Name, details[v.ID].Runtime
				if err := insertEpisode(c, tx, work, v); err != nil {
					return err
				}
				written++
			}
		}
		return nil
	})
	if err != nil {
		return 0, err
	}
	return written, nil
}

// Register requires explicit enrollment. Observation alone cannot authorize acquisition.
func Register(ctx context.Context, store *db.SingleWriterPool, sub string, now time.Time) error {
	return store.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		var work string
		var start int
		err := tx.QueryRowContext(c, `WITH owners AS (`+active+`) SELECT s.work_id,`+pipeline.ScopeStartSQL+` FROM subscription s JOIN owners a ON a.work=s.work_id AND a.scope IS s.season_number WHERE s.id=? AND s.status='active' AND json_extract(s.quality_policy_json,'$.syncEpisodes')=1 AND NOT EXISTS(SELECT 1 FROM app_config WHERE section='airing_pacing' AND key='challenge_stop')`, sub).Scan(&work, &start)
		if err == sql.ErrNoRows {
			return nil
		}
		if err != nil {
			return err
		}
		index, err := readIdentityIndex(c, tx, work, -2)
		if err != nil || index.overflow {
			return err
		}
		fresh := now.Add(-freshness).Unix()
		rows, err := tx.QueryContext(c, `SELECT a.payload FROM subscription s
 JOIN airing_observation m ON m.work_id=s.work_id AND m.season=-1 AND m.outcome='complete' AND m.observed>=?
 JOIN json_each(m.payload) j JOIN airing_observation a ON a.work_id=m.work_id AND a.tmdb_id=m.tmdb_id AND a.season=j.value->>'n'
 WHERE s.id=? AND (s.season_number=a.season OR (s.season_number IS NULL AND a.season>0))
 AND a.observed>=? AND a.outcome IN ('complete','partial') AND json_array_length(a.payload)=j.value->>'count'`, fresh, sub, fresh)
		if err != nil {
			return err
		}
		defer rows.Close()
		var all []observedEpisode
		for rows.Next() {
			var raw string
			var eps []observedEpisode
			if err := rows.Scan(&raw); err != nil {
				return err
			}
			if err := json.Unmarshal([]byte(raw), &eps); err != nil {
				return err
			}
			all = append(all, eps...)
		}
		if err := rows.Err(); err != nil {
			return err
		}
		for _, v := range all {
			if v.Number < start || v.unresolved() || v.Disputed || v.ID <= 0 || !validDate(v.Date) || v.Date > airingDay(now) || index.collides(v.ID, Gap{v.Season, v.Number}) {
				continue
			}
			if err := insertEpisode(c, tx, work, v); err != nil {
				return err
			}
		}
		return nil
	})
}
// ResetChallengeStop clears persisted airing pacing fences and resets challenge rows back to pending.
func ResetChallengeStop(ctx context.Context, store *db.SingleWriterPool) (int64, error) {
	if store == nil {
		return 0, sql.ErrConnDone
	}
	var resetRows int64
	err := store.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		if _, err := tx.ExecContext(c, `DELETE FROM app_config WHERE section='airing_pacing' AND key IN ('challenge_stop','paused_until')`); err != nil {
			return err
		}
		res, err := tx.ExecContext(c, `UPDATE airing_observation SET outcome='pending', due=0 WHERE outcome='challenge'`)
		if err != nil {
			return err
		}
		resetRows, _ = res.RowsAffected()
		return nil
	})
	return resetRows, err
}

func insertEpisode(c context.Context, tx *sql.Tx, work string, v observedEpisode) error {
	id := fmt.Sprintf("%s:S%02dE%02d", work, v.Season, v.Number)
	_, err := tx.ExecContext(c, `INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date,title,runtime_minutes)
 SELECT ?,?,?,?,?,?,NULLIF(max(?,0),0) WHERE NOT EXISTS(SELECT 1 FROM historical_episode_protection WHERE work_id=? AND (season_number=0 OR (season_number=? AND episode_number=?)))
 AND NOT EXISTS(SELECT 1 FROM media_asset WHERE work_id=? AND episode_id=? AND status IN ('active','unverified'))
 ON CONFLICT(work_id,season_number,episode_number) DO UPDATE SET
 air_date=CASE WHEN excluded.air_date!='' AND media_episode.air_date!=excluded.air_date THEN excluded.air_date ELSE media_episode.air_date END,
 title=CASE WHEN media_episode.title='' THEN excluded.title ELSE media_episode.title END,
 runtime_minutes=coalesce(media_episode.runtime_minutes,excluded.runtime_minutes)
 WHERE media_episode.id=excluded.id AND ((excluded.air_date!='' AND media_episode.air_date!=excluded.air_date) OR (media_episode.title='' AND excluded.title!='') OR (media_episode.runtime_minutes IS NULL AND excluded.runtime_minutes IS NOT NULL))`, id, work, v.Season, v.Number, v.Date, v.Name, v.Runtime, work, v.Season, v.Number, work, id)
	return err
}
