package api

import (
	"context"
	"database/sql"
	"testing"
	"time"
)

// More than one bounded startup burst, plus a deliberately failed first
// projection. The background worker finishes after the transient storage
// fault clears, without any new player operation or HTTP mutation.
func TestPlayerProjectionContinuesAfterBacklogFailure(t *testing.T) {
	ctx := context.Background()
	s, ds := newAuthFixture(t, t.TempDir())
	defer ds.Close(ctx)
	core := func(q string) {
		t.Helper()
		if e := ds.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error { _, e := tx.ExecContext(c, q); return e }); e != nil {
			t.Fatal(e)
		}
	}
	runtime := func(q string) {
		t.Helper()
		if e := ds.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error { _, e := tx.ExecContext(c, q); return e }); e != nil {
			t.Fatal(e)
		}
	}
	core(`INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:55','tv',55,'fixture','1');
 INSERT INTO subscription(id,work_id,season_number,status,created_at,updated_at) VALUES('sub','tv:55',1,'paused','1','1');
 INSERT INTO player_principal(id,username,salt,verifier,created_at) VALUES('p','player-fixture',zeroblob(16),zeroblob(32),'1');
 INSERT INTO player_subscription_origin(subscription_id,principal_id) VALUES('sub','p');
 WITH RECURSIVE n(x) AS(VALUES(1) UNION ALL SELECT x+1 FROM n WHERE x<501)
 INSERT INTO player_command(id,principal_id,subscription_id,verb,subscription_status,created_at)
 SELECT printf('player_fixture_%04d',x),'p','sub','create','paused','2025-01-01T00:00:00Z' FROM n;`)
	runtime(`CREATE TRIGGER fixture_projection_fail BEFORE INSERT ON job_run WHEN NEW.job_kind='player_subscription_change' BEGIN SELECT RAISE(ABORT,'fixture failure'); END;`)
	s.projectPlayerCommands(ctx)
	var pending int
	if e := ds.Core.ReadDB().QueryRow("SELECT count(*) FROM player_command WHERE projected=0").Scan(&pending); e != nil || pending != 501 {
		t.Fatal(pending, e)
	}
	runtime("DROP TRIGGER fixture_projection_fail")
	// The only subsequent activity is the store-lifetime background projection.
	deadline := time.Now().Add(8 * time.Second)
	for time.Now().Before(deadline) {
		if e := ds.Core.ReadDB().QueryRow("SELECT count(*) FROM player_command WHERE projected=0").Scan(&pending); e != nil {
			t.Fatal(e)
		}
		if pending == 0 {
			break
		}
		time.Sleep(25 * time.Millisecond)
	}
	if pending != 0 {
		t.Fatalf("%d unprojected commands after retry", pending)
	}
	var jobs int
	if e := ds.Runtime.ReadDB().QueryRow("SELECT count(*) FROM job_run WHERE job_kind='player_subscription_change'").Scan(&jobs); e != nil || jobs != 501 {
		t.Fatal(jobs, e)
	}
	s.projectPlayerCommands(ctx)
	if e := ds.Runtime.ReadDB().QueryRow("SELECT count(*) FROM job_run WHERE job_kind='player_subscription_change'").Scan(&jobs); e != nil || jobs != 501 {
		t.Fatal("duplicate projection", jobs, e)
	}
}
