package orchestrator

import (
	"automedia/internal/adapter/pan115"
	"automedia/internal/runtime/jobcenter"
	"context"
	"database/sql"
	"testing"
	"time"
)

func TestDisabledScheduleSurvivesRestartAndManualStillRuns(t *testing.T) {
	o, _ := setupDelivery(t)
	ctx := context.Background()
	if err := o.store.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, err := tx.Exec(`INSERT INTO app_config(section,key,value_json,updated_at) VALUES('operation_schedule','subscription.reconcile','{"enabled":false,"cron":"* * * * *"}','1')`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	for _, instance := range []*Orchestrator{o, New(o.store, o.jc, nil, nil, Config{})} {
		for i := 0; i < 2; i++ {
			if err := instance.runSchedules(ctx, time.Now().Add(time.Duration(i)*time.Minute)); err != nil {
				t.Fatal(err)
			}
		}
	}
	var n int
	if err := o.store.Runtime.ReadDB().QueryRow("SELECT count(*) FROM job_run").Scan(&n); err != nil || n != 0 {
		t.Fatal(n, err)
	}
	if id, err := o.EnqueueReconcile(ctx, "sub", jobcenter.LaneExpress, "manual"); err != nil || id == "" {
		t.Fatal(id, err)
	}
}
func TestPreflightReleasesOnlyUnsentOrders(t *testing.T) {
	o, f := setupDelivery(t)
	f.failURLs[reviewShare] = pan115.ErrSharePreflight
	if runReview(t, o, reviewShare) == nil {
		t.Fatal("preflight succeeded")
	}
	if err := runReview(t, o, "code115://alternative"); err != nil || len(f.movedFiles) != 1 {
		t.Fatalf("retry: %v moves=%v", err, f.movedFiles)
	}
}
func TestMissingSigningKeyRejectsBeforeReceive(t *testing.T) {
	o, f := setupDelivery(t)
	deps := o.getDelivery()
	deps.RedirectBaseURL = "https://example.invalid"
	deps.DriveID = "drive"
	deps.STRMKeyPath = t.TempDir() + "/absent"
	o.SetDelivery(deps)
	if err := runReview(t, o, reviewShare); err == nil || len(f.acquiredURLs) != 0 || len(f.movedFiles) != 0 {
		t.Fatal(err, f.acquiredURLs)
	}
}

func TestNextRunOnlyAcceptsFiveFields(t *testing.T) {
	now := time.Date(2026, 1, 1, 12, 1, 0, 0, time.UTC)
	for _, spec := range []string{"TZ=UTC", "CRON_TZ=UTC", "@daily", "TZ=UTC * * * * *", "0 0 31 2 *"} {
		if _, err := NextRun(spec, now); err == nil {
			t.Fatal(spec)
		}
	}
	if next, err := NextRun("*/15 * * * *", now); err != nil || next != now.Add(14*time.Minute) {
		t.Fatal(next, err)
	}
}
