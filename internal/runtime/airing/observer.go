// Package airing stores observations outside the acquisition catalog by design.
package airing

import (
	"automedia/internal/adapter/tmdb"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/storage/db"
	"context"
	"crypto/rand"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"time"
)

const freshness = 48 * time.Hour
const cadence = 24 * time.Hour
const pacing = 10 * time.Minute

type Provider interface {
	AiringManifest(context.Context, int) (tmdb.TVDetails, error)
	SeasonAiring(context.Context, int, int, int) ([]tmdb.AiringEpisode, error)
}
type Observer struct {
	store    *db.SingleWriterPool
	provider Provider
	now      func() time.Time
}

func New(store *db.SingleWriterPool, p Provider) *Observer {
	return &Observer{store: store, provider: p, now: time.Now}
}

type seasonRef struct {
	Number int `json:"n"`
	ID     int `json:"id"`
	Count  int `json:"count"`
}
type target struct {
	work                                  string
	id, season, seasonID, count, failures int
	token, old                            string
}

// Whole-series excludes specials. Refuse ambiguous primary/alias collisions;
// alias numbering is not an authoritative source for the primary series.
const active = `SELECT DISTINCT w.id work,w.primary_tmdb_id tid,s.season_number scope FROM subscription s
 JOIN media_work w ON w.id=s.work_id WHERE s.status='active' AND w.media_type='tv'
 AND w.primary_tmdb_id>0 AND w.id='tv:'||w.primary_tmdb_id AND json_valid(s.quality_policy_json)
 AND NOT EXISTS(SELECT 1 FROM work_external_anchor x WHERE x.provider='tmdb_alias' AND x.state='active'
 AND trim(x.external_id)<>'' AND trim(x.external_id) NOT GLOB '*[^0-9]*'
 AND CAST(x.external_id AS INTEGER)=w.primary_tmdb_id AND x.primary_work_id<>w.id)`
const targets = `WITH active AS (` + active + `), targets AS (
 SELECT DISTINCT work,tid,-1 sn,0 sid,0 cnt FROM active
 UNION SELECT DISTINCT a.work,a.tid,j.value->>'n',j.value->>'id',j.value->>'count'
 FROM active a JOIN airing_observation d ON d.work_id=a.work AND d.tmdb_id=a.tid AND d.season=-1 AND d.outcome='complete' AND d.observed>=?
 JOIN json_each(d.payload) j WHERE a.scope=j.value->>'n' OR (a.scope IS NULL AND j.value->>'n'>0)
 ) `

func (o *Observer) claim(ctx context.Context) (*target, error) {
	now := o.now()
	var out *target
	err := o.store.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		var t target
		e := tx.QueryRowContext(c, targets+`SELECT t.work,t.tid,t.sn,t.sid,t.cnt,coalesce(o.failures,0),coalesce(o.payload,'[]')
 FROM targets t LEFT JOIN airing_observation o ON o.work_id=t.work AND o.season=t.sn
 WHERE coalesce(o.due,0)<=? AND coalesce(o.leased_until,0)<=?
 AND NOT EXISTS(SELECT 1 FROM app_config WHERE section='airing_pacing' AND (key='challenge_stop' OR (key='paused_until' AND CAST(value_json AS INTEGER)>?)))
 AND NOT EXISTS(SELECT 1 FROM airing_observation WHERE leased_until>? OR attempted>? OR outcome='challenge' OR (outcome IN ('rate_limited','auth','endpoint_cooldown') AND due>?))
 ORDER BY coalesce(o.due,0),coalesce((SELECT max(a.attempted) FROM airing_observation a WHERE a.work_id=t.work),0),t.work,t.sn LIMIT 1`, now.Add(-freshness).Unix(), now.Unix(), now.Unix(), now.Unix(), now.Unix(), now.Add(-pacing).Unix(), now.Unix()).Scan(&t.work, &t.id, &t.season, &t.seasonID, &t.count, &t.failures, &t.old)
		if errors.Is(e, sql.ErrNoRows) {
			return nil
		}
		if e != nil {
			return e
		}
		var b [16]byte
		if _, e = rand.Read(b[:]); e != nil {
			return e
		}
		t.token = hex.EncodeToString(b[:])
		_, e = tx.ExecContext(c, `INSERT INTO airing_observation(work_id,season,tmdb_id,attempted,leased_until,token) VALUES(?,?,?,?,?,?)
 ON CONFLICT(work_id,season) DO UPDATE SET attempted=excluded.attempted,leased_until=excluded.leased_until,token=excluded.token`, t.work, t.season, t.id, now.Unix(), now.Add(2*time.Minute).Unix(), t.token)
		if e == nil {
			out = &t
		}
		return e
	})
	return out, err
}
func (o *Observer) Plan(ctx context.Context) (*jobcenter.Job, error) {
	t, err := o.claim(ctx)
	if err != nil || t == nil {
		return nil, err
	}
	return &jobcenter.Job{ID: "air_" + t.token, Kind: "airing_observe", Lane: jobcenter.LaneUnattended, Run: func(c context.Context) error { return o.run(c, t) }}, nil
}
func (o *Observer) stillDue(ctx context.Context, q interface {
	QueryRowContext(context.Context, string, ...any) *sql.Row
}, t *target, now time.Time) (bool, error) {
	var yes bool
	e := q.QueryRowContext(ctx, targets+`SELECT EXISTS(SELECT 1 FROM targets d JOIN airing_observation a ON a.work_id=d.work AND a.season=d.sn AND a.tmdb_id=d.tid
 WHERE d.work=? AND d.tid=? AND d.sn=? AND d.sid=? AND d.cnt=? AND a.token=? AND a.leased_until>?)`, now.Add(-freshness).Unix(), t.work, t.id, t.season, t.seasonID, t.count, t.token, now.Unix()).Scan(&yes)
	return yes, e
}
func (o *Observer) run(ctx context.Context, t *target) error {
	c, cancel := context.WithTimeout(ctx, 25*time.Second)
	defer cancel()
	ok, e := o.stillDue(c, o.store.ReadDB(), t, o.now())
	if e != nil || !ok {
		return e
	}
	var payload []byte
	state := "complete"
	if t.season == -1 {
		var d tmdb.TVDetails
		d, e = o.provider.AiringManifest(c, t.id)
		if e == nil {
			payload, e = manifest(d, t.id, t.old)
		}
	} else {
		var eps []tmdb.AiringEpisode
		eps, e = o.provider.SeasonAiring(c, t.id, t.season, t.seasonID)
		if e == nil {
			payload, state, e = observations(eps, t, o.now())
		}
	}
	now := o.now()
	next := now.Add(cadence)
	failures := 0
	if e != nil {
		failures = t.failures + 1
		state = "failed"
		next = now.Add(time.Hour << min(failures-1, 5))
		var endpoint *tmdb.EndpointCooldownError
		var httpStatus *tmdb.HTTPStatusError
		switch {
		case errors.Is(e, tmdb.ErrChallenge):
			state = "challenge"
			// The persisted stop, not a countdown or account rotation, is decisive.
			next = now.Add(cadence)
		case errors.As(e, &endpoint):
			state = "endpoint_cooldown"
			next = maxTime(now.Add(cadence), endpoint.Until)
		case errors.As(e, &httpStatus) && httpStatus.Code == 405:
			state = "endpoint_cooldown"
			next = now.Add(cadence)
		case errors.Is(e, tmdb.ErrRateLimited):
			state = "rate_limited"
			next = now.Add(24 * time.Hour)
			var limited *tmdb.RateLimitError
			if errors.As(e, &limited) && limited.Until.After(next) {
				next = limited.Until
			}
		case errors.Is(e, tmdb.ErrAuthRejected):
			state = "auth"
			next = now.Add(24 * time.Hour)
		case errors.Is(e, tmdb.ErrInvalidResponse):
			state = "conflict"
			next = now.Add(cadence)
		}
	}
	// Close out on the worker's parent context even when the HTTP deadline elapsed.
	return o.store.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		if state == "challenge" {
			if _, er := tx.ExecContext(c, `INSERT INTO app_config(section,key,value_json,updated_at) VALUES('airing_pacing','challenge_stop','true',?) ON CONFLICT(section,key) DO NOTHING`, now.UTC().Format(time.RFC3339)); er != nil {
				return er
			}
		}
		if state == "rate_limited" || state == "auth" || state == "endpoint_cooldown" {
			_, er := tx.ExecContext(c, `INSERT INTO app_config(section,key,value_json,updated_at) VALUES('airing_pacing','paused_until',cast(? as text),?) ON CONFLICT(section,key) DO UPDATE SET value_json=cast(max(cast(value_json AS integer),cast(excluded.value_json AS integer)) AS text),updated_at=excluded.updated_at`, next.Unix(), now.UTC().Format(time.RFC3339))
			if er != nil {
				return er
			}
		}
		ok, err := o.stillDue(c, tx, t, now)
		if err != nil || !ok {
			return err
		}
		if e == nil {
			_, err = tx.ExecContext(c, `UPDATE airing_observation SET payload=?,observed=? WHERE work_id=? AND season=? AND token=?`, string(payload), now.Unix(), t.work, t.season, t.token)
			if err != nil {
				return err
			}
		}
		_, err = tx.ExecContext(c, `UPDATE airing_observation SET outcome=?,due=?,failures=?,token='',leased_until=0 WHERE work_id=? AND season=? AND token=?`, state, next.Unix(), failures, t.work, t.season, t.token)
		return err
	})
}
func manifest(d tmdb.TVDetails, id int, old string) ([]byte, error) {
	if d.ID != id || len(d.Seasons) == 0 || len(d.Seasons) > 256 {
		return nil, tmdb.ErrInvalidResponse
	}
	refs := make([]seasonRef, 0, len(d.Seasons))
	nums, ids := map[int]seasonRef{}, map[int]bool{}
	for _, s := range d.Seasons {
		_, dup := nums[s.SeasonNumber]
		if s.ID <= 0 || s.SeasonNumber < 0 || s.EpisodeCount < 0 || s.EpisodeCount > 4096 || dup || ids[s.ID] {
			return nil, tmdb.ErrInvalidResponse
		}
		v := seasonRef{s.SeasonNumber, s.ID, s.EpisodeCount}
		refs = append(refs, v)
		nums[v.Number] = v
		ids[v.ID] = true
	}
	var previous []seasonRef
	if err := json.Unmarshal([]byte(old), &previous); err != nil {
		return nil, err
	}
	for _, p := range previous {
		n, ok := nums[p.Number]
		if !ok || p.ID != n.ID || p.Count > n.Count {
			return nil, tmdb.ErrInvalidResponse
		}
	}
	return json.Marshal(refs)
}
func validDate(d string) bool {
	t, e := time.Parse(time.DateOnly, d)
	return e == nil && t.Year() > 0 && t.Format(time.DateOnly) == d
}
func maxTime(a, b time.Time) time.Time {
	if b.After(a) {
		return b
	}
	return a
}
func airingDay(now time.Time) string { return now.UTC().Add(8 * time.Hour).Format(time.DateOnly) }

// The stored evidence retains the last non-contradictory identity/date and a
// dispute bit. A disputed row never supplies an aired coordinate. When the
// provider later agrees with the preserved evidence, that bit may clear.
type observedEpisode struct {
	tmdb.AiringEpisode
	Disputed bool `json:"disputed,omitempty"`
}

func observations(eps []tmdb.AiringEpisode, t *target, now time.Time) ([]byte, string, error) {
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
	previousIDs := map[int]int{}
	for _, v := range prev {
		if _, ok := byNum[v.Number]; !ok {
			return nil, "", tmdb.ErrInvalidResponse
		}
		previous[v.Number] = v
		previousIDs[v.ID] = v.Number
	}
	today := airingDay(now)
	state := "complete"
	out := make([]observedEpisode, 0, len(eps))
	for _, ep := range eps {
		old, ok := previous[ep.Number]
		v := observedEpisode{AiringEpisode: ep}
		malformed := ep.Date != "" && !validDate(ep.Date)
		moved := previousIDs[ep.ID] != 0 && previousIDs[ep.ID] != ep.Number
		// Only a date still in the future can be safely rescheduled. Contradicting
		// past/today, removing a verified date, or changing IDs remains disputed.
		dateConflict := ok && old.Date != "" && old.Date != ep.Date &&
			!(validDate(old.Date) && old.Date > today && validDate(ep.Date) && ep.Date > today)
		if malformed || moved || ok && (old.ID != ep.ID || dateConflict) {
			if ok {
				v = old
			} else {
				v.Date = ""
			}
			v.Disputed = true
		}
		if v.Disputed || v.Date == "" {
			state = "partial"
		}
		out = append(out, v)
	}
	b, err := json.Marshal(out)
	return b, state, err
}
