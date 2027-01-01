package orchestrator

import (
	"automedia/internal/adapter/pan115"
	"automedia/internal/runtime/jobcenter"
	"context"
	"database/sql"
	"encoding/json"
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

func TestInventorySchedulePersistsDeduplicatesAndStops(t *testing.T) {
	o, _ := setupDelivery(t)
	ctx := context.Background()
	now := time.Date(2027, 1, 1, 3, 15, 0, 0, time.UTC)
	save := func(enabled bool) {
		t.Helper()
		v, _ := json.Marshal(InventorySchedule{Enabled: enabled, Next: now})
		if err := o.store.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
			_, e := tx.ExecContext(c, `INSERT INTO app_config(section,key,value_json,updated_at) VALUES('inventory_schedule','fixture',?,?) ON CONFLICT(section,key) DO UPDATE SET value_json=excluded.value_json`, string(v), now.Format(time.RFC3339))
			return e
		}); err != nil {
			t.Fatal(err)
		}
	}
	seen := make(chan string, 4)
	install := func(v *Orchestrator) {
		v.SetInventoryRunner(func(_ context.Context, root string) (map[string]any, error) {
			seen <- root
			return map[string]any{"scanIds": []string{"synthetic"}}, nil
		})
	}
	install(o)
	save(true)
	for i := 0; i < 2; i++ {
		if i == 1 {
			o = New(o.store, o.jc, nil, nil, Config{})
			install(o)
		}
		at := now.Add(time.Duration(i) * 15 * time.Minute)
		for j := 0; j < 2; j++ {
			if err := o.runInventorySchedules(ctx, at); err != nil {
				t.Fatal(err)
			}
		}
		select {
		case root := <-seen:
			if root != "fixture" {
				t.Fatal(root)
			}
		case <-time.After(2 * time.Second):
			t.Fatal("no scheduled worker")
		}
		var n int
		if err := o.store.Runtime.ReadDB().QueryRow("SELECT count(*) FROM job_run WHERE job_kind='asset_inventory_scan'").Scan(&n); err != nil || n != i+1 {
			t.Fatal(n, err)
		}
	}
	save(false)
	if err := o.runInventorySchedules(ctx, now.Add(1*time.Hour)); err != nil {
		t.Fatal(err)
	}
	var n int
	if err := o.store.Runtime.ReadDB().QueryRow("SELECT count(*) FROM job_run WHERE job_kind='asset_inventory_scan'").Scan(&n); err != nil || n != 2 {
		t.Fatal(n, err)
	}
}
