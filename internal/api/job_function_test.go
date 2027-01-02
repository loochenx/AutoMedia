package api

import (
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/runtime/orchestrator"
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"net/url"
	"reflect"
	"slices"
	"strings"
	"testing"
)

func TestJobFunctionFiltersAndSummaryUseSameHistory(t *testing.T) {
	s, ds := newAuthFixture(t, t.TempDir())
	defer ds.Close(t.Context())
	c, _ := authLoginFixture(t, s, "automedia", "automedia", true)

	type job struct{ ID, Kind, Function, State string }
	// Each actual family is represented independently of jobKindsByFunction.
	// Include malformed/changed payloads, old kinds and an unknown kind to
	// prove that categorization never depends on mutable payload evidence.
	samples := []job{
		{"refresh", "resource_refresh", "search", "failed"},
		{"refresh-item", "resource_refresh_item", "search", "succeeded"},
		{"scan-share", "pack_scan", "search", "cancelled"},
		{"copy", "pack_delivery", "transfer", "succeeded"},
		{"organize", "temp_organize_preview", "organize", "succeeded"},
		{"strm-preview", "strm_generate_preview", "strm", "failed"},
		{"strm-apply", "strm_generate_apply", "strm", "cancelled"},
		{"confirm", "confirm_file", "delivery", "succeeded"},
		{"import", "temp_import_run", "delivery", "failed"},
		{"import-group", "temp_import_group_action", "delivery", "succeeded"},
		{"telegram-sync", "telegram_sync", "sync", "succeeded"},
		{"telegram-index", "telegram_index_recent", "sync", "failed"},
		{"telegram-codes", "telegram_access_codes_backfill", "sync", "succeeded"},
		{"telegram-reconcile", "telegram_access_codes_reconcile", "sync", "cancelled"},
		{"episode-id", "episode_identity_sync", "sync", "succeeded"},
		{"scrape", "library_scrape", "sync", "failed"},
		{"metadata", "metadata_rebuild", "sync", "succeeded"},
		{"library", "library_scan", "sync", "succeeded"},
		{"asset-inventory", "asset_inventory_scan", "sync", "cancelled"},
		{"reconcile", "subscription_reconcile", "system", "succeeded"},
		{"upgrade", "upgrade_run", "system", "failed"},
		{"root-register", "asset_root_register", "system", "queued"},
		{"size-evidence", "video_size_collect", "system", "succeeded"},
		{"player", "player_subscription_change", "system", "succeeded"},
		{"unknown", "unclassified_future_kind", "system", "failed"},
		{"busy", "library_scan", "sync", "running"},
		{"hidden", "pack_delivery", "transfer", "succeeded"},
	}
	// More than one page of newer nonmatching rows; several matching rows at
	// identical creation timestamps exercise the seek tie-breaker.
	for i := 0; i < 11; i++ {
		samples = append(samples, job{fmt.Sprintf("zz-newer-%02d", i), "subscription_reconcile", "system", "failed"})
	}
	if err := s.store.Runtime.Write(t.Context(), func(ctx context.Context, tx *sql.Tx) error {
		for _, j := range samples {
			_, err := tx.ExecContext(ctx, `INSERT INTO job_run(id,job_kind,status,payload_json,created_at,updated_at) VALUES(?,?,?,'{}','2027-01-01','2027-01-01')`, j.ID, j.Kind, j.State)
			if err != nil {
				return err
			}
		}
		_, err := tx.ExecContext(ctx, `INSERT INTO job_history_hidden(job_id,status,updated_at) VALUES('hidden','succeeded','2027-01-01')`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	get := func(path string, dest any) {
		t.Helper()
		w := configReq(s, "GET", "/api/v1/"+path, "", c, "")
		if w.Code != 200 {
			t.Fatalf("%s: %d %s", path, w.Code, w.Body.String())
		}
		if err := json.Unmarshal(w.Body.Bytes(), dest); err != nil {
			t.Fatal(err)
		}
	}
	// Snapshot entire job and hidden-record tables before/after real authenticated
	// GETs. They may not alter states, schedule, payloads, leases or receipts.
	snapshot := func() string {
		t.Helper()
		var v string
		if err := s.store.Runtime.ReadDB().QueryRow(`SELECT json_group_array(json_array(id,job_kind,status,payload_json,created_at,updated_at,attempt,lease_owner,dedupe_key,last_error))
   FROM (SELECT * FROM job_run ORDER BY id)`).Scan(&v); err != nil {
			t.Fatal(err)
		}
		return v
	}
	before := snapshot()
	cases := []struct {
		group, states string
		allowed       []string
	}{
		{"", "succeeded,cancelled,failed", []string{"succeeded", "cancelled", "failed"}},
		{"", "failed", []string{"failed"}},
		{"search", "succeeded,cancelled,failed", []string{"succeeded", "cancelled", "failed"}},
		{"transfer", "succeeded,cancelled,failed", []string{"succeeded", "cancelled", "failed"}},
		{"organize", "succeeded,cancelled,failed", []string{"succeeded", "cancelled", "failed"}},
		{"strm", "succeeded,cancelled,failed", []string{"succeeded", "cancelled", "failed"}},
		{"delivery", "succeeded,cancelled,failed", []string{"succeeded", "cancelled", "failed"}},
		{"sync", "succeeded,cancelled,failed", []string{"succeeded", "cancelled", "failed"}},
		{"sync", "failed", []string{"failed"}},
		{"system", "failed", []string{"failed"}},
		{"system", "queued", []string{"queued"}},
		{"sync", "running", []string{"running"}},
		{"not-a-function", "succeeded,cancelled,failed", []string{"succeeded", "cancelled", "failed"}},
		{"' OR 1=1 --", "failed", []string{"failed"}},
	}
	for _, test := range cases {
		t.Run(test.group+"/"+test.states, func(t *testing.T) {
			var want, got []job
			for _, j := range samples {
				if j.ID != "hidden" && (test.group == "" || j.Function == test.group) && slices.Contains(test.allowed, j.State) {
					want = append(want, j)
				}
			}
			slices.SortFunc(want, func(a, b job) int {
				if a.ID > b.ID {
					return -1
				}
				if a.ID < b.ID {
					return 1
				}
				return 0
			})
			q := url.Values{"states": {test.states}, "limit": {"2"}, "disposition": {"history"}}
			if test.group != "" {
				q.Set("function", test.group)
			}
			seen := map[string]bool{}
			for i := 0; ; i++ {
				if i > len(samples) {
					t.Fatal("cursor never completed")
				}
				var page struct {
					Items      []job
					NextCursor *string
				}
				get("jobs?"+q.Encode(), &page)
				if len(page.Items) > 2 {
					t.Fatal("page overflow", page)
				}
				for _, j := range page.Items {
					if seen[j.ID] {
						t.Fatal("duplicate", j)
					}
					seen[j.ID] = true
					got = append(got, j)
				}
				if page.NextCursor == nil {
					break
				}
				if len(page.Items) != 2 {
					t.Fatal("unexpected short page with cursor", page)
				}
				q.Set("cursor", *page.NextCursor)
			}
			if !reflect.DeepEqual(got, want) {
				t.Fatalf("got %v; want %v", got, want)
			}
		})
	}
	var summary struct {
		Counts    map[string]int
		Functions map[string]map[string]int
	}
	get("jobs/summary", &summary)
	if len(summary.Functions) != 7 {
		t.Fatal(summary)
	}
	for _, st := range []string{"failed", "succeeded", "cancelled", "queued", "running"} {
		total := 0
		for _, group := range []string{"search", "transfer", "organize", "strm", "delivery", "sync", "system"} {
			count := 0
			for _, j := range samples {
				if j.ID != "hidden" && j.Function == group && j.State == st {
					count++
				}
			}
			if got := summary.Functions[group][st]; got != count {
				t.Fatalf("group %s %s: %d != %d", group, st, got, count)
			}
			total += count
		}
		if summary.Counts[st] != total {
			t.Fatalf("global count %s: %+v", st, summary)
		}
	}
	if snapshot() != before {
		t.Fatal("history reads mutated job_run")
	}
	tgCount(t, s, "job_history_hidden", 1)
	tgCount(t, s, "transfer_execution", 0)
	tgCount(t, s, "acquisition_order", 0)
}

// Real accepted selection and prewarm jobs share a read-only search purpose
// even though the persisted kinds differ. The composite ordinary reconcile
// must not be classified by a misleading payload title or arbitrary key.
func TestAcceptedGapAndPrewarmJobFunctions(t *testing.T) {
	s, store := newAuthFixture(t, t.TempDir())
	defer store.Close(t.Context())
	jc := jobcenter.New(jobcenter.DefaultConfig())
	s.orch = orchestrator.New(store, jc, nil, nil, orchestrator.Config{ShadowMode: true})
	if err := store.Core.Write(t.Context(), func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:1','tv',1,'fixture','x');
 INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES('ep','tv:1',1,1,'2020-01-01');
 INSERT INTO subscription(id,work_id,status,created_at,updated_at) VALUES('sub','tv:1','active','x','x');`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	c, csrf := authLoginFixture(t, s, "automedia", "automedia", false)
	post := func(path, body string) string {
		t.Helper()
		w := configReq(s, "POST", "/api/v1/"+path, body, c, csrf)
		var rec struct{ JobID string }
		if w.Code != 202 || json.Unmarshal(w.Body.Bytes(), &rec) != nil || rec.JobID == "" {
			t.Fatalf("%s: %d %s", path, w.Code, w.Body.String())
		}
		return rec.JobID
	}
	gapID := post("subscriptions/gaps/refresh", `{"taskIds":["ep"],"requestId":"history-gap-proof"}`)
	directID := post("subscriptions/sub/prewarm", "")
	ordinaryID := post("subscriptions/sub/reconcile", "")
	// Same durable enqueue used by operations/resource.refresh/run. No configured
	// sources/provider calls in this fixture; only acceptance and local drain.
	batchID, n, _, err := s.orch.EnqueueManualRefreshReceipt(t.Context(), 5)
	if err != nil || n != 1 || batchID == "" {
		t.Fatal(batchID, n, err)
	}
	var childID string
	if e := store.Runtime.ReadDB().QueryRow("SELECT id FROM job_run WHERE job_kind='resource_refresh_item'").Scan(&childID); e != nil {
		t.Fatal(e)
	}
	// Cancellation before reading resources also keeps the original prewarm
	// purpose. Add this subscription after the batch was accepted.
	if err := store.Core.Write(t.Context(), func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, "INSERT INTO subscription(id,work_id,status,created_at,updated_at) VALUES('paused-sub','tv:1','active','x','x')")
		return err
	}); err != nil {
		t.Fatal(err)
	}
	cancelID := post("subscriptions/paused-sub/prewarm", "")
	if err := store.Core.Write(t.Context(), func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, "UPDATE subscription SET status='paused' WHERE id='paused-sub'")
		return err
	}); err != nil {
		t.Fatal(err)
	}
	// Strong negative controls: prefix without receipt, another receipt's key
	// without membership, malformed key even with membership, wrong epoch,
	// bogus payload/source with nonmatching subscription, invalid payload JSON.
	key := gapRequestKey("history-gap-proof")
	var created string
	if e := store.Runtime.ReadDB().QueryRow("SELECT created_at FROM job_run WHERE id=?", gapID).Scan(&created); e != nil {
		t.Fatal(e)
	}
	type fake struct{ id, key, payload, date string }
	fakes := []fake{
		{"prefix-only", "gap-refresh:" + strings.Repeat("a", 64), `{"source":"prewarm"}`, created},
		{"wrong-member", "gap-refresh:" + key, `{"source":"prewarm"}`, created},
		{"malformed-receipt", "gap-refresh:abc", `{"source":"prewarm"}`, created},
		{"wrong-epoch", "gap-refresh:" + strings.Repeat("b", 64), `{"source":"prewarm"}`, "wrong-time"},
		{"fake-direct", "reconcile:other", `{"source":"prewarm","subscription_id":"sub"}`, created},
		{"broken-json", "reconcile:sub", "not json", created},
		{"explicit-order", "reconcile:sub", `{"source":"prewarm","subscription_id":"sub","order_id":"some-order"}`, created},
	}
	if err := store.Runtime.Write(t.Context(), func(ctx context.Context, tx *sql.Tx) error {
		for _, f := range fakes {
			if _, e := tx.ExecContext(ctx, `INSERT INTO job_run(id,job_kind,status,dedupe_key,payload_json,created_at,updated_at)VALUES(?,'subscription_reconcile','failed',?,?,?,?)`, f.id, f.key, f.payload, f.date, f.date); e != nil {
				return e
			}
		}
		_, e := tx.ExecContext(ctx, `INSERT INTO gap_refresh_receipt(request_key,fingerprint,accepted_count,job_ids_json,created_at) VALUES('abc',?,1,'["malformed-receipt"]',?),(?, ?,1,'["wrong-epoch"]',?)`,
			strings.Repeat("a", 64), created, strings.Repeat("b", 64), strings.Repeat("b", 64), created)
		return e
	}); err != nil {
		t.Fatal(err)
	}
	get := func(path string, v any) {
		t.Helper()
		r := configReq(s, "GET", "/api/v1/"+path, "", c, "")
		if r.Code != 200 || json.Unmarshal(r.Body.Bytes(), v) != nil {
			t.Fatalf("%s: %d %s", path, r.Code, r.Body.String())
		}
	}
	want := map[string]string{gapID: "search", directID: "search", cancelID: "search", batchID: "search", childID: "search", ordinaryID: "system"}
	for _, f := range fakes {
		want[f.id] = "system"
	}
	type row struct{ ID, Function, State string }
	verify := func() {
		t.Helper()
		var summary struct{ Functions map[string]map[string]int }
		get("jobs/summary", &summary)
		statuses := map[string]map[string]int{"search": {}, "system": {}}
		for _, group := range []string{"search", "system"} {
			q := url.Values{"function": {group}, "limit": {"1"}}
			seen := map[string]bool{}
			for i := 0; ; i++ {
				if i > len(want) {
					t.Fatal("nonterminating cursor")
				}
				var page struct {
					Items      []row
					NextCursor *string
				}
				get("jobs?"+q.Encode(), &page)
				for _, item := range page.Items {
					if item.Function != group || want[item.ID] != group || seen[item.ID] {
						t.Fatal("wrong/duplicate category", group, item)
					}
					seen[item.ID] = true
					statuses[group][item.State]++
				}
				if page.NextCursor == nil {
					break
				}
				q.Set("cursor", *page.NextCursor)
			}
			for id, fn := range want {
				if fn != group {
					continue
				}
				if !seen[id] {
					t.Fatal("missing category", group, id)
				}
				var detail row
				get("jobs/"+url.PathEscape(id), &detail)
				if detail.Function != group {
					t.Fatal("detail category", detail, group)
				}
			}
			for st, count := range statuses[group] {
				if summary.Functions[group][st] != count {
					t.Fatal("wrong summary", group, st, summary)
				}
			}
		}
		var track struct{ Items []row }
		get("jobs/track?ids="+url.QueryEscape(gapID+","+childID+","+ordinaryID), &track)
		if len(track.Items) != 3 {
			t.Fatal(track)
		}
		for _, item := range track.Items {
			if item.Function != want[item.ID] {
				t.Fatal("track category", item)
			}
		}
	}
	count := func() int {
		var n int
		if e := store.Runtime.ReadDB().QueryRow("SELECT COUNT(*) FROM job_run").Scan(&n); e != nil {
			t.Fatal(e)
		}
		return n
	}
	snapshot := func() string {
		t.Helper()
		var jobs, receipts string
		db := store.Runtime.ReadDB()
		if err := db.QueryRow(`SELECT json_group_array(json_array(id,job_kind,dedupe_key,payload_json,status,updated_at,attempt,lease_owner,last_error))
			FROM (SELECT * FROM job_run ORDER BY id)`).Scan(&jobs); err != nil {
			t.Fatal(err)
		}
		if err := db.QueryRow(`SELECT json_group_array(json_array(request_key,fingerprint,accepted_count,job_ids_json,created_at))
			FROM (SELECT * FROM gap_refresh_receipt ORDER BY request_key)`).Scan(&receipts); err != nil {
			t.Fatal(err)
		}
		return jobs + receipts
	}
	before := count()
	queued := snapshot()
	verify() // Accepted, no worker has been started.
	if snapshot() != queued {
		t.Fatal("read modified queued jobs or their receipts")
	}
	jc.Start(1, 1)
	if err := jc.Drain(t.Context()); err != nil {
		t.Fatal(err)
	}
	terminal := snapshot()
	verify() // After payload transitions and real history completion.
	if snapshot() != terminal {
		t.Fatal("read modified completed jobs or their receipts")
	}
	var cancelled string
	if err := store.Runtime.ReadDB().QueryRow("SELECT status FROM job_run WHERE id=?", cancelID).Scan(&cancelled); err != nil || cancelled != "cancelled" {
		t.Fatal("cancel fixture did not take tested path", cancelled, err)
	}
	if count() != before {
		t.Fatal("history filters enqueued new work")
	}
	tgCount(t, s, "acquisition_order", 0)
	tgCount(t, s, "transfer_execution", 0)
	tgCount(t, s, "gap_refresh_receipt", 3)
}
