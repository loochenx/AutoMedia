package migration_test

import (
	"automedia/internal/catalogrecovery"
	"automedia/internal/migration"
	"context"
	"database/sql"
	_ "modernc.org/sqlite"
	"path/filepath"
	"testing"
	"time"
)

func TestIndependentSnapshotCutoffAndFreshPreview(t *testing.T) {
	c := context.Background()
	cut := time.Date(2024, 6, 2, 16, 0, 0, 0, time.UTC)
	p := filepath.Join(t.TempDir(), "v6.sqlite")
	d, e := sql.Open("sqlite", p)
	if e != nil {
		t.Fatal(e)
	}
	defer d.Close()
	_, e = d.Exec(`CREATE TABLE subscription(id TEXT PRIMARY KEY,title TEXT,tmdb_id INTEGER,season INTEGER,kind TEXT,enabled INTEGER, created_at DATETIME,archived_at TEXT,reconcile_token TEXT,start_episode INTEGER);
 CREATE TABLE tmdb_episode_cache(tmdb_id INTEGER,season INTEGER,episode INTEGER,air_date TEXT,title TEXT, fetched_at TEXT);
 CREATE TABLE tmdb_subscription_schedule(tmdb_id INTEGER,season_counts_json TEXT,fetched_at TEXT);
 CREATE TABLE episode_external_series(tmdb_id INTEGER,series_id TEXT,evidence_kind TEXT);
 CREATE TABLE episode_series(id TEXT,primary_tmdb_id INTEGER);
 CREATE TABLE episode_external_alias(tmdb_id INTEGER,season INTEGER,episode INTEGER,episode_id TEXT,state TEXT);
 CREATE TABLE episode_identity(id TEXT,series_id TEXT,kind TEXT);
 INSERT INTO subscription VALUES('late','My fixture',12,1,'tv',1,'2025-01-01T12:00:00Z',NULL,NULL,1),('timely','My fixture',12,1,'tv',1,'2020-01-01T12:00:00Z',NULL,NULL,1);
 INSERT INTO episode_external_series VALUES(12,'native','native');INSERT INTO episode_series VALUES('native',12);
 INSERT INTO tmdb_episode_cache VALUES(12,1,1,'2023-02-01','aired seen before','2024-01-01T12:00:00Z'),(12,1,2,'2023-02-02','retro date from late fetch','2025-01-01T12:00:00Z'),(12,1,3,'2027-02-02','future','2024-01-01T12:00:00Z');`)
	if e != nil {
		t.Fatal(e)
	}
	r, e := catalogrecovery.Read(c, d, cut)
	if e != nil {
		t.Fatal(e)
	}
	for _, v := range r {
		if v.Sub == "late" || v.Number == 2 {
			t.Errorf("post-cutoff sub/episode admitted: %s E%d", v.Sub, v.Number)
		}
	}
	_, e = d.Exec("DELETE FROM subscription WHERE id='late';DELETE FROM tmdb_episode_cache WHERE episode!=1")
	if e != nil {
		t.Fatal(e)
	}
	dir := t.TempDir()
	a, e := migration.ImportV6At(c, p, dir, true, nil, cut)
	if e != nil {
		t.Fatal(e)
	}
	b, e := migration.ImportV6At(c, p, dir, false, nil, cut)
	if e != nil {
		t.Fatal(e)
	}
	t.Logf("fresh preview: %d actual: %d", a.CatalogOnlyAdded, b.CatalogOnlyAdded)
	if a.CatalogOnlyAdded != b.CatalogOnlyAdded {
		t.Error("fresh preview did not predict catalog projection")
	}
	_, e = d.Exec("PRAGMA journal_mode=WAL;PRAGMA wal_autocheckpoint=0;UPDATE tmdb_episode_cache SET title='uncheckpointed';")
	if e != nil {
		t.Fatal(e)
	}
	if _, e := catalogrecovery.ExistingMissing(c, p, dir, true, cut, catalogrecovery.MissingOptions{Expected: 1}); e == nil {
		t.Error("existing accepted WAL")
	}
	if _, e := migration.ImportV6At(c, p, t.TempDir(), true, nil, cut); e == nil {
		t.Error("fresh catalog migration accepted active WAL with uncheckpointed changes; existing correctly refused")
	}

}
