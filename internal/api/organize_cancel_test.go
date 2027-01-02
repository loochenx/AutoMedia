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
