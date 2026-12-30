package migration_test

import (
	"automedia/internal/catalogrecovery"
	"automedia/internal/migration"
	"automedia/internal/storage/db"
	"automedia/internal/storage/schema"
	"context"
	"database/sql"
	_ "modernc.org/sqlite"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestCatalogModesPreserveMissingAndNeverSeedOrders(t *testing.T) {
	ctx := context.Background()
	src := filepath.Join(t.TempDir(), "v6.sqlite")
	d, err := sql.Open("sqlite", src)
	if err != nil {
		t.Fatal(err)
	}
	_, err = d.Exec(`
 CREATE TABLE subscription(id TEXT PRIMARY KEY,title TEXT,tmdb_id INTEGER,season INTEGER,kind TEXT,enabled INTEGER, created_at DATETIME,archived_at TEXT,reconcile_token TEXT,start_episode INTEGER);
 CREATE TABLE tmdb_episode_cache(tmdb_id INTEGER,season INTEGER,episode INTEGER,air_date TEXT,title TEXT,fetched_at TEXT DEFAULT '2024-04-01T00:00:00Z');
 CREATE TABLE tmdb_subscription_schedule(tmdb_id INTEGER,season_counts_json TEXT,fetched_at TEXT DEFAULT '2024-04-01T00:00:00Z');
 CREATE TABLE episode_external_series(tmdb_id INTEGER,series_id TEXT);
 CREATE TABLE episode_series(id TEXT, primary_tmdb_id INTEGER);
 CREATE TABLE episode_identity(id TEXT,series_id TEXT,kind TEXT);
 CREATE TABLE episode_external_alias(tmdb_id INTEGER,season INTEGER,episode INTEGER,episode_id TEXT,state TEXT);
 CREATE TABLE media_asset(id TEXT,path TEXT,state TEXT);
 INSERT INTO episode_series VALUES('series',74);
 INSERT INTO episode_external_series VALUES(74,'series'),(75,'series');
 INSERT INTO subscription VALUES('known','TV',74,NULL,'tv',1,'2024-01-01T12:34:56.123450',NULL,NULL,2),('alias','TV alias',75,1,'tv',1,'2024-01-01T12:34:56.123450',NULL,NULL,1);
 INSERT INTO tmdb_subscription_schedule(tmdb_id,season_counts_json) VALUES(74,'{"1":10}');
 INSERT INTO tmdb_episode_cache(tmdb_id,season,episode,air_date,title) VALUES(74,1,1,'2024-01-01','before start'),(74,1,2,'2024-01-01','present'),
 (74,1,3,'2024-01-01','missing'),(74,1,4,'','unknown'),(74,1,5,'2025-02-01','not yet aired at source capture'),(74,1,6,'2023-02-29','invalid'),
 (74,2,2,'2024-01-01','off manifest'),(74,0,3,'2024-01-01','special'),(75,1,2,'2024-01-01','alias no native coordinate'),
 (74,1,7,'2024-01-01','withdrawn'),(74,1,8,'2024-01-01','ambiguous'),(74,1,9,'2024-01-01','ambiguous');
 INSERT INTO tmdb_episode_cache(tmdb_id,season,episode,air_date,title) VALUES(74,1,10,'2024-01-01','different series'), (74,1,11,'2024-01-01','special episode identity');
 INSERT INTO episode_identity VALUES('x','series','main'),('other','other-series','main'),('sp','series','special');
 INSERT INTO episode_external_alias VALUES(74,1,10,'other','active'),(74,1,11,'sp','active'),(74,1,7,'v','withdrawn'),(74,1,8,'x','active'),(74,1,9,'x','active');
 INSERT INTO media_asset VALUES('asset','/library/TV {tmdb-74}/TV S01E02.strm','present');
 `)
	if err != nil {
		t.Fatal(err)
	}
	d.Close()
	original, err := os.ReadFile(src)
	if err != nil {
		t.Fatal(err)
	}
	dir := filepath.Join(t.TempDir(), "v7")
	captured := time.Date(2025, 1, 1, 1, 0, 0, 0, time.UTC)
	r, err := migration.ImportV6At(ctx, src, dir, false, nil, captured)
	if err != nil || r.CatalogOnlyAdded != 1 || r.DatedInventory != 1 {
		t.Fatalf("fresh migration: %+v %v", r, err)
	}
	if _, unsafe := migration.ImportV6At(ctx, src, dir, false, nil, captured); unsafe == nil {
		t.Fatal("dated full import accepted existing catalog instead of manifest-gated repair")
	}
	if _, unsafe := migration.ImportV6(ctx, src, dir, false, nil); unsafe == nil {
		t.Fatal("undated full import accepted existing target")
	}
	if _, err := migration.ImportV6(ctx, src, dir, true, nil); err != nil {
		t.Fatal("existing dry audit was refused:", err)
	}
	ds, err := db.OpenDualStore(ctx, dir)
	if err != nil {
		t.Fatal(err)
	}
	var obs, canonical, assets, orders, start int
	for _, entry := range []struct {
		q string
		p *int
	}{{"SELECT count(*) FROM migration_episode_evidence WHERE episode_number=3", &obs}, {"SELECT count(*) FROM media_episode", &canonical}, {"SELECT count(*) FROM media_asset", &assets}} {
		if err = ds.Core.ReadDB().QueryRow(entry.q).Scan(entry.p); err != nil {
			t.Fatal(err)
		}
	}
	if err = ds.Runtime.ReadDB().QueryRow("SELECT count(*) FROM acquisition_order").Scan(&orders); err != nil {
		t.Fatal(err)
	}
	if e := ds.Core.ReadDB().QueryRow("SELECT json_extract(quality_policy_json,'$.start_episode') FROM subscription WHERE id='known'").Scan(&start); e != nil || start != 2 {
		t.Fatalf("v6 starting episode lost: %d %v", start, e)
	}
	if obs != 1 || canonical != 1 || assets != 1 || orders != 0 {
		t.Fatalf("unexpected evidence/core/runtime %d %d %d %d", obs, canonical, assets, orders)
	}
	if err = ds.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, e := tx.Exec("DROP TABLE migration_episode_evidence;UPDATE subscription SET source_pref_json='{ \"user\": 42 }',created_at='2024-01-01T12:34:56.12345Z';INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES('synced-before-restore','tv:74',1,3,'2024-01-01')")
		return e
	}); err != nil {
		t.Fatal(err)
	}
	if err = ds.Close(ctx); err != nil {
		t.Fatal(err)
	}
	core := filepath.Join(dir, "core.db")
	// No SQLite process has the test DBs open. A read-only preview must
	// neither ignore pending frames nor create journals alongside snapshots.
	if err = os.WriteFile(core+"-wal", []byte("unmerged fixture"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err = catalogrecovery.ExistingMissing(ctx, src, dir, true, captured, catalogrecovery.MissingOptions{Expected: 1}); err == nil {
		t.Fatal("ignored nonempty WAL")
	}
	if err = os.Remove(core + "-wal"); err != nil {
		t.Fatal(err)
	}
	before, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = catalogrecovery.ExistingMissing(ctx, src, dir, true, captured, catalogrecovery.MissingOptions{Expected: 1}); err != nil {
		t.Fatal(err)
	}
	after, err := os.ReadDir(dir)
	if err != nil || len(before) != len(after) {
		t.Fatalf("preview created sidecars: %v -> %v, %v", before, after, err)
	}
	opts := catalogrecovery.MissingOptions{Expected: 1}
	plan, e := catalogrecovery.ExistingMissing(ctx, src, dir, true, captured, opts)
	if e != nil {
		t.Fatal(e)
	}
	opts.Approved, e = plan.Manifest.Bytes()
	if e != nil {
		t.Fatal(e)
	}
	opts.ApprovedSHA256 = plan.ManifestSHA256
	// The repair does not create or change a production schema. A normal
	// upgrade installs the missing catalog table before approved writes.
	if _, e = catalogrecovery.ExistingMissing(ctx, src, dir, false, captured, opts); e == nil {
		t.Fatal("missing schema repaired implicitly")
	}
	conn, e := sql.Open("sqlite", core)
	if e != nil {
		t.Fatal(e)
	}
	if _, e = conn.Exec(schema.HistoryCatalog); e != nil {
		t.Fatal(e)
	}
	if e = conn.Close(); e != nil {
		t.Fatal(e)
	}
	for _, a := range []struct {
		dry                        bool
		pending, inserted, already int
	}{{true, 1, 0, 0}, {false, 1, 1, 0}, {true, 0, 0, 1}, {false, 0, 0, 1}} {
		out, e := catalogrecovery.ExistingMissing(ctx, src, dir, a.dry, captured, opts)
		if e != nil || out.WouldInsert != a.pending || out.Inserted != a.inserted || out.AlreadyRestored != a.already || out.ActiveSkipped != 1 || out.ManifestSHA256 != opts.ApprovedSHA256 {
			t.Fatalf("scoped repair: %+v %v", out, e)
		}
	}
	v, e := os.ReadFile(src)
	if e != nil || string(original) != string(v) {
		t.Fatal("source modified")
	}
	d, e = sql.Open("sqlite", filepath.Join(dir, "core.db"))
	if e != nil {
		t.Fatal(e)
	}
	defer d.Close()
	var pref string
	if e = d.QueryRow("select source_pref_json from subscription where id='known'").Scan(&pref); e != nil || pref != "{ \"user\": 42 }" {
		t.Fatalf("replayed config %q (%v)", pref, e)
	}
}
