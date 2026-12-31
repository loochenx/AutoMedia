package airing

import (
	"context"
	"encoding/json"
	"fmt"
	"path/filepath"
	"testing"
	"time"

	"automedia/internal/adapter/tmdb"
	"automedia/internal/storage/db"
)

// Exact synthetic provider only. It has no HTTP client, provider account, or
// access to media resources.
type identityProvider struct{ first, second []tmdb.AiringEpisode }

func (p *identityProvider) AiringManifest(_ context.Context, id int) (tmdb.TVDetails, error) {
	return tmdb.TVDetails{ID: id, Seasons: []tmdb.SeasonSummary{
		{ID: 81, SeasonNumber: 1, EpisodeCount: len(p.first)},
		{ID: 82, SeasonNumber: 2, EpisodeCount: len(p.second)},
	}}, nil
}
func (p *identityProvider) SeasonAiring(_ context.Context, id, s, sid int) ([]tmdb.AiringEpisode, error) {
	if id != 74 || sid != 80+s {
		return nil, tmdb.ErrInvalidResponse
	}
	switch s {
	case 1:
		return p.first, nil
	case 2:
		return p.second, nil
	}
	return nil, tmdb.ErrInvalidResponse
}
func identityFixture(t *testing.T) (*Observer, *db.DualStore, *identityProvider, *time.Time) {
	o, d, f, now := build(t)
	for i := range f.season {
		f.season[i].Date = "2026-12-31"
	}
	p := &identityProvider{first: []tmdb.AiringEpisode{{ID: 80, Show: 74, Season: 1, Number: 1, Date: "2026-12-31"}}, second: f.season}
	o.provider = p
	return o, d, p, now
}
func reopenIdentity(t *testing.T, o *Observer, d *db.DualStore) *db.DualStore {
	t.Helper()
	var index int
	var name, path string
	if err := d.Core.ReadDB().QueryRow("PRAGMA database_list").Scan(&index, &name, &path); err != nil {
		t.Fatal(err)
	}
	if err := d.Close(context.Background()); err != nil {
		t.Fatal(err)
	}
	fresh, err := db.OpenDualStore(context.Background(), filepath.Dir(path))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = fresh.Close(context.Background()) })
	o.store = fresh.Core
	return fresh
}
func assertNotCandidates(t *testing.T, v View, coords ...Gap) {
	t.Helper()
	for _, got := range v.Unregistered {
		for _, forbidden := range coords {
			if got == forbidden {
				t.Fatalf("promoted disputed identity %+v", forbidden)
			}
		}
	}
}
func checkEvidence(t *testing.T, d *db.DualStore, season, number int, want observedEpisode) {
	t.Helper()
	var payload string
	if err := d.Core.ReadDB().QueryRow("SELECT payload FROM airing_observation WHERE work_id='tv:74' AND season=?", season).Scan(&payload); err != nil {
		t.Fatal(err)
	}
	var rows []observedEpisode
	if err := json.Unmarshal([]byte(payload), &rows); err != nil {
		t.Fatal(err)
	}
	for _, v := range rows {
		if v.Number == number {
			if v.ID != want.ID || v.Untrusted != want.Untrusted || v.Disputed != want.Disputed || v.ReportedID != want.ReportedID {
				t.Fatalf("evidence %+v, want %+v", v, want)
			}
			return
		}
	}
	t.Fatal("missing evidence", season, number)
}
func TestMovedIdentityAcrossGrowthAndRepeatedResponsesSurvivesDBRestart(t *testing.T) {
	for _, retract := range []bool{false, true} {
		t.Run(fmt.Sprintf("retract_%t", retract), func(t *testing.T) {
			o, d, p, now := identityFixture(t)
			initSeason(t, o, now)
			p.second[3].ID = 9999
			p.second = append(p.second, tmdb.AiringEpisode{ID: 104, Show: 74, Season: 2, Number: 37, Date: "2026-12-31"})
			for i := range 4 {
				*now = now.Add(25 * time.Hour)
				tick(t, o, true)
				*now = now.Add(15 * time.Minute)
				tick(t, o, true)
				v := result(t, o, "sub")
				if v.State != "partial" || v.UnverifiedAiring != 2 || v.Aired != 35 {
					t.Fatalf("round %d, %+v", i, v)
				}
				assertNotCandidates(t, v, Gap{2, 4}, Gap{2, 37})
				checkEvidence(t, d, 2, 4, observedEpisode{AiringEpisode: tmdb.AiringEpisode{ID: 104}, Disputed: true, ReportedID: 9999})
				checkEvidence(t, d, 2, 37, observedEpisode{AiringEpisode: tmdb.AiringEpisode{ID: 104}, Disputed: true, Untrusted: true})
				if i == 1 {
					d = reopenIdentity(t, o, d)
				}
			}
			// Only an exact original mapping and coherent replacement may recover.
			p.second[3].ID = 104
			if retract {
				p.second = p.second[:36]
			} else {
				p.second[36].ID = 1077
			}
			*now = now.Add(25 * time.Hour)
			tick(t, o, true)
			*now = now.Add(15 * time.Minute)
			tick(t, o, true)
			v := result(t, o, "sub")
			if v.State != "complete" || v.Aired != len(p.second) || v.UnverifiedAiring != 0 || len(v.Unregistered) != len(p.second)-1 {
				t.Fatal(v)
			}
			checkEvidence(t, d, 2, 4, observedEpisode{AiringEpisode: tmdb.AiringEpisode{ID: 104}})
			if !retract {
				checkEvidence(t, d, 2, 37, observedEpisode{AiringEpisode: tmdb.AiringEpisode{ID: 1077}})
			}
		})
	}
}
func TestCrossSeasonDuplicateEitherArrivalOrderAndInactiveCache(t *testing.T) {
	for _, first := range []int{1, 2} {
		t.Run(fmt.Sprint(first), func(t *testing.T) {
			o, d, p, now := identityFixture(t)
			if first == 1 {
				write(t, d, "UPDATE subscription SET season_number=1 WHERE work_id='tv:74'")
				p.first[0].ID = 104
			}
			initSeason(t, o, now)
			write(t, d, "UPDATE subscription SET status='archived' WHERE id='dup'")
			// Whichever season was first established stays trusted. The other season's
			// identical episode ID is a new claim, not canonical proof.
			if first == 2 {
				p.first[0].ID = 104
			}
			write(t, d, "UPDATE subscription SET season_number=NULL WHERE id='sub'")
			*now = now.Add(15 * time.Minute)
			tick(t, o, true)
			check := func() {
				v := result(t, o, "sub")
				if v.State != "partial" || v.UnverifiedAiring != 2 || v.Aired != 35 {
					t.Fatal(v)
				}
				assertNotCandidates(t, v, Gap{1, 1}, Gap{2, 4})
			}
			check()
			d = reopenIdentity(t, o, d)
			check()
			// Conflicting cache cannot be bypassed by subscribing to only one season.
			write(t, d, "UPDATE subscription SET season_number=1 WHERE id='sub'")
			v := result(t, o, "sub")
			if v.State != "partial" || v.UnverifiedAiring != 1 || len(v.Unregistered) != 0 {
				t.Fatal(v)
			}
			write(t, d, "UPDATE subscription SET season_number=2 WHERE id='sub'")
			v = result(t, o, "sub")
			if v.State != "partial" || v.UnverifiedAiring != 1 {
				t.Fatal(v)
			}
			assertNotCandidates(t, v, Gap{2, 4})
			*now = now.Add(50 * time.Hour)
			// Make historical season 1 stale and even failed; identity protection
			// remains durable, but its stale dates cannot supply an active candidate.
			write(t, d, "UPDATE airing_observation SET outcome='failed' WHERE work_id='tv:74' AND season=1")
			tick(t, o, true)
			*now = now.Add(15 * time.Minute)
			tick(t, o, true)
			v = result(t, o, "sub")
			if v.State != "partial" || v.UnverifiedAiring != 1 {
				t.Fatal(v)
			}
			assertNotCandidates(t, v, Gap{1, 1}, Gap{2, 4})
			// Provider restores the coherent original identity and a distinct identity
			// for the new slot; no repeated contradictory payload ever resolved it.
			if first == 1 {
				p.second[3].ID = 204
			} else {
				p.first[0].ID = 80
			}
			write(t, d, "UPDATE subscription SET season_number=NULL WHERE id='sub'")
			*now = now.Add(25 * time.Hour)
			for range 3 {
				tick(t, o, true)
				*now = now.Add(15 * time.Minute)
			}
			v = result(t, o, "sub")
			if v.State != "complete" || v.UnverifiedAiring != 0 || v.Aired != 37 || len(v.Unregistered) != 36 {
				t.Fatal(v)
			}
			var n int
			if e := d.Runtime.ReadDB().QueryRow("select count(*) from acquisition_order").Scan(&n); e != nil || n != 0 {
				t.Fatal(n, e)
			}
		})
	}
}
func TestDisputedReportedIDAlsoProtectsDifferentSeason(t *testing.T) {
	o, d, p, now := identityFixture(t)
	initSeason(t, o, now)
	// Old S2E4's trusted ID remains 104, its latest conflicting reported ID
	// is 9999. A new S1E1 reporting 9999 must not become a candidate either.
	p.second[3].ID = 9999
	*now = now.Add(25 * time.Hour)
	tick(t, o, true)
	*now = now.Add(15 * time.Minute)
	tick(t, o, true)
	p.first[0].ID = 9999
	write(t, d, "UPDATE subscription SET season_number=NULL WHERE id='sub'")
	*now = now.Add(15 * time.Minute)
	tick(t, o, true)
	v := result(t, o, "sub")
	if v.State != "partial" || v.UnverifiedAiring != 2 {
		t.Fatal(v)
	}
	assertNotCandidates(t, v, Gap{1, 1}, Gap{2, 4})
	checkEvidence(t, d, 1, 1, observedEpisode{AiringEpisode: tmdb.AiringEpisode{ID: 9999}, Untrusted: true, Disputed: true})
}

func TestTrustedCoordinateCannotBeDroppedToClearCollision(t *testing.T) {
	o, d, p, now := identityFixture(t)
	initSeason(t, o, now)
	p.second = append(p.second[:3:3], p.second[4:]...)
	*now = now.Add(25 * time.Hour)
	tick(t, o, true)
	*now = now.Add(15 * time.Minute)
	tick(t, o, true)
	v := result(t, o, "sub")
	if v.State != "unknown" || len(v.Unregistered) != 0 {
		t.Fatal(v)
	}
	checkEvidence(t, d, 2, 4, observedEpisode{AiringEpisode: tmdb.AiringEpisode{ID: 104}})
}
