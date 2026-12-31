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

func savedIdentity(t *testing.T, d *db.DualStore, season, number int) observedEpisode {
	t.Helper()
	var raw string
	if e := d.Core.ReadDB().QueryRow("select payload from airing_observation where work_id='tv:74' and season=?", season).Scan(&raw); e != nil {
		t.Fatal(e)
	}
	var eps []observedEpisode
	if e := json.Unmarshal([]byte(raw), &eps); e != nil {
		t.Fatal(e)
	}
	for _, v := range eps {
		if v.Number == number {
			return v
		}
	}
	t.Fatalf("missing stored coordinate %d/%d", season, number)
	return observedEpisode{}
}
func refreshIdentity(t *testing.T, o *Observer, now *time.Time) {
	t.Helper()
	*now = now.Add(25 * time.Hour)
	tick(t, o, true)
	*now = now.Add(15 * time.Minute)
	tick(t, o, true)
}
func TestEarlierRejectedClaimsRemainBlockedInSameAndInactiveSeason(t *testing.T) {
	o, d, p, now := identityFixture(t)
	initSeason(t, o, now)
	for _, id := range []int{9991, 9992, 9993} {
		p.second[3].ID = id
		refreshIdentity(t, o, now)
	}
	d = reopenIdentity(t, o, d)
	v := savedIdentity(t, d, 2, 4)
	if v.ID != 104 || !v.Disputed || len(v.RejectedIDs) != 3 || v.RejectedIDs[0] != 9991 || v.RejectedIDs[2] != 9993 || v.ClaimsOverflow {
		t.Fatal(v)
	}
	p.second = append(p.second, tmdb.AiringEpisode{ID: 9991, Show: 74, Season: 2, Number: 37, Date: "2026-12-31"})
	refreshIdentity(t, o, now)
	b := result(t, o, "sub")
	if b.State != "partial" || b.UnverifiedAiring != 2 {
		t.Fatal(b)
	}
	assertNotCandidates(t, b, Gap{2, 37}, Gap{2, 4})
	// The earlier rejected ID also cannot enter a different, currently active
	// season when only the failed/stale historical season remembers its source.
	write(t, d, "UPDATE subscription SET status='archived' WHERE id='dup';UPDATE subscription SET season_number=1 WHERE id='sub';UPDATE airing_observation SET outcome='failed' WHERE season=2")
	p.first[0].ID = 9992
	*now = now.Add(50 * time.Hour)
	tick(t, o, true)
	*now = now.Add(15 * time.Minute)
	tick(t, o, true)
	b = result(t, o, "sub")
	if b.State != "partial" || b.UnverifiedAiring != 1 || len(b.Unregistered) != 0 {
		t.Fatal(b)
	}
	d = reopenIdentity(t, o, d)
	// Coherent authoritative original mapping restored: all earlier rejected
	// claims may now be re-evaluated, not promoted merely by repetition.
	p.second[3].ID = 104
	write(t, d, "UPDATE subscription SET season_number=NULL WHERE id='sub'")
	for range 3 {
		*now = now.Add(25 * time.Hour)
		for range 3 {
			tick(t, o, true)
			*now = now.Add(15 * time.Minute)
		}
	}
	b = result(t, o, "sub")
	if b.State != "complete" || b.UnverifiedAiring != 0 || b.Aired != 38 || len(b.Unregistered) != 37 {
		t.Fatal(b)
	}
	v = savedIdentity(t, d, 2, 4)
	if v.ID != 104 || v.Disputed || v.ReportedID != 0 || len(v.RejectedIDs) != 0 || v.ClaimsOverflow {
		t.Fatal(v)
	}
}
func TestClaimSetOverflowFreezesWholeWorkAndRecoversOnlyAfterOriginalResolution(t *testing.T) {
	o, d, p, now := identityFixture(t)
	initSeason(t, o, now)
	for i := 1; i <= maxRejectedIDs+3; i++ {
		p.second[3].ID = 10000 + i
		refreshIdentity(t, o, now)
	}
	v := savedIdentity(t, d, 2, 4)
	if v.ID != 104 || !v.Disputed || !v.ClaimsOverflow || len(v.RejectedIDs) != maxRejectedIDs {
		t.Fatal(v)
	}
	for i, id := range v.RejectedIDs {
		if id != 10001+i {
			t.Fatal("evicted older unresolved evidence", v)
		}
	}
	b := result(t, o, "sub")
	if b.State != "partial" || b.UnverifiedAiring != 36 || b.Aired != 0 || len(b.Unregistered) != 0 {
		t.Fatal(b)
	}
	d = reopenIdentity(t, o, d)
	// This ID was reported after the cap, no longer the latest claim, and was
	// never admitted to the bounded set. The work barrier still prohibits it.
	p.second = append(p.second, tmdb.AiringEpisode{ID: 10000 + maxRejectedIDs + 2, Show: 74, Season: 2, Number: 37, Date: "2026-12-31"})
	refreshIdentity(t, o, now)
	b = result(t, o, "sub")
	if b.State != "partial" || b.UnverifiedAiring != 37 || len(b.Unregistered) != 0 {
		t.Fatal(b)
	}
	if v = savedIdentity(t, d, 2, 37); !v.Untrusted || !v.Disputed {
		t.Fatal(v)
	}
	// Overflow in an inactive cached season must suppress even an otherwise
	// unrelated new slot in another season.
	write(t, d, "UPDATE subscription SET status='archived' WHERE id='dup';UPDATE subscription SET season_number=1 WHERE id='sub';UPDATE airing_observation SET outcome='failed' WHERE season=2")
	p.first[0].ID = 104
	*now = now.Add(50 * time.Hour)
	tick(t, o, true)
	*now = now.Add(15 * time.Minute)
	tick(t, o, true)
	b = result(t, o, "sub")
	if b.State != "partial" || b.UnverifiedAiring != 1 || len(b.Unregistered) != 0 {
		t.Fatal(b)
	}
	d = reopenIdentity(t, o, d)
	// Merely seeing the original ID in S2 is not enough while S1 still claims
	// that ID. Overflow and the first sixteen claims must remain unchanged.
	p.second[3].ID = 104
	write(t, d, "UPDATE subscription SET season_number=NULL WHERE id='sub'")
	*now = now.Add(25 * time.Hour)
	for range 3 {
		tick(t, o, true)
		*now = now.Add(15 * time.Minute)
	}
	if v = savedIdentity(t, d, 2, 4); !v.ClaimsOverflow || len(v.RejectedIDs) != maxRejectedIDs {
		t.Fatal(v)
	}
	if b = result(t, o, "sub"); b.State != "partial" || len(b.Unregistered) != 0 {
		t.Fatal(b)
	}
	// A complete authoritative coherent response retracts the untrusted
	// duplicate S1 claim; then the original can be restored. New valid slots
	// are still not promoted before the overflow barrier actually clears.
	p.first[0].ID = 80
	for range 3 {
		*now = now.Add(25 * time.Hour)
		for range 3 {
			tick(t, o, true)
			*now = now.Add(15 * time.Minute)
		}
	}
	if v = savedIdentity(t, d, 2, 4); v.ID != 104 || v.ClaimsOverflow || v.Disputed || len(v.RejectedIDs) != 0 {
		t.Fatal(v)
	}
	b = result(t, o, "sub")
	if b.State != "complete" || b.UnverifiedAiring != 0 || b.Aired != 38 || len(b.Unregistered) != 37 {
		t.Fatal(b)
	}
}
