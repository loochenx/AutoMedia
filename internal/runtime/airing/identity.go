package airing

import (
	"context"
	"database/sql"
	"encoding/json"
	"time"

	"automedia/internal/adapter/tmdb"
)

// Trusted episode identity is independent of disputed upstream declarations.
// Never promote a rejected ID by repeating it, rotating other rejected IDs,
// or allowing a different season to claim it while its conflict is unresolved.
const maxRejectedIDs = 16

type observedEpisode struct {
	tmdb.AiringEpisode
	Untrusted      bool  `json:"untrusted,omitempty"`
	Disputed       bool  `json:"disputed,omitempty"`
	ReportedID     int   `json:"reported_id,omitempty"`
	RejectedIDs    []int `json:"rejected_ids,omitempty"`
	ClaimsOverflow bool  `json:"claims_overflow,omitempty"`
}

func (v observedEpisode) unresolved() bool {
	return v.Untrusted || v.ReportedID > 0 || len(v.RejectedIDs) > 0 || v.ClaimsOverflow
}
func (v *observedEpisode) reject(id int) {
	if id <= 0 {
		return
	}
	for _, old := range v.RejectedIDs {
		if old == id {
			return
		}
	}
	if len(v.RejectedIDs) >= maxRejectedIDs {
		// No eviction. Overflow is a durable WORK-level halt; unknown identities
		// outside the bounded evidence cannot be advertised as new candidates.
		v.ClaimsOverflow = true
		return
	}
	v.RejectedIDs = append(v.RejectedIDs, id)
}

type identityIndex struct {
	claims   map[int]map[Gap]bool
	overflow bool
}

func (i *identityIndex) add(id int, g Gap) {
	if id <= 0 {
		return
	}
	if i.claims[id] == nil {
		i.claims[id] = map[Gap]bool{}
	}
	i.claims[id][g] = true
}
func (i *identityIndex) addEvidence(v observedEpisode, g Gap) {
	i.add(v.ID, g)
	i.add(v.ReportedID, g)
	if v.ClaimsOverflow || len(v.RejectedIDs) > maxRejectedIDs {
		i.overflow = true
	}
	for _, id := range v.RejectedIDs[:min(len(v.RejectedIDs), maxRejectedIDs)] {
		i.add(id, g)
	}
}
func (i *identityIndex) collides(id int, g Gap) bool {
	for other := range i.claims[id] {
		if other != g {
			return true
		}
	}
	return false
}
func (i *identityIndex) disputes() map[Gap]bool {
	result := map[Gap]bool{}
	for _, group := range i.claims {
		if len(group) > 1 {
			for g := range group {
				result[g] = true
			}
		}
	}
	return result
}

// Include all stored seasons of this canonical work. A subscription changing
// scope, stale dates, or a failed fetch does not erase prior identity evidence.
// -2 excludes none; preparing a replacement excludes that season's payload,
// which is instead reconciled from its trusted preimage and complete response.
func readIdentityIndex(ctx context.Context, q interface {
	QueryContext(context.Context, string, ...any) (*sql.Rows, error)
}, work string, exclude int) (*identityIndex, error) {
	index := &identityIndex{claims: map[int]map[Gap]bool{}}
	rows, err := q.QueryContext(ctx, `SELECT a.season,j.value FROM airing_observation a JOIN json_each(a.payload) j WHERE a.work_id=? AND a.season>=0 AND a.season<>?`, work, exclude)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	for rows.Next() {
		var g Gap
		var raw string
		var v observedEpisode
		if err = rows.Scan(&g.Season, &raw); err != nil {
			return nil, err
		}
		if err = json.Unmarshal([]byte(raw), &v); err != nil || v.Number <= 0 || v.ID <= 0 || v.Season != g.Season {
			return nil, tmdb.ErrInvalidResponse
		}
		g.Episode = v.Number
		index.addEvidence(v, g)
	}
	return index, rows.Err()
}
func dateContradiction(old observedEpisode, ep tmdb.AiringEpisode, today string) bool {
	return ep.Date != "" && !validDate(ep.Date) || (!old.Untrusted && old.Date != "" && old.Date != ep.Date &&
		!(validDate(old.Date) && old.Date > today && validDate(ep.Date) && ep.Date > today))
}
func observations(eps []tmdb.AiringEpisode, t *target, now time.Time, index *identityIndex) ([]byte, string, error) {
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
		index.add(ep.ID, Gap{t.season, ep.Number})
	}
	var prev []observedEpisode
	if err := json.Unmarshal([]byte(t.old), &prev); err != nil {
		return nil, "", err
	}
	previous := map[int]observedEpisode{}
	for _, v := range prev {
		if !v.Untrusted {
			if _, ok := byNum[v.Number]; !ok {
				return nil, "", tmdb.ErrInvalidResponse
			}
			index.add(v.ID, Gap{t.season, v.Number})
		}
		previous[v.Number] = v
	}
	today := airingDay(now)
	// An unresolved coordinate's old rejected claims remain part of the index.
	// Monotone closure: retaining one claim may prevent another coordinate from
	// recovering in this response. Fully coherent restorations need not wait a
	// second round; a contrary or incomplete response cannot clear evidence.
	retained := map[int]bool{}
	for {
		changed := false
		for _, ep := range eps {
			old, ok := previous[ep.Number]
			if !ok || !old.unresolved() || retained[ep.Number] {
				continue
			}
			g := Gap{t.season, ep.Number}
			if (!old.Untrusted && old.ID != ep.ID) || !validDate(ep.Date) || dateContradiction(old, ep, today) || index.collides(ep.ID, g) {
				retained[ep.Number] = true
				index.addEvidence(old, g)
				changed = true
			}
		}
		if !changed {
			break
		}
	}
	out := make([]observedEpisode, 0, len(eps))
	// First compute each coordinate's local evidence, then apply the global
	// overflow barrier to new identities independently of response ordering.
	for _, ep := range eps {
		old, hasOld := previous[ep.Number]
		trusted := hasOld && !old.Untrusted
		g := Gap{t.season, ep.Number}
		v := observedEpisode{AiringEpisode: ep}
		collision := index.collides(ep.ID, g)
		switch {
		case trusted && (old.ID != ep.ID || dateContradiction(old, ep, today) || retained[ep.Number]):
			v = old
			v.Disputed = true
			// Recoverable legacy payloads may contain a latest rejected ID but no set.
			v.reject(old.ReportedID)
			if old.ID != ep.ID {
				v.ReportedID = ep.ID
				v.reject(ep.ID)
			}
		case !trusted && (collision || retained[ep.Number]):
			v = untrustedClaim(ep, old, hasOld, collision)
		case ep.Date != "" && !validDate(ep.Date):
			v.Date = ""
			v.Disputed = true
		}
		if v.ClaimsOverflow {
			index.overflow = true
		}
		out = append(out, v)
	}
	state := "complete"
	for n, v := range out {
		old, hasOld := previous[v.Number]
		trusted := hasOld && !old.Untrusted
		if index.overflow && !trusted && !v.Untrusted {
			// Do not establish fresh canonical identities when any season has
			// exceeded its bounded claim set. A later coherent response can recover.
			// This slot's own prior ambiguity was resolved (otherwise it
			// would already be untrusted above). Retract that former claim,
			// but keep the new ID untrusted under another slot's overflow.
			// Retaining the obsolete claim here would deadlock genuine recovery.
			v = untrustedClaim(eps[n], observedEpisode{}, false, false)
			out[n] = v
		}
		if index.overflow || v.Disputed || v.Date == "" {
			state = "partial"
		}
	}
	b, err := json.Marshal(out)
	return b, state, err
}
func untrustedClaim(ep tmdb.AiringEpisode, old observedEpisode, hasOld, collision bool) observedEpisode {
	v := observedEpisode{AiringEpisode: ep, Untrusted: true, Disputed: true}
	v.Date = ""
	if hasOld {
		v.RejectedIDs = append([]int(nil), old.RejectedIDs...)
		v.ClaimsOverflow = old.ClaimsOverflow
		v.reject(old.ReportedID)
		v.reject(old.ID)
	}
	if collision {
		v.reject(ep.ID)
	}
	return v
}
