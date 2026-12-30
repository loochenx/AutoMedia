package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"net/http"
	"strings"
	"testing"
)

func TestV7RelatedDiagnosticsExactScopeAndDownload(t *testing.T) {
	ds, do, cleanup := setupUpgradeRunsTestServer(t, true)
	defer cleanup()
	ctx := context.Background()
	err := ds.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `
			INSERT INTO job_run(id,job_kind,status,last_error,payload_json,created_at,updated_at)
			VALUES('diag-job','demo','failed','sensitive-sample','{"cookie":"sensitive-sample"}','2026-01-01','2026-01-02');
			INSERT INTO acquisition_order(id,work_id,canonical_episode_id,trigger_type,stage,status,created_at,updated_at) VALUES
			('diag-order','work','ep1','manual_import','transfer','failed','2026-01-01','2026-01-02'),
			('another-order','work','ep2','manual_import','transfer','running','2026-01-01','2026-01-02');
			INSERT INTO transfer_execution(id,transfer_mode,canonical_link_key,source_url,access_code,idempotency_key,isolated_dir_path,state,created_at,updated_at)
			VALUES('diag-transfer','share_receive','k1','sensitive-sample','sensitive-sample','a','sensitive-sample','unknown_remote','2026-01-01','2026-01-02'),
			('other-transfer','share_receive','k2','another-secret','','b','otherdir','ready','2026-01-01','2026-01-02');
			INSERT INTO order_transfer_link VALUES ('diag-order','diag-transfer'),('another-order','other-transfer');
		`)
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		id  string
		n   int
		has string
	}{{"job:diag-job", 1, "failed"}, {"media:diag-order", 2, "unknown_remote"}, {"media:ep1", 2, "diag-transfer"}} {
		rr := do("GET", "/api/v1/jobs/"+tc.id+"/diagnostics?download=true", nil)
		if rr.Code != http.StatusOK || !strings.Contains(rr.Header().Get("Content-Disposition"), "attachment;") || rr.Header().Get("Cache-Control") != "no-store" {
			t.Fatalf("unexpected %s: %d %v", tc.id, rr.Code, rr.Header())
		}
		var got struct {
			ID      string
			Entries []diagnosticFact
		}
		body := rr.Body.String()
		if json.Unmarshal([]byte(body), &got) != nil || got.ID != tc.id || len(got.Entries) != tc.n || !strings.Contains(body, tc.has) || strings.Contains(body, "sensitive-sample") || strings.Contains(body, "other-transfer") || strings.Contains(body, "another-secret") {
			t.Fatalf("wrong diagnostic facts: %s", body)
		}
	}
	if rr := do("GET", "/api/v1/jobs/job:not-found/diagnostics", nil); rr.Code != 404 {
		t.Fatalf("%d %s", rr.Code, rr.Body.String())
	}
}

func TestOrderDiagnosticsAliasTieAndPinnedOrder(t *testing.T) {
	ds, do, cleanup := setupUpgradeRunsTestServer(t, true)
	defer cleanup()
	write := func(q string) {
		t.Helper()
		if err := ds.Runtime.Write(context.Background(), func(ctx context.Context, tx *sql.Tx) error { _, err := tx.ExecContext(ctx, q); return err }); err != nil {
			t.Fatal(err)
		}
	}
	write(`INSERT INTO acquisition_order(id,work_id,canonical_episode_id,trigger_type,stage,status,created_at,updated_at) VALUES('A-order','w','episode','manual_import','select','failed','0','1'),('Z-order','w','episode','manual_import','select','failed','0','1')`)
	read := func(path string) map[string]any {
		t.Helper()
		res := do("GET", "/api/v1/jobs/"+path, nil)
		var obj map[string]any
		if res.Code != 200 || json.Unmarshal(res.Body.Bytes(), &obj) != nil {
			t.Fatalf("%s %d", path, res.Code)
		}
		return obj
	}
	detail := read("media:episode")
	if detail["domainTaskId"] != "Z-order" || read("media:episode/diagnostics")["taskId"] != detail["domainTaskId"] {
		t.Fatal("same-second alias resolved differently")
	}
	write("UPDATE acquisition_order SET updated_at='2' WHERE id='A-order'")
	if read("media:episode/diagnostics")["taskId"] != "A-order" || read("order:Z-order/diagnostics")["taskId"] != "Z-order" {
		t.Fatal("an old open detail followed a different order")
	}
	write("DELETE FROM acquisition_order WHERE id='Z-order'")
	if w := do("GET", "/api/v1/jobs/order:Z-order/diagnostics", nil); w.Code != 404 {
		t.Fatal("deleted pinned order fell back to another result")
	}
}
