package api

import (
	"automedia/internal/runtime/orchestrator"
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"testing"
)

func TestHistoryClearKeepsReceiptsAndTrackingAcrossRestart(t *testing.T) {
	dir := t.TempDir()
	s, ds := newAuthFixture(t, dir)
	defer func() { ds.Close(t.Context()) }()
	c, csrf := authLoginFixture(t, s, "automedia", "automedia", true)
	call := func(method, path string, code int, contains ...string) string {
		t.Helper()
		w := configReq(s, method, "/api/v1/"+path, "", c, csrf)
		if w.Code != code {
			t.Fatalf("%s: %d %s", path, w.Code, w.Body.String())
		}
		for _, v := range contains {
			if !strings.Contains(w.Body.String(), v) {
				t.Fatalf("%s missing %q: %s", path, v, w.Body)
			}
		}
		return w.Body.String()
	}
	tgExec(t, s, fmt.Sprintf(`
 INSERT INTO acquisition_order(id,work_id,canonical_episode_id,trigger_type,trigger_ref_id,stage,status,created_at,updated_at) VALUES
 ('order-a','tv:example','ep-a','manual_import','import-not-a-sub','transfer','failed','1','1');
 INSERT INTO transfer_execution(id,transfer_mode,canonical_link_key,source_url,idempotency_key,isolated_dir_path,state,created_at,updated_at)
 VALUES ('x','local_adopt','test','fixture','key','tmp','ready','1','1');
 INSERT INTO order_transfer_link(order_id,transfer_id) VALUES('order-a','x');
 INSERT INTO job_run(id,job_kind,status,payload_json,dedupe_key,created_at,updated_at) VALUES
 ('import-a','temp_import_run','succeeded','{"groups":[{"groupId":"g","status":"imported","transferId":"x"}]}','scope','1','1'),
 ('%s','pack_delivery','failed','{"subscriptionId":"sub-a","transferId":"x"}','','1','1'),
 ('scan-a','pack_scan','cancelled','{"subscriptionId":"sub-a"}','%s','1','1'),
 ('busy','library_scan','running','{}','','1','1');`, opKey("packop", "batch"), opKey("message", "message")))
	receiptPaths := []string{"temp-import/runs/import-a", "temp-import/runs/import-a/groups", "subscriptions/sub-a/pack/operations/batch", "message/operations/message", "jobs/import-a", "jobs/media:order-a"}
	saved := map[string]string{}
	for _, p := range receiptPaths {
		saved[p] = call("GET", p, 200)
	}
	if !strings.Contains(saved[receiptPaths[1]], `"transferId":"x"`) || !strings.Contains(saved[receiptPaths[2]], `"state":"failed"`) || !strings.Contains(saved[receiptPaths[2]], `"episodeCount":1`) {
		t.Fatal(saved)
	}
	tracker := "jobs/track?ids=media:order-a,job:ep-a,job:import-a,unknown,job:import-a"
	original := call("GET", tracker, 200, `"missingIds":["unknown"]`, `"domainTaskId":"order-a"`, `"id":"job:import-a"`)
	if strings.Count(original, `"id":"job:import-a"`) != 1 || strings.Contains(original, `"groups"`) || strings.Contains(original, "import-not-a-sub") {
		t.Fatal(original)
	}
	call("GET", "jobs/summary", 200, `"clearableCount":2`, `"clearableFailedCount":1`)
	if w := configReq(s, "POST", "/api/v1/jobs/clear-completed", "", c, ""); w.Code != http.StatusForbidden {
		t.Fatal(w.Code)
	}
	call("POST", "jobs/clear-completed", 200, `"hiddenJobs":2`, `"deletedJobs":0`)
	call("POST", "jobs/clear-completed", 200, `"hiddenJobs":0`)
	call("POST", "jobs/clear-failed", 200, `"hiddenJobs":1`)
	call("POST", "jobs/clear-failed", 200, `"hiddenJobs":0`)
	tgCount(t, s, "job_run", 4)
	tgCount(t, s, "order_transfer_link", 1)
	ds.Close(t.Context())
	s, ds = newAuthFixture(t, dir)
	call("GET", "jobs/summary", 200, `"clearableCount":0`, `"clearableFailedCount":0`, `"active":1`)
	call("GET", "jobs?states=failed,cancelled,succeeded", 200, `"items":[]`)
	call("GET", "jobs?states=running", 200, `"id":"busy"`)
	for p, v := range saved {
		if got := call("GET", p, 200); got != v {
			t.Fatalf("receipt changed at %s: %s != %s", p, v, got)
		}
	}
	if got := call("GET", tracker, 200); got != original {
		t.Fatalf("tracker after clear: %s", got)
	}
	// A same-tick retry returning to failed must reappear in the history.
	tgExec(t, s, "UPDATE job_run SET status='queued' WHERE job_kind='pack_delivery'; UPDATE job_run SET status='failed' WHERE job_kind='pack_delivery'")
	call("GET", "jobs/summary", 200, `"clearableFailedCount":1`)
	tgCount(t, s, "job_history_hidden", 2)
	// No destructive conclusions when a store is unavailable.
	tgExec(t, s, "ALTER TABLE acquisition_order RENAME TO injection_missing_orders")
	call("GET", "jobs/track?ids=media:order-a", 503)
	call("GET", "jobs/media:order-a", 503)
}

func TestTelegramAccessReceiptsAtomicAndTrackable(t *testing.T) {
	s, d, c, csrf := settingsHTTP(t)
	s.AttachOrchestrator(orchestrator.New(d, nil, nil, nil, orchestrator.Config{}))
	call := func(method, path string, status int) string {
		t.Helper()
		w := configReq(s, method, "/api/v1/"+path, "", c, csrf)
		if w.Code != status {
			t.Fatalf("%s = %d: %s", path, w.Code, w.Body)
		}
		return w.Body.String()
	}
	tgExec(t, s, `INSERT INTO discovered_resource(id,title,share_url,provider,created_at,updated_at) VALUES('fixture','local','share://fixture?pwd=code','telegram','1','1');
 CREATE TRIGGER failAccessReceipt BEFORE INSERT ON job_run WHEN NEW.job_kind LIKE 'telegram_access_codes_%' BEGIN SELECT RAISE(ABORT,'fixture_fault'); END;`)
	if res := call("POST", "telegram/access-codes/backfill", 503); strings.Contains(res, "completed") || strings.Contains(res, "fixture_fault") {
		t.Fatal(res)
	}
	tgCount(t, s, "job_run", 0)
	tgCount(t, s, "discovered_resource WHERE access_code=''", 1)
	tgExec(t, s, "DROP TRIGGER failAccessReceipt")
	var ids []string
	for _, action := range []string{"backfill", "backfill", "reconcile"} {
		var resp struct {
			JobID     string
			Recovered int
			State     string
		}
		if err := json.Unmarshal([]byte(call("POST", "telegram/access-codes/"+action, 202)), &resp); err != nil {
			t.Fatal(err)
		}
		if resp.JobID == "" || resp.State != "completed" || (len(ids) == 0 && resp.Recovered != 1) || (len(ids) == 1 && resp.Recovered != 0) {
			t.Fatal(resp)
		}
		ids = append(ids, resp.JobID)
	}
	tgCount(t, s, "job_run WHERE status='succeeded'", 3)
	tgCount(t, s, "discovered_resource WHERE access_code='code'", 1)
	call("POST", "jobs/clear-completed", 200)
	for _, id := range ids {
		detail := call("GET", "jobs/"+id, 200)
		if !strings.Contains(detail, `"state":"succeeded"`) || strings.Contains(detail, "?pwd=") {
			t.Fatal(detail)
		}
	}
	if got := call("GET", "jobs/track?ids="+strings.Join(ids, ","), 200); !strings.Contains(got, `"missingIds":[]`) || strings.Count(got, `"state":"succeeded"`) != 3 {
		t.Fatal(got)
	}
	if got := call("GET", "telegram/access-codes/status", 200); !strings.Contains(got, ids[1]) {
		t.Fatal(got)
	}
	if got := call("GET", "telegram/access-codes/reconcile/status", 200); !strings.Contains(got, ids[2]) {
		t.Fatal(got)
	}
}
