package db

import (
	"automedia/internal/storage/schema"
	"database/sql"
	"path/filepath"
	"testing"
)

// Mainline integration exercises all independent additive migrations,
// including reopen, rather than applying only the newest individual DDL.
func TestMainlineIntegratedSchemaReopen(t *testing.T) {
	ctx := t.Context()
	for _, legacy := range []bool{true, false} {
		name := "fresh"
		if legacy {
			name = "old"
		}
		t.Run(name, func(t *testing.T) {
			dir := t.TempDir()
			if legacy {
				for _, f := range []struct{ name, ddl, seed string }{
					{"core.db", schema.CoreV1 + "\n" + schema.HistoryCatalog + "\n" + schema.HistoryHold + "\n" + schema.Airing, `INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('fixture','tv',1,'Fixture','x'); INSERT INTO media_episode(id,work_id,season_number,episode_number) VALUES('ep','fixture',1,1); INSERT INTO media_asset(id,work_id,episode_id,remote_id,remote_path,strm_path,provider_meta_json,status,created_at,updated_at) VALUES('old','fixture','ep','remote','/r','/r.strm','{"ownership":"system"}','active','x','x'); INSERT INTO migration_episode_evidence(subscription_id,subscription_created,work_id,season_number,episode_number,air_date,hold) VALUES('sub','x','fixture',1,1,'2020-01-01',1)`},
					{"runtime.db", schema.RuntimeV1 + "\n" + schema.RuntimeTelegram + "\n" + schema.RuntimeGapReceipts, `INSERT INTO job_run(id,job_kind,lane,status,payload_json,created_at,updated_at) VALUES('oldjob','temp_import_run','express','succeeded','{}','x','x'),('legacy-failure','library_scan','express','failed','{}','x','x'); INSERT INTO gap_refresh_receipt(request_key,fingerprint,accepted_count,job_ids_json,created_at) VALUES('existing','fp',1,'["oldjob"]','x'); INSERT INTO link_negative_cache(canonical_link_key,reason_code,created_at) VALUES('fixture-share','pansou_dead','x')`},
				} {
					old, e := sql.Open("sqlite", filepath.Join(dir, f.name))
					if e != nil {
						t.Fatal(e)
					}
					if _, e = old.Exec(f.ddl); e != nil {
						t.Fatal(e)
					}
					if _, e = old.Exec(f.seed); e != nil {
						t.Fatal(e)
					}
					if e = old.Close(); e != nil {
						t.Fatal(e)
					}
				}
			}
			for i := 0; i < 2; i++ {
				ds, e := OpenDualStore(ctx, dir)
				if e != nil {
					t.Fatal(e)
				}
				check := func(d *sql.DB, q string, want int) {
					t.Helper()
					var n int
					if e := d.QueryRow(q).Scan(&n); e != nil || n != want {
						t.Fatalf("query %s -> %d,%v; expected %d", q, n, e, want)
					}
				}
				check(ds.Core.ReadDB(), `SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN('asset_delivery_receipt','inventory_asset','inventory_file','inventory_scan')`, 4)
				check(ds.Runtime.ReadDB(), `SELECT count(*) FROM sqlite_master WHERE name IN('job_history_hidden','resource_refresh_cursor','source_poll_state','telegram_resource_origin','console_notice','resource_numbering_receipt','console_notice_seed') AND type='table'`, 7)
				count := 0
				if legacy {
					count = 1
				}
				check(ds.Core.ReadDB(), `SELECT count(*) FROM media_asset`, count)
				check(ds.Core.ReadDB(), `SELECT count(*) FROM migration_episode_evidence WHERE hold=1`, count)
				check(ds.Runtime.ReadDB(), `SELECT count(*) FROM gap_refresh_receipt`, count)
				check(ds.Runtime.ReadDB(), `SELECT count(*) FROM link_negative_cache`, count)
				check(ds.Runtime.ReadDB(), `SELECT count(*) FROM job_run`, count*2)
				// Legacy claims don't fabricate receipt, scan or hidden-job facts.
				check(ds.Core.ReadDB(), `SELECT count(*) FROM asset_delivery_receipt`, 0)
				check(ds.Core.ReadDB(), `SELECT count(*) FROM inventory_scan`, 0)
				check(ds.Runtime.ReadDB(), `SELECT count(*) FROM job_history_hidden`, 0)
				check(ds.Runtime.ReadDB(), `SELECT count(*) FROM resource_refresh_cursor`, 0)
				check(ds.Runtime.ReadDB(), `SELECT count(*) FROM source_poll_state`, 0)
				check(ds.Runtime.ReadDB(), `SELECT count(*) FROM telegram_resource_origin`, 0)
				check(ds.Runtime.ReadDB(), `SELECT count(*) FROM resource_numbering_receipt`, 0)
				check(ds.Runtime.ReadDB(), `SELECT count(*) FROM console_notice WHERE subject='job:legacy-failure' AND fact='failed'`, count)
				check(ds.Runtime.ReadDB(), `SELECT count(*) FROM console_notice`, count)
				for _, db := range []*sql.DB{ds.Core.ReadDB(), ds.Runtime.ReadDB()} {
					var text string
					if err := db.QueryRow("PRAGMA integrity_check").Scan(&text); err != nil || text != "ok" {
						t.Fatal(text, err)
					}
					r, err := db.Query("PRAGMA foreign_key_check")
					if err != nil {
						t.Fatal(err)
					}
					if r.Next() {
						r.Close()
						t.Fatal("foreign key violation")
					}
					if err = r.Err(); err != nil {
						t.Fatal(err)
					}
					r.Close()
				}
				if e = ds.Close(ctx); e != nil {
					t.Fatal(e)
				}
			}
		})
	}
}
