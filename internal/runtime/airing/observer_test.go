package airing

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"reflect"
	"testing"
	"time"

	"automedia/internal/adapter/tmdb"
	"automedia/internal/storage/db"
)

type fixture struct {
	calls    int
	failed   error
	onSeason func()
	season   []tmdb.AiringEpisode
}

func (f *fixture) AiringManifest(context.Context, int) (tmdb.TVDetails, error) {
	f.calls++
	return tmdb.TVDetails{ID: 74, Seasons: []tmdb.SeasonSummary{{ID: 81, SeasonNumber: 1, EpisodeCount: 37}, {ID: 82, SeasonNumber: 2, EpisodeCount: 36}, {ID: 83, SeasonNumber: 0, EpisodeCount: 1}}}, f.failed
}
func (f *fixture) SeasonAiring(_ context.Context, id, season, seasonID int) ([]tmdb.AiringEpisode, error) {
	f.calls++
	if f.onSeason != nil {
		f.onSeason()
	}
	if f.failed != nil {
		return nil, f.failed
	}
	if season == 2 && seasonID == 82 {
		return f.season, nil
	}
	return nil, errors.New("unexpected season")
}
func build(t *testing.T) (*Observer, *db.DualStore, *fixture, *time.Time) {
	t.Helper()
	ctx := context.Background()
	d, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = d.Close(ctx) })
	write(t, d, `INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:74','tv',74,'同名','x'),('movie:3','movie',3,'同名','x'),('tv:4','tv',4,'同名','x');
 INSERT INTO subscription(id,work_id,season_number,status,created_at,updated_at) VALUES('sub','tv:74',2,'active','2020-01-01','x'),('dup','tv:74',2,'active','2020-01-01','x'),('film','movie:3',NULL,'active','x','x'),('arch','tv:4',NULL,'archived','x','x');
 INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES('existing','tv:74',2,1,'');
 INSERT INTO media_asset(id,work_id,episode_id,remote_id,remote_path,strm_path,created_at,updated_at) VALUES('asset','tv:74','existing','file','/fixture','/fixture.strm','x','x');`)
	f := &fixture{}
	for n := 1; n <= 36; n++ {
		date := "2026-12-31"
		if n == 2 {
			date = "2027-01-01"
		}
		if n == 3 {
			date = ""
		}
		f.season = append(f.season, tmdb.AiringEpisode{ID: 100 + n, Show: 74, Season: 2, Number: n, Date: date})
	}
	t0 := time.Date(2026, 12, 30, 15, 58, 0, 0, time.UTC)
	o := New(d.Core, f)
	o.now = func() time.Time { return t0 }
	return o, d, f, &t0
}
func write(t *testing.T, d *db.DualStore, q string, a ...any) {
	t.Helper()
	e := d.Core.Write(context.Background(), func(c context.Context, tx *sql.Tx) error { _, e := tx.ExecContext(c, q, a...); return e })
	if e != nil {
		t.Fatal(e)
	}
}
func tick(t *testing.T, o *Observer, want bool) {
	t.Helper()
	j, e := o.Plan(context.Background())
	if e != nil {
		t.Fatal(e)
	}
	if (j != nil) != want {
		t.Fatalf("job=%v want %v", j, want)
	}
	if j != nil {
		if e = j.Run(context.Background()); e != nil {
			t.Fatal(e)
		}
	}
}
func result(t *testing.T, o *Observer, sub string) View {
	t.Helper()
	v, e := Read(context.Background(), o.store.ReadDB(), sub, o.now())
	if e != nil {
		t.Fatal(e)
	}
	return v
}
func initSeason(t *testing.T, o *Observer, now *time.Time) {
	t.Helper()
	tick(t, o, true)
	*now = now.Add(15 * time.Minute)
	tick(t, o, true)
}
func TestScopedAiringNoAcquisitionOrHistoricalUnlock(t *testing.T) {
	o, d, f, now := build(t)
	for n := 4; n <= 35; n++ {
		write(t, d, `INSERT INTO migration_episode_evidence VALUES('sub','2020-01-01','tv:74',2,?,'2026-12-31','',1)`, n)
	}
	initSeason(t, o, now)
	v := result(t, o, "sub")
	if v.State != "partial" || len(v.Unregistered) != 1 || v.Unregistered[0] != (Gap{2, 36}) || v.Held != 32 || v.Aired != 34 {
		t.Fatalf("got %+v", v)
	}
	var n int
	for q, w := range map[string]int{"SELECT count(*) FROM media_episode": 1, "SELECT count(*) FROM media_asset WHERE id='asset' AND strm_path='/fixture.strm'": 1, "SELECT count(*) FROM migration_episode_evidence WHERE hold=1": 32} {
		if e := d.Core.ReadDB().QueryRow(q).Scan(&n); e != nil || n != w {
			t.Fatal(q, n, e)
		}
	}
	if e := d.Runtime.ReadDB().QueryRow("SELECT count(*) FROM acquisition_order").Scan(&n); e != nil || n != 0 {
		t.Fatal(n, e)
	}
	// Another subscription/restart cannot multiply requests. No native date or asset was touched.
	o2 := New(d.Core, f)
	o2.now = o.now
	for range 20 {
		*now = now.Add(15 * time.Minute)
		tick(t, o2, false)
	}
	if f.calls != 2 {
		t.Fatal(f.calls)
	}
	write(t, d, `UPDATE subscription SET quality_policy_json='{"startEpisode":36}' WHERE id='sub'`)
	v = result(t, o, "sub")
	if v.Aired != 1 || v.Held != 0 || !reflect.DeepEqual(v.Unregistered, []Gap{{2, 36}}) {
		t.Fatal(v)
	}
	write(t, d, `UPDATE subscription SET status='archived' WHERE id='sub'`)
	if v = result(t, o, "sub"); v.State != "unknown" || len(v.Unregistered) > 0 {
		t.Fatal(v)
	}
}
func TestDateBoundaryAndLocalContradiction(t *testing.T) {
	o, d, f, now := build(t)
	*now = now.Add(-30 * time.Minute)
	f.season[2].Date = "2026-12-31"
	initSeason(t, o, now)
	if v := result(t, o, "sub"); v.State != "complete" || v.Aired != 0 {
		t.Fatal(v)
	}
	*now = now.Add(time.Hour)
	write(t, d, `INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES('different','tv:74',2,36,'2027-03-01')`)
	if v := result(t, o, "sub"); v.State != "partial" || v.Aired != 34 || len(v.Unregistered) != 33 {
		t.Fatal(v)
	}
	*now = now.Add(49 * time.Hour)
	if v := result(t, o, "sub"); v.State != "stale" || len(v.Unregistered) != 0 {
		t.Fatal(v)
	}
}
func TestLeaseCancelAndGlobalThrottleSurviveRestart(t *testing.T) {
	o, d, f, now := build(t)
	tick(t, o, true)
	*now = now.Add(15 * time.Minute)
	j, e := o.Plan(context.Background())
	if e != nil || j == nil {
		t.Fatal(e)
	}
	tick(t, o, false)
	*now = now.Add(11 * time.Minute)
	if e = j.Run(context.Background()); e != nil || f.calls != 1 {
		t.Fatal(e, f.calls)
	}
	f.failed = &tmdb.RateLimitError{Until: now.Add(72 * time.Hour)}
	f.onSeason = func() { write(t, d, "UPDATE subscription SET status='paused' WHERE work_id='tv:74'") }
	tick(t, o, true)
	write(t, d, "UPDATE subscription SET status='active' WHERE id='arch'")
	*now = now.Add(48 * time.Hour)
	n := New(d.Core, f)
	n.now = o.now
	tick(t, n, false)
	if f.calls != 2 {
		t.Fatal(f.calls)
	}
}
func TestPartialResponsesPreserveSnapshot(t *testing.T) {
	for _, mode := range []string{"truncated", "identity", "date", "failure"} {
		t.Run(mode, func(t *testing.T) {
			o, d, f, now := build(t)
			initSeason(t, o, now)
			var before, after string
			row := func(v *string) {
				t.Helper()
				if e := d.Core.ReadDB().QueryRow("SELECT payload FROM airing_observation WHERE season=2").Scan(v); e != nil {
					t.Fatal(e)
				}
			}
			row(&before)
			*now = now.Add(25 * time.Hour)
			tick(t, o, true)
			*now = now.Add(15 * time.Minute)
			switch mode {
			case "truncated":
				f.season = f.season[:35]
			case "identity":
				f.season[0].ID = 999
			case "date":
				f.season[0].Date = "2026-11-01"
			case "failure":
				f.failed = tmdb.ErrUnavailable
			}
			tick(t, o, true)
			row(&after)
			if before != after {
				t.Fatal("overrode facts")
			}
			if v := result(t, o, "sub"); v.State != "unknown" || len(v.Unregistered) != 0 {
				t.Fatal(v)
			}
		})
	}
}
func TestChangedScopeOrAliasDuringRequestFencesResult(t *testing.T) {
	for _, sql := range []string{`UPDATE subscription SET season_number=1 WHERE work_id='tv:74'`, `INSERT INTO work_external_anchor(id,primary_work_id,provider,external_id,state,created_at,updated_at) VALUES('alias','tv:4','tmdb_alias','74','active','x','x')`} {
		t.Run(fmt.Sprintf("change_%d", len(sql)), func(t *testing.T) {
			o, d, f, now := build(t)
			f.onSeason = func() { write(t, d, sql) }
			initSeason(t, o, now)
			var n int
			if e := d.Core.ReadDB().QueryRow("SELECT count(*) FROM airing_observation WHERE season=2 AND observed>0").Scan(&n); e != nil || n != 0 {
				t.Fatal(n, e)
			}
		})
	}
}

func TestWholeSeriesDoesNotIncludeSpecialsAndHonorsNativeCoverage(t *testing.T) {
	o, d, f, now := build(t)
	f.season[2].Date = "2026-12-31"
	initSeason(t, o, now)
	write(t, d, "UPDATE subscription SET season_number=NULL WHERE id='sub'")
	if v := result(t, o, "sub"); v.State != "partial" {
		t.Fatal(v)
	}
	// A previously known episode not in the provider manifest cannot mean complete.
	write(t, d, "UPDATE subscription SET season_number=2 WHERE id='sub'; INSERT INTO media_episode(id,work_id,season_number,episode_number) VALUES('old','tv:74',2,990)")
	if v := result(t, o, "sub"); v.State != "partial" {
		t.Fatal(v)
	}
}
