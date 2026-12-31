package airing

import (
	"automedia/internal/pipeline"
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"time"
)

// View is a subscription-scoped comparison with the catalog, not evidence of
// a physical NAS scan. Do not expose an acquisition/retry action from this data.
type Gap struct {
	Season  int `json:"season"`
	Episode int `json:"episode"`
}
type View struct {
	State        string `json:"state"`
	AsOf         string `json:"asOf,omitempty"`
	Aired        int    `json:"aired"`
	Held         int    `json:"held"`
	Unverified   int    `json:"unverified"`
	Unregistered []Gap  `json:"unregistered"`
}

func Read(ctx context.Context, d *sql.DB, subID string, now time.Time) (View, error) {
	out := View{State: "unknown", Unregistered: []Gap{}}
	tx, err := d.BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
	if err != nil {
		return out, err
	}
	defer tx.Rollback()
	var work, manifest, state string
	var scope sql.NullInt64
	var at int64
	err = tx.QueryRowContext(ctx, `WITH owners AS (`+active+`) SELECT s.work_id,s.season_number,d.payload,d.outcome,d.observed
 FROM subscription s JOIN owners a ON a.work=s.work_id AND a.scope IS s.season_number
 JOIN airing_observation d ON d.work_id=a.work AND d.tmdb_id=a.tid AND d.season=-1 WHERE s.id=? AND s.status='active' AND json_valid(s.quality_policy_json)`, subID).Scan(&work, &scope, &manifest, &state, &at)
	if errors.Is(err, sql.ErrNoRows) {
		return out, nil
	}
	if err != nil {
		return out, err
	}
	fresh := now.Add(-freshness).Unix()
	if at > 0 {
		out.AsOf = time.Unix(at, 0).UTC().Format(time.RFC3339)
	}
	if at > 0 && at < fresh {
		out.State = "stale"
		return out, nil
	}
	if state != "complete" {
		return out, nil
	}
	var refs []seasonRef
	if err = json.Unmarshal([]byte(manifest), &refs); err != nil {
		return out, err
	}
	// Only current, expected-length snapshots produce positive claims. Older
	// observations remain in the cache but never silently imply zero new gaps.
	expected := 0
	for _, s := range refs {
		if scope.Valid && int64(s.Number) == scope.Int64 || !scope.Valid && s.Number > 0 {
			expected++
		}
	}
	if expected == 0 {
		return out, nil
	}
	complete, read := 0, 0
	oldest := at
	rows, err := tx.QueryContext(ctx, `SELECT o.season,o.outcome,o.observed,json_array_length(o.payload),j.value->>'count' FROM subscription s
 JOIN airing_observation d ON d.work_id=s.work_id AND d.season=-1 JOIN json_each(d.payload) j
 LEFT JOIN airing_observation o ON o.work_id=d.work_id AND o.tmdb_id=d.tmdb_id AND o.season=j.value->>'n'
 WHERE s.id=? AND (s.season_number=j.value->>'n' OR (s.season_number IS NULL AND j.value->>'n'>0))`, subID)
	if err != nil {
		return out, err
	}
	stale := false
	for rows.Next() {
		var season, stamp, n sql.NullInt64
		var status sql.NullString
		var cnt int
		if err = rows.Scan(&season, &status, &stamp, &n, &cnt); err != nil {
			rows.Close()
			return out, err
		}
		if stamp.Valid && stamp.Int64 > 0 && stamp.Int64 < fresh {
			stale = true
			continue
		}
		if !stamp.Valid || stamp.Int64 == 0 || n.Int64 != int64(cnt) || (status.String != "complete" && status.String != "partial") {
			continue
		}
		read++
		if status.String == "complete" {
			complete++
		}
		oldest = min(oldest, stamp.Int64)
	}
	err = rows.Err()
	rows.Close()
	if err != nil {
		return out, err
	}
	if read == 0 {
		if stale {
			out.State = "stale"
		}
		return out, nil
	}
	out.State = "partial"
	if complete == expected {
		out.State = "complete"
	}
	out.AsOf = time.Unix(oldest, 0).UTC().Format(time.RFC3339)
	rows, err = tx.QueryContext(ctx, `WITH observations AS (
 SELECT s.work_id,o.season season_number,ep.value->>'episode_number' episode_number,ep.value->>'air_date' air_date
 FROM subscription s JOIN airing_observation m ON m.work_id=s.work_id AND m.season=-1 JOIN json_each(m.payload) j
 JOIN airing_observation o ON o.work_id=m.work_id AND o.tmdb_id=m.tmdb_id AND o.season=j.value->>'n' AND o.observed>=? AND o.outcome IN('complete','partial') AND json_array_length(o.payload)=j.value->>'count'
 JOIN json_each(o.payload) ep WHERE s.id=?)
 SELECT e.season_number,e.episode_number,e.air_date,coalesce(n.air_date,''),
 EXISTS(SELECT 1 FROM media_asset a WHERE a.work_id=e.work_id AND a.episode_id=n.id AND a.status='active' AND trim(a.strm_path)<>''),
 EXISTS(SELECT 1 FROM media_asset a WHERE a.work_id=e.work_id AND a.episode_id=n.id AND a.status IN('unverified','active')),
 `+pipeline.HistoricalHoldSQL+`
 FROM observations e JOIN subscription s ON s.id=? LEFT JOIN media_episode n ON n.work_id=e.work_id AND n.season_number=e.season_number AND n.episode_number=e.episode_number
 WHERE `+pipeline.MatchesScopeSQL+` ORDER BY e.season_number,e.episode_number`, fresh, subID, subID)
	if err != nil {
		return out, err
	}
	defer rows.Close()
	today := now.UTC().Add(8 * time.Hour).Format(time.DateOnly)
	for rows.Next() {
		var g Gap
		var date, local string
		var present, uncertain, held bool
		if err = rows.Scan(&g.Season, &g.Episode, &date, &local, &present, &uncertain, &held); err != nil {
			return out, err
		}
		if local != "" && date != "" && local != date {
			out.State = "partial"
			continue
		}
		if !validDate(date) || date > today {
			continue
		}
		out.Aired++
		switch {
		case present:
		case held:
			out.Held++
		case uncertain:
			out.Unverified++
		default:
			out.Unregistered = append(out.Unregistered, g)
		}
	}
	err = rows.Err()
	rows.Close()
	if err != nil {
		return out, err
	}
	// If the current manifest omits a native coordinate, the visible subset is
	// still useful, but must not claim complete coverage of the subscription.
	if out.State == "complete" {
		var omitted bool
		err = tx.QueryRowContext(ctx, `WITH covered AS MATERIALIZED (
 SELECT a.season sn,j.value->>'episode_number' en FROM airing_observation a JOIN json_each(a.payload) j
 JOIN airing_observation d ON d.work_id=a.work_id AND d.season=-1 AND d.tmdb_id=a.tmdb_id
 JOIN json_each(d.payload) m ON m.value->>'n'=a.season
 WHERE a.work_id=? AND a.season>=0
 )
 SELECT EXISTS(SELECT 1 FROM subscription s JOIN media_episode e ON e.work_id=s.work_id
 LEFT JOIN covered v ON v.sn=e.season_number AND v.en=e.episode_number
 WHERE s.id=? AND `+pipeline.MatchesScopeSQL+` AND v.sn IS NULL)`, work, subID).Scan(&omitted)
		if err != nil {
			return out, err
		}
		if omitted {
			out.State = "partial"
		}
	}
	return out, nil
}
