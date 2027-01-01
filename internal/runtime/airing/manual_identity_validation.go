package airing

import (
	"context"
	"database/sql"
	"encoding/json"
	"time"

	"automedia/internal/adapter/tmdb"
)

// ValidateManualIdentitySnapshot protects explicit metadata-only refreshes with
// the same retained episode ID claims as the scheduled observer, without
// changing observations, scheduling, or registration. A manual read is not
// permission to resolve a dispute or retire a previously observed episode.
func ValidateManualIdentitySnapshot(ctx context.Context, tx *sql.Tx, work string, show int, seasons map[int][]tmdb.AiringEpisode, now time.Time) error {
	index, err := readIdentityIndex(ctx, tx, work, -2)
	if err != nil {
		return err
	}
	if index.overflow {
		return tmdb.ErrInvalidResponse
	}
	byCoordinate := map[Gap]tmdb.AiringEpisode{}
	for sn, eps := range seasons {
		for _, ep := range eps {
			g := Gap{sn, ep.Number}
			if ep.ID <= 0 || ep.Show != show || ep.Season != sn || ep.Number <= 0 || byCoordinate[g].ID != 0 || index.collides(ep.ID, g) || ep.Date != "" && !validDate(ep.Date) {
				return tmdb.ErrInvalidResponse
			}
			index.add(ep.ID, g)
			byCoordinate[g] = ep
		}
	}
	rows, err := tx.QueryContext(ctx, `SELECT season,tmdb_id,payload FROM airing_observation WHERE work_id=? AND season>=0`, work)
	if err != nil {
		return err
	}
	defer rows.Close()
	for rows.Next() {
		var sn, tid int
		var raw string
		if err := rows.Scan(&sn, &tid, &raw); err != nil {
			return err
		}
		var prev []observedEpisode
		if tid != show || json.Unmarshal([]byte(raw), &prev) != nil {
			return tmdb.ErrInvalidResponse
		}
		seen := map[int]bool{}
		for _, old := range prev {
			// Include failed or stale snapshots: lack of freshness does not remove
			// original identity evidence, nor may this endpoint clear pending claims.
			ep, exists := byCoordinate[Gap{sn, old.Number}]
			if old.ID <= 0 || old.Show != show || old.Season != sn || old.Number <= 0 || seen[old.Number] || old.Disputed || old.unresolved() || !exists || ep.ID != old.ID || dateContradiction(old, ep, airingDay(now)) {
				return tmdb.ErrInvalidResponse
			}
			seen[old.Number] = true
		}
	}
	return rows.Err()
}
