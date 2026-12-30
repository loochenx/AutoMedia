package main

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"automedia/internal/catalogrecovery"
	"automedia/internal/storage/db"
)

// Exercise the real flag parser, output/manifest format, pinned apply and
// transaction behavior using only generated, offline SQLite databases.
func fixtureDigest(b []byte) string { return fmt.Sprintf("%x", sha256.Sum256(b)) }
func TestMissingCLIChild(t *testing.T) {
	if os.Getenv("AM_FIXTURE_REPAIR_CLI") != "1" {
		return
	}
	os.Args = append([]string{"automedia-migrate"}, os.Args[3:]...)
	flag.CommandLine = flag.NewFlagSet(os.Args[0], flag.ExitOnError)
	main()
	os.Exit(0)
}
func TestMissingCLI1804Scope(t *testing.T) {
	ctx := context.Background()
	dir := t.TempDir()
	src := filepath.Join(dir, "v6.db")
	core := filepath.Join(dir, "core.db")
	plan := filepath.Join(dir, "approved.json")
	edit := func(path, query string) {
		t.Helper()
		d, err := sql.Open("sqlite", path)
		if err != nil {
			t.Fatal(err)
		}
		defer d.Close()
		if _, err = d.Exec(query); err != nil {
			t.Fatal(err)
		}
	}
	edit(src, `
CREATE TABLE subscription(id TEXT PRIMARY KEY,title TEXT,tmdb_id INTEGER,season INTEGER,kind TEXT,enabled INTEGER,created_at TEXT,archived_at TEXT,reconcile_token TEXT,start_episode INTEGER);
CREATE TABLE tmdb_episode_cache(tmdb_id INTEGER,season INTEGER,episode INTEGER,air_date TEXT,title TEXT,fetched_at TEXT);
CREATE TABLE tmdb_subscription_schedule(tmdb_id INTEGER,season_counts_json TEXT,fetched_at TEXT);
CREATE TABLE episode_external_series(tmdb_id INTEGER,series_id TEXT,evidence_kind TEXT);
CREATE TABLE episode_series(id TEXT,primary_tmdb_id INTEGER);
CREATE TABLE episode_external_alias(tmdb_id INTEGER,season INTEGER,episode INTEGER,episode_id TEXT,state TEXT);
CREATE TABLE episode_identity(id TEXT,series_id TEXT,kind TEXT);
INSERT INTO subscription VALUES('sub','fictional',74,1,'tv',1,'2014-01-01T00:00:00Z',NULL,NULL,1);
INSERT INTO episode_series VALUES('series',74);INSERT INTO episode_external_series VALUES(74,'series','native');
WITH RECURSIVE num(n) AS(VALUES(1) UNION ALL SELECT n+1 FROM num WHERE n<1806)
INSERT INTO tmdb_episode_cache SELECT 74,1,n,CASE WHEN n<=1804 THEN '2014-01-01' ELSE '2016-12-29' END,'fixture '||n,'2014-01-01T00:00:00Z' FROM num;`)
	store, err := db.OpenDualStore(ctx, dir)
	if err != nil {
		t.Fatal(err)
	}
	if err = store.Close(ctx); err != nil {
		t.Fatal(err)
	}
	edit(core, `
INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:74','tv',74,'fixture','x');
INSERT INTO subscription(id,work_id,status,season_number,created_at,updated_at) VALUES('sub','tv:74','active',1,'2014-01-01T00:00:00Z','x');
WITH RECURSIVE num(n) AS(VALUES(1) UNION ALL SELECT n+1 FROM num WHERE n<1804)
INSERT INTO media_episode(id,work_id,season_number,episode_number) SELECT 'e'||n,'tv:74',1,n FROM num;
INSERT INTO media_asset(id,work_id,episode_id,remote_id,remote_path,created_at,updated_at)
SELECT id,work_id,id,id,'fixture','x','x' FROM media_episode WHERE episode_number<=1772;`)
	base := []string{"--catalog-only", "--missing-only", "--expected-count=32", "--v6-db", src, "--v7-dir", dir, "--catalog-as-of=2016-12-28T15:10:54Z"}
	call := func(ok bool, opts ...string) catalogrecovery.MissingReport {
		t.Helper()
		cmd := exec.Command(os.Args[0], append([]string{"-test.run=^TestMissingCLIChild$", "--"}, append(append([]string{}, base...), opts...)...)...)
		cmd.Env = append(os.Environ(), "AM_FIXTURE_REPAIR_CLI=1", "GORACE=atexit_sleep_ms=0")
		out, err := cmd.CombinedOutput()
		if (err == nil) != ok {
			t.Fatalf("unexpected CLI status %v, output %.350s", err, out)
		}
		var r catalogrecovery.MissingReport
		if ok {
			if err = json.Unmarshal(out, &r); err != nil {
				t.Fatal(err)
			}
		}
		return r
	}
	check := func(total, held int) {
		t.Helper()
		d, err := sql.Open("sqlite", core)
		if err != nil {
			t.Fatal(err)
		}
		defer d.Close()
		var n, h, wrong int
		if err = d.QueryRow("SELECT count(*),coalesce(sum(hold),0),count(CASE WHEN episode_number<=1772 OR episode_number>1804 THEN 1 END) FROM migration_episode_evidence").Scan(&n, &h, &wrong); err != nil {
			t.Fatal(err)
		}
		if n != total || h != held || wrong != 0 {
			t.Fatalf("catalog scope: rows=%d hold=%d outside=%d", n, h, wrong)
		}
	}
	initial := call(true, "--write-manifest", plan)
	if initial.Eligible != 1804 || initial.ActiveSkipped != 1772 || initial.WouldInsert != 32 || initial.Inserted != 0 || len(initial.Manifest.Rows) != 32 || initial.Manifest.Rows[0].Episode != 1773 {
		t.Fatalf("unexpected preview %+v", initial)
	}
	check(0, 0)
	large := []string{"--manifest", plan, "--manifest-sha256", initial.ManifestSHA256, "--dry-run=false"}
	largeFirst := call(true, large...)
	if largeFirst.Inserted != 32 || largeFirst.ActiveSkipped != 1772 || largeFirst.Eligible != 1804 {
		t.Fatalf("full-size apply %+v", largeFirst)
	}
	check(32, 32)
	largeAgain := call(true, large...)
	if largeAgain.Inserted != 0 || largeAgain.AlreadyRestored != 32 || largeAgain.ManifestSHA256 != initial.ManifestSHA256 {
		t.Fatalf("full-size replay %+v", largeAgain)
	}
	check(32, 32)
	// Exercise the failure matrix with the same 32 missing coordinates
	// and two representative active rows; do not repeat the 1,772
	// identical active lookups on every fault (especially under -race).
	edit(core, "DELETE FROM migration_episode_evidence")
	edit(src, "DELETE FROM tmdb_episode_cache WHERE episode<1771")
	plan = filepath.Join(dir, "approved-edge-fixture.json")
	initial = call(true, "--write-manifest", plan)
	if initial.Eligible != 34 || initial.ActiveSkipped != 2 || initial.WouldInsert != 32 {
		t.Fatal(initial)
	}
	call(false, "--write-manifest", plan) // must not overwrite reviewed artifacts
	call(false, "--missing-only=false", "--dry-run=false")
	call(false, "--dry-run=false") // count alone is not an approval
	pinned := []string{"--manifest", plan, "--manifest-sha256", initial.ManifestSHA256}
	applied := append(append([]string{}, pinned...), "--dry-run=false")
	call(false, append(append([]string{}, applied...), "--expected-count=31")...)
	call(false, append(append([]string{}, applied...), "--manifest-sha256=incorrect")...)
	call(false, append(append([]string{}, applied...), "--catalog-as-of=2016-12-28T15:10:55Z")...)
	orig, err := os.ReadFile(plan)
	if err != nil {
		t.Fatal(err)
	}
	var dup catalogrecovery.MissingManifest
	if err = json.Unmarshal(orig, &dup); err != nil {
		t.Fatal(err)
	}
	dup.Rows[1] = dup.Rows[0]
	bad, _ := dup.Bytes()
	if err = os.WriteFile(plan, bad, 0600); err != nil {
		t.Fatal(err)
	}
	call(false, applied...)                                                                         // modified file vs pin
	call(false, append(append([]string{}, applied...), "--manifest-sha256="+fixtureDigest(bad))...) // same count but duplicate cannot match derived set
	if err = os.WriteFile(plan, orig, 0600); err != nil {
		t.Fatal(err)
	}
	for _, air := range []string{"2099-03-03", "not-a-date", "2014-01-02", "2014-01-01"} {
		edit(core, "UPDATE media_episode SET air_date='"+air+"' WHERE id='e1773'")
		call(false, applied...)
		check(0, 0) // even unknown->same date changes the reviewed manifest
	}
	edit(core, "UPDATE media_episode SET air_date='' WHERE id='e1773';INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:75','tv',75,'other','x');INSERT INTO media_asset(id,work_id,episode_id,remote_id,remote_path,created_at,updated_at) VALUES('conflict','tv:75','e1773','n','fixture','x','x')")
	call(false, applied...)
	call(false)
	check(0, 0)
	edit(core, "DELETE FROM media_asset WHERE id='conflict'")
	edit(core, "UPDATE media_asset SET episode_id='e1773' WHERE id='e1772'") // same total, different gap
	call(false, applied...)
	check(0, 0)
	edit(core, "UPDATE media_asset SET episode_id='e1772' WHERE id='e1772';UPDATE media_episode SET id='other' WHERE id='e1773'")
	call(false, applied...)
	check(0, 0)
	edit(core, "UPDATE media_episode SET id='e1773' WHERE id='other';UPDATE subscription SET created_at='2014-01-02T00:00:00Z'")
	call(false, applied...)
	check(0, 0)
	edit(core, "UPDATE subscription SET created_at='2014-01-01T00:00:00Z';CREATE TRIGGER injected_failure BEFORE INSERT ON migration_episode_evidence WHEN NEW.episode_number=1804 BEGIN SELECT RAISE(ABORT,'synthetic last row failure');END;")
	call(false, applied...)
	check(0, 0) // transactional fault on the last of 32
	edit(core, "DROP TRIGGER injected_failure")
	edit(core, "CREATE TRIGGER silent_skip BEFORE INSERT ON migration_episode_evidence WHEN NEW.episode_number=1804 BEGIN SELECT RAISE(IGNORE);END;")
	call(false, applied...)
	check(0, 0)
	edit(core, "DROP TRIGGER silent_skip;CREATE TRIGGER unrelated_write AFTER INSERT ON migration_episode_evidence BEGIN UPDATE subscription SET updated_at='unexpected';END;")
	call(false, applied...)
	check(0, 0)
	edit(core, "DROP TRIGGER unrelated_write")
	first := call(true, applied...)
	if first.Inserted != 32 || first.ActiveSkipped != 2 {
		t.Fatalf("first application %+v", first)
	}
	check(32, 32)
	edit(core, "DELETE FROM migration_episode_evidence") // restart synthetic fixture for partial-preexistence test
	// One bit-for-bit equivalent preexisting record is a no-op, not an extra write.
	edit(core, "INSERT INTO migration_episode_evidence VALUES('sub','2014-01-01T00:00:00Z','tv:74',1,1773,'2014-01-01','fixture 1773',0)")
	call(false, applied...)
	check(1, 0) // hold=0 is not interchangeable with 1
	edit(core, "UPDATE migration_episode_evidence SET hold=1,title='different'")
	call(false, applied...)
	check(1, 1)
	edit(core, "UPDATE migration_episode_evidence SET title='fixture 1773'")
	preview := call(true, pinned...)
	if preview.AlreadyRestored != 1 || preview.WouldInsert != 31 || preview.Inserted != 0 {
		t.Fatal(preview)
	}
	out := call(true, applied...)
	if out.AlreadyRestored != 1 || out.Inserted != 31 || out.ManifestSHA256 != initial.ManifestSHA256 {
		t.Fatal(out)
	}
	check(32, 32)
	out = call(true, applied...)
	if out.AlreadyRestored != 32 || out.Inserted != 0 || out.ManifestSHA256 != initial.ManifestSHA256 {
		t.Fatal(out)
	}
	check(32, 32)
	edit(src, "UPDATE tmdb_episode_cache SET title='revised' WHERE episode=1773")
	call(false, applied...)
	check(32, 32)
}

type brokenManifestReader struct{}

func (brokenManifestReader) Read([]byte) (int, error) { return 0, errors.New("injected partial write") }
func TestManifestPublishedAtomicallyWithoutOverwrite(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "approved.json")
	broken := io.MultiReader(strings.NewReader("partial"), brokenManifestReader{})
	if err := publishManifest(path, broken); err == nil {
		t.Fatal("injected failure accepted")
	}
	entries, err := os.ReadDir(dir)
	if err != nil || len(entries) != 0 {
		t.Fatalf("partial or temporary manifest after failed write: %v, %v", entries, err)
	}
	if err = publishManifest(path, strings.NewReader("approved")); err != nil {
		t.Fatal(err)
	}
	if err = publishManifest(path, strings.NewReader("replacement")); !errors.Is(err, os.ErrExist) {
		t.Fatalf("existing artifact not protected: %v", err)
	}
	b, err := os.ReadFile(path)
	if err != nil || string(b) != "approved" {
		t.Fatalf("old manifest changed: %q %v", b, err)
	}
	info, err := os.Stat(path)
	if err != nil || info.Mode().Perm()&0077 != 0 {
		t.Fatal("manifest is not private:", err)
	}
	entries, err = os.ReadDir(dir)
	if err != nil || len(entries) != 1 {
		t.Fatal("stray manifest on collision")
	}
}
