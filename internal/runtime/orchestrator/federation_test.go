package orchestrator

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"automedia/internal/adapter/pansou"
	"automedia/internal/resourcehealth"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/storage/db"
)

func seedFeed(t *testing.T, o *Orchestrator, id, kind, address string, enabled bool) {
	t.Helper()
	raw, _ := json.Marshal(map[string]any{"id": id, "kind": kind, "name": id, "address": address, "enabled": enabled})
	if e := o.store.Core.Write(context.Background(), func(c context.Context, tx *sql.Tx) error {
		_, e := tx.Exec("INSERT INTO app_config(section,key,value_json,updated_at) VALUES('external_sources',?,?, 'x')", id, string(raw))
		return e
	}); e != nil {
		t.Fatal(e)
	}
}
func awaitRun(t *testing.T, o *Orchestrator, id string, out any) string {
	t.Helper()
	for end := time.Now().Add(5 * time.Second); time.Now().Before(end); time.Sleep(time.Millisecond * 10) {
		var st, raw string
		if e := o.store.Runtime.ReadDB().QueryRow("SELECT status,payload_json FROM job_run WHERE id=?", id).Scan(&st, &raw); e != nil {
			t.Fatal(e)
		}
		if st == "succeeded" || st == "failed" || st == "cancelled" {
			if out != nil {
				if e := json.Unmarshal([]byte(raw), out); e != nil {
					t.Fatal(e)
				}
			}
			return st
		}
	}
	t.Fatal("timeout", id)
	return ""
}
func exampleFeed(w http.ResponseWriter, title string, links ...string) {
	fmt.Fprint(w, "<rss><channel>")
	for i, l := range links {
		fmt.Fprintf(w, "<item><title>%s S01E01 %s</title><link>%s</link></item>", title, []string{"720p AVC", "2160p HEVC"}[i%2], l)
	}
	fmt.Fprint(w, "</channel></rss>")
}
func TestSingleEnabledFeedAutoChaseNoPanSou(t *testing.T) {
	for _, kind := range []string{"rss", "torznab"} {
		t.Run(kind, func(t *testing.T) {
			o, f := setupDelivery(t)
			var calls atomic.Int32
			endpoint := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				if kind == "torznab" && (r.URL.Query().Get("t") != "search" || r.URL.Query().Get("q") != "测试剧") {
					t.Error("torznab query parameters wrong")
				}
				exampleFeed(w, "测试剧", "code115://feed-dead", "code115://feed-valid")
			}))
			defer endpoint.Close()
			disabled := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { t.Error("disabled source contacted") }))
			defer disabled.Close()
			seedFeed(t, o, "enabled", kind, endpoint.URL, true)
			seedFeed(t, o, "disabled", "rss", disabled.URL, false)
			if e := o.store.Runtime.Write(context.Background(), func(c context.Context, tx *sql.Tx) error {
				return resourcehealth.MarkDead(c, tx, "code115://feed-dead", "pansou_dead")
			}); e != nil {
				t.Fatal(e)
			}
			job, e := o.EnqueueReconcile(context.Background(), "sub", jobcenter.LaneExpress, "manual")
			if e != nil {
				t.Fatal(e)
			}
			var res ReconcileSummary
			if st := awaitRun(t, o, job, &res); st != "succeeded" || res.DeliveredCount != 1 || res.DeadHits != 1 || res.PanSouHits != 0 {
				t.Fatalf("state=%s summary=%+v", st, res)
			}
			f.mu.Lock()
			defer f.mu.Unlock()
			if calls.Load() != 1 || !slices.Equal(f.acquiredURLs, []string{"code115://feed-valid"}) {
				t.Fatalf("requests=%d acquired=%v", calls.Load(), f.acquiredURLs)
			}
			var n int
			if e = o.store.Runtime.ReadDB().QueryRow("SELECT count(*) FROM discovered_resource WHERE provider=?", kind).Scan(&n); e != nil || n != 2 {
				t.Fatal(n, e)
			}
		})
	}
}
func TestSourcePartialFailureProtectionAndRestart(t *testing.T) {
	for _, status := range []int{500, 429, 405} {
		t.Run(fmt.Sprint(status), func(t *testing.T) {
			o, f := setupDelivery(t)
			var badCalls, goodCalls atomic.Int32
			bad := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { badCalls.Add(1); w.WriteHeader(status) }))
			defer bad.Close()
			good := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				goodCalls.Add(1)
				exampleFeed(w, "测试剧", "code115://good")
			}))
			defer good.Close()
			seedFeed(t, o, "a", "rss", bad.URL, true)
			seedFeed(t, o, "b", "torznab", good.URL, true)
			id, e := o.EnqueueReconcile(context.Background(), "sub", jobcenter.LaneExpress, "manual")
			if e != nil {
				t.Fatal(e)
			}
			var res ReconcileSummary
			st := awaitRun(t, o, id, &res)
			if status == 500 {
				if st != "succeeded" || len(f.acquiredURLs) != 1 || goodCalls.Load() != 1 || len(res.SourceResults) < 2 {
					t.Fatalf("%s %v %+v", st, f.acquiredURLs, res)
				}
				return
			}
			if st != "failed" || badCalls.Load() != 1 || goodCalls.Load() != 0 || len(f.acquiredURLs) != 0 {
				t.Fatalf("%s %d %d %v", st, badCalls.Load(), goodCalls.Load(), f.acquiredURLs)
			}
			rebuilt := New(o.store, o.jc, nil, nil, o.cfg)
			rebuilt.SetDelivery(o.getDelivery())
			id, e = rebuilt.EnqueueReconcile(context.Background(), "sub", jobcenter.LaneExpress, "manual")
			if e != nil {
				t.Fatal(e)
			}
			if st = awaitRun(t, rebuilt, id, &res); st != "failed" || badCalls.Load() != 1 || goodCalls.Load() != 0 || len(f.acquiredURLs) != 0 {
				t.Fatalf("restarted %s %d %d %v", st, badCalls.Load(), goodCalls.Load(), f.acquiredURLs)
			}
			var n int
			if e = o.store.Runtime.ReadDB().QueryRow("SELECT count(*) FROM link_negative_cache").Scan(&n); e != nil || n != 0 {
				t.Fatalf("poisoned links %d %v", n, e)
			}
		})
	}
}

func TestRefreshFairCursorAcrossCloseAndReopen(t *testing.T) {
	ctx := context.Background()
	dir := t.TempDir()
	ds, e := db.OpenDualStore(ctx, dir)
	if e != nil {
		t.Fatal(e)
	}
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		fmt.Fprint(w, "<rss><channel></channel></rss>")
	}))
	defer srv.Close()
	jc := jobcenter.New(jobcenter.DefaultConfig()) // no worker until concurrent admission completes
	o := New(ds, jc, nil, nil, Config{ShadowMode: true})
	seedFeed(t, o, "enabled", "rss", srv.URL, true)
	if e = ds.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		for i := 0; i < 7; i++ {
			w, s := fmt.Sprintf("tv:%d", i+1), fmt.Sprintf("s%d", i)
			if _, e := tx.Exec("INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES(?,'tv',?,?, 'x')", w, i+1, s); e != nil {
				return e
			}
			if _, e := tx.Exec("INSERT INTO subscription(id,work_id,status,created_at,updated_at) VALUES(?,?,'active','x',?)", s, w, s); e != nil {
				return e
			}
		}
		_, e := tx.Exec("INSERT INTO app_config(section,key,value_json,updated_at) VALUES('operation_schedule','resource.refresh','{\"enabled\":true,\"cron\":\"*/15 * * * *\"}','x'),('operation_schedule','subscription.reconcile','{\"enabled\":false,\"cron\":\"*/15 * * * *\"}','x')")
		return e
	}); e != nil {
		t.Fatal(e)
	}
	var ids [8]string
	var wg sync.WaitGroup
	for i := range ids {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			id, n, e := o.EnqueuePrewarmBatch(ctx, 5, "manual")
			if e != nil || n != 5 {
				t.Error(id, n, e)
			}
			ids[i] = id
		}(i)
	}
	wg.Wait()
	for _, id := range ids {
		if id == "" || id != ids[0] {
			t.Fatalf("duplicated batch %v", ids)
		}
	}
	jc.Start(1, 1)
	var a refreshBatch
	if st := awaitRun(t, o, ids[0], &a); st != "succeeded" || a.Succeeded != 5 {
		t.Fatalf("first %s %+v", st, a)
	}
	if e = jc.Drain(ctx); e != nil {
		t.Fatal(e)
	}
	if e = ds.Close(ctx); e != nil {
		t.Fatal(e)
	}
	ds, e = db.OpenDualStore(ctx, dir)
	if e != nil {
		t.Fatal(e)
	}
	defer ds.Close(ctx)
	jc = jobcenter.New(jobcenter.DefaultConfig())
	jc.Start(1, 1)
	defer jc.Drain(ctx)
	o = New(ds, jc, nil, nil, Config{ShadowMode: true})
	if e = ds.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.Exec("UPDATE subscription SET updated_at='latest' WHERE id='s0'")
		return e
	}); e != nil {
		t.Fatal(e)
	}
	slot := "2027-01-01T00:15:00Z"
	id, n, e := o.enqueueRefreshBatch(ctx, 5, "scheduled", slot)
	if e != nil || n != 5 {
		t.Fatal(id, n, e)
	}
	var b refreshBatch
	if st := awaitRun(t, o, id, &b); st != "succeeded" || b.Succeeded != 5 {
		t.Fatalf("second %s %+v", st, b)
	}
	unique := map[string]bool{}
	for _, r := range append(a.Items, b.Items...) {
		unique[r.SubscriptionID] = true
	}
	if len(unique) != 7 || b.Items[0].SubscriptionID != "s5" || b.Items[1].SubscriptionID != "s6" || calls.Load() != 1 {
		t.Fatalf("coverage %v calls=%d second=%+v", unique, calls.Load(), b.Items)
	}
	// Archived cursor/active membership changes must not break keyset traversal.
	if e = ds.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.Exec("UPDATE subscription SET status='archived' WHERE id='s2'; INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:8','tv',8,'s7','x'); INSERT INTO subscription(id,work_id,status,created_at,updated_at) VALUES('s7','tv:8','active','x','x')")
		return e
	}); e != nil {
		t.Fatal(e)
	}
	third, _, e := o.EnqueuePrewarmBatch(ctx, 5, "manual")
	if e != nil {
		t.Fatal(e)
	}
	var c refreshBatch
	if st := awaitRun(t, o, third, &c); st != "succeeded" || c.Items[4].SubscriptionID != "s7" {
		t.Fatalf("third %s %+v", st, c)
	}
	// A completed scheduled minute stays deduplicated even if later manual batch ran.
	replay, _, e := o.enqueueRefreshBatch(ctx, 5, "scheduled", slot)
	if e != nil || replay != id {
		t.Fatal("scheduled duplicate", replay, id, e)
	}
	var nOrders, nAssets int
	if e = ds.Runtime.ReadDB().QueryRow("SELECT COUNT(*) FROM acquisition_order").Scan(&nOrders); e != nil {
		t.Fatal(e)
	}
	if e = ds.Core.ReadDB().QueryRow("SELECT COUNT(*) FROM media_asset").Scan(&nAssets); e != nil || nOrders != 0 || nAssets != 0 {
		t.Fatalf("prewarm wrote orders/assets %d %d %v", nOrders, nAssets, e)
	}
}
func TestLocalAuthorizedTGOnly(t *testing.T) {
	o, f := setupDelivery(t)
	o.SetTelegramCatalog(func(ctx context.Context, title string) ([]pansou.ResourceHit, bool, error) {
		return []pansou.ResourceHit{{Provider: "telegram", Source: "tg:@fixture", SourceID: "channel1", SourceBinding: "fake-owner", Title: "测试剧 S01E01", Link: "code115://tg-local", LinkType: "pan115_share"}}, true, nil
	})
	id, e := o.EnqueueReconcile(context.Background(), "sub", jobcenter.LaneExpress, "manual")
	if e != nil {
		t.Fatal(e)
	}
	var res ReconcileSummary
	if st := awaitRun(t, o, id, &res); st != "succeeded" || res.DeliveredCount != 1 || !slices.Equal(f.acquiredURLs, []string{"code115://tg-local"}) {
		t.Fatal(st, res, f.acquiredURLs)
	}
}
