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
	State            string `json:"state"`
	AsOf             string `json:"asOf,omitempty"`
	Aired            int    `json:"aired"`
	Held             int    `json:"held"`
	UnmatchedHeld    int    `json:"unmatchedHeld"`
	WholeWorkHeld    bool   `json:"wholeWorkHeld"`
	ReviewRequired   bool   `json:"reviewRequired"`
	UnverifiedAiring int    `json:"unverifiedAiring"`
	Unverified       int    `json:"unverified"`
	Unregistered     []Gap  `json:"unregistered"`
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
	err = tx.QueryRowContext(ctx, `WITH owners AS (`+active+`) SELECT s.work_id,s.season_number,coalesce(d.payload,'[]'),coalesce(d.outcome,'unknown'),coalesce(d.observed,0)
 FROM subscription s JOIN owners a ON a.work=s.work_id AND a.scope IS s.season_number
 LEFT JOIN airing_observation d ON d.work_id=a.work AND d.tmdb_id=a.tid AND d.season=-1 WHERE s.id=? AND s.status='active' AND json_valid(s.quality_policy_json)`, subID).Scan(&work, &scope, &manifest, &state, &at)
	if errors.Is(err, sql.ErrNoRows) {
		return out, nil
	}
	if err != nil {
		return out, err
	}
	known, holds, whole, err := readKnownScope(ctx, tx, subID)
	if err != nil {
		return out, err
	}
	out.UnmatchedHeld = len(holds)
	out.WholeWorkHeld = whole
	if err = tx.QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM app_config WHERE section='airing_pacing' AND key='challenge_stop') OR EXISTS(SELECT 1 FROM airing_observation WHERE outcome='challenge')`).Scan(&out.ReviewRequired); err != nil {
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
	identity, err := readIdentityIndex(ctx, tx, work, -2)
	if err != nil {
		return out, err
	}
	disputedIDs := identity.disputes()
	rows, err = tx.QueryContext(ctx, `WITH observations AS (
 SELECT s.work_id,o.season season_number,ep.value->>'episode_number' episode_number,ep.value->>'air_date' air_date,(coalesce(ep.value->>'disputed',0) OR coalesce(ep.value->>'untrusted',0)) disputed
 FROM subscription s JOIN airing_observation m ON m.work_id=s.work_id AND m.season=-1 JOIN json_each(m.payload) j
 JOIN airing_observation o ON o.work_id=m.work_id AND o.tmdb_id=m.tmdb_id AND o.season=j.value->>'n' AND o.observed>=? AND o.outcome IN('complete','partial') AND json_array_length(o.payload)=j.value->>'count'
 JOIN json_each(o.payload) ep WHERE s.id=?)
 SELECT e.season_number,e.episode_number,e.air_date,e.disputed,coalesce(n.air_date,''),
 coalesce((SELECT CASE WHEN count(DISTINCT h.air_date)>1 THEN 'conflict' ELSE min(h.air_date) END FROM migration_episode_evidence h
 WHERE h.subscription_id=s.id AND am_creation_utc(h.subscription_created)=am_creation_utc(s.created_at)
 AND h.work_id=e.work_id AND h.season_number=e.season_number AND h.episode_number=e.episode_number),''),

 EXISTS(SELECT 1 FROM media_asset a WHERE a.work_id=e.work_id AND a.episode_id=n.id AND a.status='active' AND trim(a.strm_path)<>''),
 EXISTS(SELECT 1 FROM media_asset a WHERE a.work_id=e.work_id AND a.episode_id=n.id AND a.status IN('unverified','active'))
 FROM observations e JOIN subscription s ON s.id=? LEFT JOIN media_episode n ON n.work_id=e.work_id AND n.season_number=e.season_number AND n.episode_number=e.episode_number
 WHERE `+pipeline.MatchesScopeSQL+` ORDER BY e.season_number,e.episode_number`, fresh, subID, subID)
	if err != nil {
		return out, err
	}
	defer rows.Close()
	today := airingDay(now)
	unresolved := map[Gap]bool{}
	seen := map[Gap]bool{}
	for rows.Next() {
		var g Gap
		var date, local, historical string
		var present, uncertain, disputed bool
		if err = rows.Scan(&g.Season, &g.Episode, &date, &disputed, &local, &historical, &present, &uncertain); err != nil {
			return out, err
		}
		seen[g] = true
		held := whole || holds[g]
		if local == "" {
			local = historical
		}
		if identity.overflow || disputed || disputedIDs[g] || !validDate(date) || (local != "" && local != date && !(validDate(local) && local > today && date > today)) {
			unresolved[g] = true
			continue
		}
		if date > today {
			continue
		}
		out.Aired++
		if held {
			out.Held++
			if holds[g] {
				out.UnmatchedHeld--
			}
		} else if !present && uncertain {
			out.Unverified++
		} else if !present {
			out.Unregistered = append(out.Unregistered, g)
		}
	}
	err = rows.Err()
	rows.Close()
	if err != nil {
		return out, err
	}
	// Every current native/history coordinate must be accounted for. Known
	// but omitted coordinates are not proof of missing files; count only their
	// unverified airing evidence. Historical holds remain effective regardless
	// of the originating subscription instance or TMDB response.
	for g := range known {
		if !seen[g] {
			unresolved[g] = true
		}
	}
	for g := range holds {
		if !seen[g] {
			unresolved[g] = true
		}
	}
	out.UnverifiedAiring = len(unresolved)
	if identity.overflow || out.UnverifiedAiring > 0 || out.UnmatchedHeld > 0 || whole {
		out.State = "partial"
	}
	return out, nil
}
func readKnownScope(ctx context.Context, tx *sql.Tx, subID string) (map[Gap]bool, map[Gap]bool, bool, error) {
	known, holds := map[Gap]bool{}, map[Gap]bool{}
	whole := false
	// Mirror native and original active-instance historical projection. Keep
	// hold=0 historical coordinates in completeness even though they do not
	// participate in anti-duplicate protection.
	rows, err := tx.QueryContext(ctx, `WITH known AS (
 SELECT work_id,season_number,episode_number FROM media_episode
 UNION SELECT h.work_id,h.season_number,h.episode_number
 FROM migration_episode_evidence h JOIN subscription s ON s.id=h.subscription_id AND s.work_id=h.work_id
 AND am_creation_utc(h.subscription_created)=am_creation_utc(s.created_at) WHERE s.id=? AND s.status='active'
 )
 SELECT e.season_number,e.episode_number FROM subscription s JOIN known e ON s.work_id=e.work_id
 WHERE s.id=? AND `+pipeline.MatchesScopeSQL, subID, subID)
	if err != nil {
		return nil, nil, false, err
	}
	for rows.Next() {
		var g Gap
		if err = rows.Scan(&g.Season, &g.Episode); err != nil {
			rows.Close()
			return nil, nil, false, err
		}
		known[g] = true
	}
	err = rows.Err()
	rows.Close()
	if err != nil {
		return nil, nil, false, err
	}
	// Use the same closure as the acquisition guard, including snapshots and
	// mapped holds from old deleted/archived subscriptions. (0,0) protects an
	// entire work with unknown coordinates; do not count it as a single episode.
	rows, err = tx.QueryContext(ctx, `SELECT e.season_number,e.episode_number FROM subscription s
 JOIN historical_episode_protection e ON e.work_id=s.work_id
 WHERE s.id=? AND (e.season_number=0 OR (`+pipeline.MatchesScopeSQL+`))`, subID)
	if err != nil {
		return nil, nil, false, err
	}
	defer rows.Close()
	for rows.Next() {
		var g Gap
		if err = rows.Scan(&g.Season, &g.Episode); err != nil {
			return nil, nil, false, err
		}
		if g.Season == 0 {
			whole = true
		} else {
			holds[g] = true
		}
	}
	return known, holds, whole, rows.Err()
}
