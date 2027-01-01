package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"net/url"
	"reflect"
	"slices"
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
