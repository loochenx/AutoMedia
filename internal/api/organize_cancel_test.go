package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"net/http"
	"sync"
	"testing"
	"time"
)

func TestOrganizeCancelExactOldPlanCASReplayAndScope(t *testing.T) {
	ds, do, cleanup := setupUpgradeRunsTestServer(t, false)
	defer cleanup()
	if err := ds.Runtime.Write(context.Background(), func(ctx context.Context, tx *sql.Tx) error {
		add := func(id string, items []map[string]any, at time.Time) error {
			now := at.UTC().Format(time.RFC3339Nano)
			r := persistedUpgradeRun{ID: id, Version: 1, State: "preview", Items: items, CreatedAt: now, UpdatedAt: now, Review: len(items)}
			raw, _ := json.Marshal(r)
			_, err := tx.ExecContext(ctx, `INSERT INTO job_run(id,job_kind,status,lane,payload_json,created_at,updated_at)VALUES(?,'upgrade_run','succeeded','express',?,?,?)`, id, string(raw), now, now)
			return err
		}
		item := func(id string) map[string]any {
			return map[string]any{"id": id, "state": "review", "cancellablePlanVersion": 1}
		}
		if err := add("old", []map[string]any{item("i1"), item("i2")}, time.Now().Add(-time.Hour)); err != nil {
			return err
		}
		for i := 0; i < 205; i++ {
			if err := add(fmt.Sprintf("new_%d", i), []map[string]any{item("irrelevant")}, time.Now()); err != nil {
				return err
			}
		}
		return add("duplicate", []map[string]any{item("i1")}, time.Now())
	}); err != nil {
		t.Fatal(err)
	}
	if rr := do(http.MethodGet, "/api/v1/organize-plans/i1", nil); rr.Code != 409 {
		t.Fatalf("ambiguous item %d", rr.Code)
	}
	if rr := do(http.MethodGet, "/api/v1/organize-plans/i1?runId=old", nil); rr.Code != 200 {
		t.Fatalf("old scoped item %d %s", rr.Code, rr.Body)
	}
	var wg sync.WaitGroup
	results := make(chan int, 2)
	for _, id := range []string{"i1", "i2"} {
		wg.Add(1)
		go func(id string) {
			defer wg.Done()
			rr := do(http.MethodPost, "/api/v1/organize-plans/"+id+"/cancel", map[string]any{"version": 1, "operationId": "op:" + id, "runId": "old"})
			results <- rr.Code
		}(id)
	}
	wg.Wait()
	close(results)
	ok, conflicts := 0, 0
	for code := range results {
		switch code {
		case 200:
			ok++
		case 409:
			conflicts++
		default:
			t.Fatalf("unexpected status %d", code)
		}
	}
	if ok != 1 || conflicts != 1 {
		t.Fatalf("no CAS: %d accepted, %d conflict", ok, conflicts)
	}
	var raw string
	if err := ds.Runtime.ReadDB().QueryRow(`SELECT payload_json FROM job_run WHERE id='old'`).Scan(&raw); err != nil {
		t.Fatal(err)
	}
	var r persistedUpgradeRun
	json.Unmarshal([]byte(raw), &r)
	var cancelled, remaining string
	for _, it := range r.Items {
		if it["state"] == "cancelled" {
			cancelled = it["id"].(string)
		} else {
			remaining = it["id"].(string)
			if it["cancellablePlanVersion"] != float64(2) {
				t.Fatalf("remaining fence stale: %v", it)
			}
		}
	}
	if cancelled == "" || remaining == "" || len(r.CancelOps) != 1 {
		t.Fatalf("cancel not atomic: %s", raw)
	}
	if rr := do(http.MethodPost, "/api/v1/organize-plans/"+cancelled+"/cancel", map[string]any{"version": 1, "operationId": "op:" + cancelled, "runId": "old"}); rr.Code != 200 {
		t.Fatalf("exact replay status %d", rr.Code)
	}
	if rr := do(http.MethodPost, "/api/v1/organize-plans/"+remaining+"/cancel", map[string]any{"version": 2, "operationId": "op:" + cancelled, "runId": "old"}); rr.Code != 409 {
		t.Fatalf("receipt replay substituted scope %d", rr.Code)
	}
	if rr := do(http.MethodPost, "/api/v1/organize-plans/"+remaining+"/cancel", map[string]any{"version": 2, "operationId": "op:" + remaining, "runId": "old"}); rr.Code != 200 {
		t.Fatalf("remaining cancel %d %s", rr.Code, rr.Body)
	}
	if err := ds.Runtime.ReadDB().QueryRow(`SELECT payload_json FROM job_run WHERE id='duplicate'`).Scan(&raw); err != nil {
		t.Fatal(err)
	}
	json.Unmarshal([]byte(raw), &r)
	if r.Version != 1 || r.Items[0]["state"] != "review" {
		t.Fatalf("other run mutated: %s", raw)
	}
}

func TestRealUpgradePreviewItemCancellationRoundtrip(t *testing.T) {
	ds, do, cleanup := setupUpgradeRunsTestServer(t, false)
	defer cleanup()
	create := do(http.MethodPost, "/api/v1/upgrade-runs", map[string]any{"policy": map[string]any{"kind": "tv", "tmdbId": 7007, "season": 1, "minResolution": 2160}, "scopeMode": "season"})
	var created struct {
		ID string `json:"id"`
	}
	if create.Code != 200 || json.Unmarshal(create.Body.Bytes(), &created) != nil || created.ID == "" {
		t.Fatalf("create failed %d %s", create.Code, create.Body)
	}
	base := "/api/v1/upgrade-runs/" + created.ID
	item1, item2 := "item_ast_7007_e1", "item_ast_7007_e2"
	var run persistedUpgradeRun
	load := func() {
		t.Helper()
		rr := do(http.MethodGet, base, nil)
		run = persistedUpgradeRun{}
		if rr.Code != 200 || json.Unmarshal(rr.Body.Bytes(), &run) != nil {
			t.Fatalf("run detail %d %s", rr.Code, rr.Body)
		}
	}
	load()
	if run.Version != 1 || len(run.Items) != 2 {
		t.Fatalf("unexpected preview %+v", run)
	}
	for _, it := range run.Items {
		if it["cancellablePlanVersion"] != float64(1) {
			t.Fatalf("unused preview item lacks cancel version %v", it)
		}
	}
	rr := do(http.MethodGet, base+"/acquisition-groups", nil)
	var groups []struct {
		ID string `json:"id"`
	}
	if rr.Code != 200 || json.Unmarshal(rr.Body.Bytes(), &groups) != nil || len(groups) == 0 {
		t.Fatalf("groups %d %s", rr.Code, rr.Body)
	}
	if rr = do(http.MethodPost, "/api/v1/organize-plans/"+item1+"/cancel", map[string]any{"operationId": "op1", "version": 1, "runId": created.ID}); rr.Code != 200 {
		t.Fatalf("cancel %d %s", rr.Code, rr.Body)
	}
	load()
	if run.Version != 2 || run.Items[0]["state"] != "cancelled" || run.Items[0]["cancellablePlanVersion"] != nil || run.Items[1]["cancellablePlanVersion"] != float64(2) {
		t.Fatalf("persisted cancellation/remaining version lost %v", run.Items)
	}
	if rr = do(http.MethodGet, base+"/items/"+item1+"/catalog-candidates", nil); rr.Code != 409 {
		t.Fatalf("cancelled item selectable %d %s", rr.Code, rr.Body)
	}
	if rr = do(http.MethodPost, base+"/items/"+item1+"/acquisition-preview", map[string]any{"resourceId": "res_7007_4k"}); rr.Code != 409 {
		t.Fatalf("cancelled preview accepted %d %s", rr.Code, rr.Body)
	}
	if rr = do(http.MethodGet, base+"/items/"+item2+"/catalog-candidates", nil); rr.Code != 200 {
		t.Fatalf("other item was blocked %d %s", rr.Code, rr.Body)
	}
	if rr = do(http.MethodGet, base+"/acquisition-groups", nil); rr.Code != 200 || rr.Body.String() != "[]\n" {
		t.Fatalf("cancelled item still counted in group %d %s", rr.Code, rr.Body)
	}
	if rr = do(http.MethodPost, base+"/acquisition-group-preview", map[string]any{"groupId": groups[0].ID}); rr.Code != 409 {
		t.Fatalf("stale group accepted %d %s", rr.Code, rr.Body)
	}
	// A separately persisted legacy authorization means the item is not unused.
	rec := persistedUpgradeAcqReceipt{OperationID: "old-op", RunID: created.ID, ItemID: item2, PreviewID: "old", Version: 2, AcquisitionID: "legacy", State: "authorized"}
	if e := (&Server{store: ds}).saveUpgradeAcqReceipt(context.Background(), rec); e != nil {
		t.Fatal(e)
	}
	if rr = do(http.MethodPost, "/api/v1/organize-plans/"+item2+"/cancel", map[string]any{"operationId": "op2", "version": 2, "runId": created.ID}); rr.Code != 409 {
		t.Fatalf("already authorized item was cancelled %d %s", rr.Code, rr.Body)
	}
	for _, table := range []string{"acquisition_order", "transfer_execution"} {
		var n int
		if err := ds.Runtime.ReadDB().QueryRow("SELECT count(*) FROM " + table).Scan(&n); err != nil || n != 0 {
			t.Fatalf("preview cancellation launched external work %s %d %v", table, n, err)
		}
	}
}
