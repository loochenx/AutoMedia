package api

import (
	"automedia/internal/runtime/lifecycle"
	"automedia/internal/storage/db"
	"context"
	"database/sql"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestCandidateStoreAttachmentDefersPendingPlayerProjection(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer ds.Close(ctx)
	if err = ds.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(c, `INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:55','tv',55,'fixture','1');
INSERT INTO subscription(id,work_id,season_number,status,created_at,updated_at) VALUES('sub','tv:55',1,'paused','1','1');
INSERT INTO player_principal(id,username,salt,verifier,created_at) VALUES('p','fixture',zeroblob(16),zeroblob(32),'1');
INSERT INTO player_subscription_origin(subscription_id,principal_id) VALUES('sub','p');
INSERT INTO player_command(id,principal_id,subscription_id,verb,subscription_status,created_at) VALUES('pending','p','sub','create','paused','1');`)
		return e
	}); err != nil {
		t.Fatal(err)
	}
	check := func(projected, jobs int) {
		t.Helper()
		var p, n int
		if e := ds.Core.ReadDB().QueryRow(`SELECT projected FROM player_command WHERE id='pending'`).Scan(&p); e != nil || p != projected {
			t.Fatalf("projected %d want %d: %v", p, projected, e)
		}
		if e := ds.Runtime.ReadDB().QueryRow(`SELECT count(*) FROM job_run WHERE id='pending'`).Scan(&n); e != nil || n != jobs {
			t.Fatalf("jobs %d want %d: %v", n, jobs, e)
		}
	}
	// Candidate binds real stores and exercises the nonmutating readiness
	// handler, then fails before activation.
	candidate := NewServer(lifecycle.NewManager(), NewSSEHub(), nil, "", "test")
	candidate.AttachStoreDeferred(ds)
	if candidate.playerProjectionStore != nil || candidate.playerProjectionCancel != nil {
		t.Fatal("candidate started a business worker")
	}
	rr := httptest.NewRecorder()
	candidate.Handler().ServeHTTP(rr, httptest.NewRequest(http.MethodGet, "/readyz", nil))
	if rr.Code != 200 {
		t.Fatalf("candidate readiness %d %s", rr.Code, rr.Body)
	}
	check(0, 0)
	// Normal cold startup or a fully authorized candidate starts exactly one
	// worker and projects the surviving declaration once.
	worker := NewServer(lifecycle.NewManager(), NewSSEHub(), nil, "", "test")
	worker.AttachStoreDeferred(ds)
	check(0, 0)
	worker.ActivateStoreProjection()
	check(1, 1)
	worker.ActivateStoreProjection()
	check(1, 1)
}
