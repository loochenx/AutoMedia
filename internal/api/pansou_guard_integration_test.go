package api

import (
	"context"
	"database/sql"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"automedia/internal/adapter/feedsource"
	"automedia/internal/adapter/pansou"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/runtime/orchestrator"
	"automedia/internal/storage/db"
)

func seedPanSouGuardFixture(t *testing.T, d *db.DualStore) {
	t.Helper()
	ctx := context.Background()
	if e := d.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.Exec(`INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:91','tv',91,'Fixture work','x');
  INSERT INTO media_episode(id,work_id,season_number,episode_number,title,air_date) VALUES('tv:91:S01E01','tv:91',1,1,'Fixture episode','2020-01-01');
  INSERT INTO subscription(id,work_id,status,created_at,updated_at) VALUES('fixture-sub','tv:91','active','x','x')`)
		return e
	}); e != nil {
		t.Fatal(e)
	}
	if e := d.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.Exec(`INSERT INTO discovered_resource(id,work_id,work_title,subscription_id,title,share_url,access_code,link_type,provider,source_name,matched,blocked,resolve_reason,coverage_label,link_state,published_at,checked_at,created_at,updated_at) VALUES('fixture-res','tv:91','Fixture work','fixture-sub','Fixture episode','code115://fixture-share','','pan115_share','pansou','fixture',1,0,'matched','S01E01','unchecked','now','','now','now')`)
		return e
	}); e != nil {
		t.Fatal(e)
	}
}

type guardRoute struct {
	method, path, body string
	expected           int
}

var panGuardRoutes = []guardRoute{
	{"POST", "/api/v1/resources/check", `{"resourceId":"fixture-res"}`, 502},
	{"POST", "/api/v1/resources/recheck-permanent", `{"resourceId":"fixture-res"}`, 502},
	{"POST", "/api/v1/tasks/tv:91:S01E01/candidates/refresh", "{}", 502},
	{"POST", "/api/v1/tasks/tv:91:S01E01/candidates/check", "{}", 502},
	{"POST", "/api/v1/settings/test/pansou", "{}", 200},
	{"GET", "/api/v1/dashboard", "", 200},
}

func assertPanGuardResponse(t *testing.T, w *httptest.ResponseRecorder, route guardRoute) {
	t.Helper()
	if w.Code != route.expected {
		t.Fatalf("%s -> %d %s", route.path, w.Code, w.Body.String())
	}
	if strings.HasSuffix(route.path, "dashboard") {
		if !strings.Contains(w.Body.String(), `"errorCode":"source_protected"`) {
			t.Fatal(w.Body.String())
		}
	} else if !strings.Contains(w.Body.String(), "已暂停来源请求") {
		t.Fatalf("%s: %s", route.path, w.Body.String())
	}
}
func assertPanFence(t *testing.T, d *db.DualStore, binding string) {
	t.Helper()
	var until int64
	var b string
	if e := d.Runtime.ReadDB().QueryRow("SELECT retry_after,binding FROM source_poll_state WHERE source_key='global'").Scan(&until, &b); e != nil || until-time.Now().Unix() < 14390 || b != binding {
		t.Fatalf("missing durable shared protect: %d %v", until, e)
	}
	if e := d.Runtime.ReadDB().QueryRow("SELECT retry_after,binding FROM source_poll_state WHERE source_key='pansou'").Scan(&until, &b); e != nil || until-time.Now().Unix() < 14390 || b != binding {
		t.Fatalf("missing account-bound protect: %d %v", until, e)
	}
	var state string
	var negatives int
	if e := d.Runtime.ReadDB().QueryRow("SELECT link_state FROM discovered_resource WHERE id='fixture-res'").Scan(&state); e != nil || state != "unchecked" {
		t.Fatal(state, e)
	}
	if e := d.Runtime.ReadDB().QueryRow("SELECT count(*) FROM link_negative_cache").Scan(&negatives); e != nil || negatives != 0 {
		t.Fatal(negatives, e)
	}
}
func TestEachManualPanSouRouteSharesProtectionAndLocalBrowsing(t *testing.T) {
	for _, first := range panGuardRoutes {
		t.Run(first.path, func(t *testing.T) {
			s, d, c, csrf := settingsHTTP(t)
			seedPanSouGuardFixture(t, d)
			var calls, fallbackCalls atomic.Int32
			ps := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				w.Header().Set("Retry-After", "14400")
				// Exercise actual 429 on check/refresh paths, 405 and explicit CAPTCHA
				// where practical, including the configuration and dashboard health RPC.
				if first.path == "/api/v1/settings/test/pansou" {
					w.WriteHeader(405)
					return
				}
				if first.path == "/api/v1/dashboard" {
					w.WriteHeader(503)
					fmt.Fprint(w, "<html>CAPTCHA verification required</html>")
					return
				}
				w.WriteHeader(429)
			}))
			defer ps.Close()
			alternative := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				fallbackCalls.Add(1)
				fmt.Fprint(w, "<rss><channel/></rss>")
			}))
			defer alternative.Close()
			client := pansou.NewClient(pansou.Config{BaseURL: ps.URL, Token: "fixture-token"})
			s.AttachClients(nil, client)
			// Without a scheduler, authenticated settings/manual API still uses the
			// exact same scope that a scheduler attached later must observe.
			w := configReq(s, first.method, first.path, first.body, c, csrf)
			assertPanGuardResponse(t, w, first)
			if calls.Load() != 1 {
				t.Fatal("initial expected request", calls.Load())
			}
			assertPanFence(t, d, client.BindingDigest())
			j := jobcenter.New(jobcenter.DefaultConfig())
			j.Start(1, 1)
			defer j.Drain(context.Background())
			o := orchestrator.New(d, j, client, nil, orchestrator.Config{ShadowMode: true})
			s.AttachOrchestrator(o)
			for _, route := range panGuardRoutes {
				assertPanGuardResponse(t, configReq(s, route.method, route.path, route.body, c, csrf), route)
			}
			// A different explicitly supplied draft endpoint may not tunnel around the global fence.
			draft := fmt.Sprintf(`{"pansouAPIAddress":%q,"pansouToken":"other-fixture"}`, alternative.URL)
			assertPanGuardResponse(t, configReq(s, "POST", "/api/v1/settings/test/pansou", draft, c, csrf), guardRoute{expected: 200, path: "settings"})
			if _, e := o.ProbeExternalSource(context.Background(), feedsource.Source{Kind: "rss", Address: alternative.URL, ID: "fallback", Enabled: true}); e == nil {
				t.Fatal("external probe escaped fence")
			}
			scheduled, e := o.EnqueueReconcile(context.Background(), "fixture-sub", jobcenter.LaneUnattended, "scheduled")
			if e != nil {
				t.Fatal(e)
			}
			if state := waitPanGuardJob(t, d, scheduled); state != "failed" {
				t.Fatal("scheduled lookup bypassed protection", state)
			}

			// A normal user request to view resources/candidates still reads local data.
			for _, path := range []string{"/api/v1/resources", "/api/v1/tasks/tv:91:S01E01/candidates"} {
				if w := configReq(s, "GET", path, "", c, csrf); w.Code != 200 || !strings.Contains(w.Body.String(), "fixture-res") {
					t.Fatalf("local browsing blocked: %s %d %s", path, w.Code, w.Body.String())
				}
			}
			unauth := configReq(s, "POST", "/api/v1/resources/check", `{"resourceId":"fixture-res"}`, nil, "")
			if unauth.Code != 401 {
				t.Fatal("unauthenticated gate altered", unauth.Code)
			}
			if calls.Load() != 1 || fallbackCalls.Load() != 0 {
				t.Fatal("later network requests", calls.Load(), fallbackCalls.Load())
			}
		})
	}
}
func TestAutomaticPanSouProtectionStopsManualAfterCloseAndReopen(t *testing.T) {
	ctx := context.Background()
	dir := t.TempDir()
	s, d := newAuthFixture(t, dir)
	seedPanSouGuardFixture(t, d)
	var calls atomic.Int32
	ps := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		w.Header().Set("Retry-After", "14400")
		w.WriteHeader(429)
	}))
	defer ps.Close()
	client := pansou.NewClient(pansou.Config{BaseURL: ps.URL, Token: "fixture-token"})
	s.AttachClients(nil, client)
	j := jobcenter.New(jobcenter.DefaultConfig())
	j.Start(1, 1)
	o := orchestrator.New(d, j, client, nil, orchestrator.Config{ShadowMode: true})
	s.AttachOrchestrator(o)
	id, e := o.EnqueueReconcile(ctx, "fixture-sub", jobcenter.LaneUnattended, "scheduled")
	if e != nil {
		t.Fatal(e)
	}
	if st := waitPanGuardJob(t, d, id); st != "failed" || calls.Load() != 1 {
		t.Fatal(st, calls.Load())
	}
	assertPanFence(t, d, client.BindingDigest())
	if e = j.Drain(ctx); e != nil {
		t.Fatal(e)
	}
	if e = d.Close(ctx); e != nil {
		t.Fatal(e)
	}
	s2, d2 := newAuthFixture(t, dir)
	defer d2.Close(ctx)
	s2.AttachClients(nil, client)
	c, csrf := authLoginFixture(t, s2, "automedia", "automedia", false)
	for _, route := range panGuardRoutes {
		assertPanGuardResponse(t, configReq(s2, route.method, route.path, route.body, c, csrf), route)
	}
	assertPanFence(t, d2, client.BindingDigest())
	if calls.Load() != 1 {
		t.Fatal("manual bypass after DB restart", calls.Load())
	}
}
func TestManualPanSouProtectionBeforeConcurrentAutomaticSource(t *testing.T) {
	s, d, c, csrf := settingsHTTP(t)
	seedPanSouGuardFixture(t, d)
	entered := make(chan struct{})
	release := make(chan struct{})
	var psCalls, otherCalls atomic.Int32
	ps := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		psCalls.Add(1)
		close(entered)
		select {
		case <-release:
		case <-r.Context().Done():
		}
		w.Header().Set("Retry-After", "14400")
		w.WriteHeader(429)
	}))
	defer ps.Close()
	other := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { otherCalls.Add(1) }))
	defer other.Close()
	client := pansou.NewClient(pansou.Config{BaseURL: ps.URL})
	s.AttachClients(nil, client)
	done := make(chan *httptest.ResponseRecorder, 1)
	go func() {
		done <- configReq(s, "POST", "/api/v1/resources/check", `{"resourceId":"fixture-res"}`, c, csrf)
	}()
	select {
	case <-entered:
	case <-time.After(3 * time.Second):
		close(release)
		t.Fatal("manual request not started")
	}
	// Independent orchestrator over the same store while API request is in-flight.
	// It must wait for durable provider disposition, not bypass a facade-local mutex.
	o := orchestrator.New(d, nil, client, nil, orchestrator.Config{ShadowMode: true})
	later := make(chan error, 1)
	go func() {
		ctx, cancel := context.WithTimeout(context.Background(), 4*time.Second)
		defer cancel()
		_, e := o.ProbeExternalSource(ctx, feedsource.Source{Kind: "rss", Address: other.URL, ID: "fallback", Enabled: true})
		later <- e
	}()
	time.Sleep(40 * time.Millisecond)
	if otherCalls.Load() != 0 {
		close(release)
		t.Fatal("fallback sent concurrently before first result")
	}
	close(release)
	assertPanGuardResponse(t, <-done, panGuardRoutes[0])
	if e := <-later; e == nil || otherCalls.Load() != 0 || psCalls.Load() != 1 {
		t.Fatal(e, otherCalls.Load(), psCalls.Load())
	}
	assertPanFence(t, d, client.BindingDigest())
}

func waitPanGuardJob(t *testing.T, d *db.DualStore, id string) string {
	t.Helper()
	var st string
	for end := time.Now().Add(4 * time.Second); time.Now().Before(end); time.Sleep(10 * time.Millisecond) {
		if e := d.Runtime.ReadDB().QueryRow("SELECT status FROM job_run WHERE id=?", id).Scan(&st); e != nil {
			t.Fatal(e)
		}
		if st == "failed" || st == "cancelled" || st == "succeeded" {
			return st
		}
	}
	t.Fatal("lookup did not complete", id)
	return ""
}
func TestDraftPanSouHealthProtectionUsesActualBinding(t *testing.T) {
	s, d, c, csrf := settingsHTTP(t)
	seedPanSouGuardFixture(t, d)
	var configured, draftCalls atomic.Int32
	running := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { configured.Add(1) }))
	defer running.Close()
	draft := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		draftCalls.Add(1)
		if r.Header.Get("Authorization") != "Bearer fixture-draft-token" {
			t.Error("incorrect explicit token")
		}
		w.Header().Set("Retry-After", "14400")
		w.WriteHeader(429)
	}))
	defer draft.Close()
	runningClient := pansou.NewClient(pansou.Config{BaseURL: running.URL, Token: "fixture-running-token"})
	s.AttachClients(nil, runningClient)
	body := fmt.Sprintf(`{"pansouAPIAddress":%q,"pansouToken":"fixture-draft-token"}`, draft.URL)
	assertPanGuardResponse(t, configReq(s, "POST", "/api/v1/settings/test/pansou", body, c, csrf), guardRoute{expected: 200, path: "settings"})
	assertPanFence(t, d, pansou.NewClient(pansou.Config{BaseURL: draft.URL, Token: "fixture-draft-token"}).BindingDigest())
	assertPanGuardResponse(t, configReq(s, "GET", "/api/v1/dashboard", "", c, csrf), panGuardRoutes[5])
	if configured.Load() != 0 || draftCalls.Load() != 1 || s.getPansouClient() != runningClient {
		t.Fatal("draft modified runtime or bypassed guard", configured.Load(), draftCalls.Load())
	}
}
func TestPanSouFenceWriteFailureStopsOtherRuntimeFacades(t *testing.T) {
	s, d, c, csrf := settingsHTTP(t)
	seedPanSouGuardFixture(t, d)
	var calls, otherCalls atomic.Int32
	ps := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { calls.Add(1); w.WriteHeader(429) }))
	defer ps.Close()
	other := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { otherCalls.Add(1) }))
	defer other.Close()
	client := pansou.NewClient(pansou.Config{BaseURL: ps.URL})
	s.AttachClients(nil, client)
	if e := d.Runtime.Write(context.Background(), func(ctx context.Context, tx *sql.Tx) error {
		_, e := tx.Exec("CREATE TRIGGER deny_source_protection BEFORE INSERT ON source_poll_state BEGIN SELECT RAISE(ABORT,'fixture'); END")
		return e
	}); e != nil {
		t.Fatal(e)
	}
	assertPanGuardResponse(t, configReq(s, "POST", "/api/v1/resources/check", `{"resourceId":"fixture-res"}`, c, csrf), panGuardRoutes[0])
	// When durable write is unavailable, the in-process fail-closed state is
	// shared even by a facade created after the failed write.
	o := orchestrator.New(d, nil, client, nil, orchestrator.Config{ShadowMode: true})
	if _, e := o.ProbeExternalSource(context.Background(), feedsource.Source{Kind: "rss", Address: other.URL, ID: "other", Enabled: true}); e == nil || calls.Load() != 1 || otherCalls.Load() != 0 {
		t.Fatal(e, calls.Load(), otherCalls.Load())
	}
}
