package airing

import (
	"context"
	"database/sql"
	"encoding/json"
	"time"

	"automedia/internal/adapter/tmdb"
)

// Trusted episode identity is independent of the last (possibly conflicting)
// upstream declaration. An untrusted coordinate has never established an
// identity: persistence of its reported ID is NOT evidence that ID belongs to
// it. A trusted coordinate keeps its original ID even if the provider later
// reports a different one, and that conflicting report is stored separately.
type observedEpisode struct {
	tmdb.AiringEpisode
	Untrusted  bool `json:"untrusted,omitempty"`
	Disputed   bool `json:"disputed,omitempty"`
	ReportedID int  `json:"reported_id,omitempty"`
}

type identityIndex map[int]map[Gap]bool

func (i identityIndex) add(id int, g Gap) {
	if id <= 0 {
		return
	}
	if i[id] == nil {
		i[id] = map[Gap]bool{}
	}
	i[id][g] = true
}
func (i identityIndex) collides(id int, g Gap) bool {
	for other := range i[id] {
		if other != g {
			return true
		}
	}
	return false
}
func (i identityIndex) disputes() map[Gap]bool {
	result := map[Gap]bool{}
	for _, group := range i {
		if len(group) > 1 {
			for g := range group {
				result[g] = true
			}
		}
	}
	return result
}

// Include trusted coordinates AND the most recent conflicting/untrusted
// declaration for every stored season of this canonical work. A subscription
// changing scope or a stale/failed season does not erase earlier evidence.
// -2 excludes no season; the fetched season is excluded when preparing its
// replacement (we use its trusted preimage + new payload instead).
func readIdentityIndex(ctx context.Context, q interface {
	QueryContext(context.Context, string, ...any) (*sql.Rows, error)
}, work string, exclude int) (identityIndex, error) {
	index := identityIndex{}
	rows, err := q.QueryContext(ctx, `SELECT a.season,j.value->>'episode_number',j.value->>'id',coalesce(j.value->>'reported_id',0)
 FROM airing_observation a JOIN json_each(a.payload) j WHERE a.work_id=? AND a.season>=0 AND a.season<>?`, work, exclude)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	for rows.Next() {
		var g Gap
		var id, reported int
		if err = rows.Scan(&g.Season, &g.Episode, &id, &reported); err != nil {
			return nil, err
		}
		if g.Episode <= 0 || id <= 0 {
			return nil, tmdb.ErrInvalidResponse
		}
		index.add(id, g)
		index.add(reported, g)
	}
	return index, rows.Err()
}

func observations(eps []tmdb.AiringEpisode, t *target, now time.Time, index identityIndex) ([]byte, string, error) {
	if len(eps) != t.count || len(eps) == 0 {
		return nil, "", tmdb.ErrInvalidResponse
	}
	byNum := map[int]tmdb.AiringEpisode{}
	byID := map[int]bool{}
	for _, ep := range eps {
		if ep.ID < 1 || ep.Show != t.id || ep.Season != t.season || ep.Number < 1 || byNum[ep.Number].ID != 0 || byID[ep.ID] {
			return nil, "", tmdb.ErrInvalidResponse
		}
		byNum[ep.Number], byID[ep.ID] = ep, true
	}
	var prev []observedEpisode
	if err := json.Unmarshal([]byte(t.old), &prev); err != nil {
		return nil, "", err
	}
	previous := map[int]observedEpisode{}
	for _, v := range prev {
		if v.Untrusted {
			// No trusted coordinate to preserve here. A complete, coherent new season
			// may retract the newly disputed item or give it a distinct identity.
			continue
		}
		if _, ok := byNum[v.Number]; !ok {
			return nil, "", tmdb.ErrInvalidResponse
		}
		previous[v.Number] = v
		index.add(v.ID, Gap{t.season, v.Number})
	}
	today := airingDay(now)
	state := "complete"
	out := make([]observedEpisode, 0, len(eps))
	for _, ep := range eps {
		old, hasTrusted := previous[ep.Number]
		v := observedEpisode{AiringEpisode: ep}
		g := Gap{t.season, ep.Number}
		malformed := ep.Date != "" && !validDate(ep.Date)
		collision := index.collides(ep.ID, g)
		// Only a date still in the future can be safely rescheduled. A trusted
		// aired date is never overwritten by a disagreement.
		dateConflict := hasTrusted && old.Date != "" && old.Date != ep.Date &&
			!(validDate(old.Date) && old.Date > today && validDate(ep.Date) && ep.Date > today)
		switch {
		case hasTrusted && (old.ID != ep.ID || malformed || dateConflict):
			v = old
			v.Disputed = true
			v.ReportedID = 0
			if old.ID != ep.ID {
				v.ReportedID = ep.ID
			}
		case !hasTrusted && collision:
			// The ID at this new coordinate is only a claim. Repetition must never
			// poison the trusted index or turn it into an accepted coordinate.
			v.Untrusted = true
			v.Disputed = true
			v.Date = ""
		case malformed:
			// Identity may be valid despite missing or invalid date.
			v.Date = ""
			v.Disputed = true
		}
		// If an existing trusted coordinate is claimed by another season, the
		// read-side all-season index suppresses both. Do not invent an identity
		// change or erase the prior trusted mapping just to resolve the conflict.
		if v.Disputed || v.Date == "" {
			state = "partial"
		}
		out = append(out, v)
	}
	b, err := json.Marshal(out)
	return b, state, err
}
