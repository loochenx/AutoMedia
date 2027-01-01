package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"automedia/internal/adapter/feedsource"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/runtime/orchestrator"
)

func TestPlayerTLSCancellationDuringFederatedRead(t *testing.T) {
	for _, action := range []string{"cancel_restore", "disable", "rotate", "revoke"} {
		t.Run(action, func(t *testing.T) {
			t.Setenv("AUTOMEDIA_AUTH_DISABLED", "false")
			t.Setenv("AUTOMEDIA_ADMIN_USERNAME", "fixture")
			t.Setenv("AUTOMEDIA_ADMIN_PASSWORD", "fixture-only-secret")
			ctx := context.Background()
			s, ds := newAuthFixture(t, t.TempDir())
			defer ds.Close(ctx)
			cookie, csrf := authLoginFixture(t, s, "fixture", "fixture-only-secret", true)
			srv := httptest.NewTLSServer(s.Handler())
			defer srv.Close()
			call := func(m, p, b, auth string, want int) map[string]any {
				t.Helper()
				req, _ := http.NewRequest(m, srv.URL+p, strings.NewReader(b))
				req.Header.Set("Content-Type", "application/json")
				if auth == "admin" {
					req.AddCookie(cookie)
					req.Header.Set("X-CSRF-Token", csrf)
				} else if auth != "" {
					req.Header.Set("Authorization", "Bearer "+auth)
				}
				c, cancel := context.WithTimeout(ctx, 3*time.Second)
				defer cancel()
				resp, e := srv.Client().Do(req.WithContext(c))
				if e != nil {
					t.Fatal(e)
				}
				defer resp.Body.Close()
				var raw json.RawMessage
				_ = json.NewDecoder(resp.Body).Decode(&raw)
				if resp.StatusCode != want {
					t.Fatalf("%s %s: %d != %d %s", m, p, resp.StatusCode, want, raw)
				}
				var out map[string]any
				_ = json.Unmarshal(raw, &out)
				return out
			}
			const setting = "/api/v1/player-subscriptions"
			call("PUT", setting, `{"enabled":true,"allowRemove":true,"autoFollow":true}`, "admin", 200)
			dev := call("POST", setting+"/devices", `{"username":"device-test"}`, "admin", 200)
			b, _ := json.Marshal(map[string]any{"username": dev["username"], "password": dev["password"]})
			token := call("POST", "/api/v1/login/access-token", string(b), "", 200)["access_token"].(string)
			if e := ds.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
				_, e := tx.ExecContext(c, `INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:42','tv',42,'Fixture Show','x');
  INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES('ep','tv:42',1,1,'2020-01-01')`)
				return e
			}); e != nil {
				t.Fatal(e)
			}
			body := `{"media_source":"themoviedb","media_id":"42","name":"Fixture Show","type":"电视剧","season":1}`
			path := "/api/v1/subscribe/media/tmdb:42?season=1"
			call("POST", "/api/v1/subscribe/", body, token, 200)
			firstEntered, firstRelease := make(chan struct{}), make(chan struct{})
			var once sync.Once
			var first, second atomic.Int32
			feed := func(w http.ResponseWriter) {
				w.Header().Set("Content-Type", "application/rss+xml")
				_, _ = w.Write([]byte(`<rss><channel><title>Fixture</title><item><title>Fixture Show S01E01</title><link>code115://synthetic-fixture</link></item></channel></rss>`))
			}
			a := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if first.Add(1) == 1 {
					close(firstEntered)
					<-firstRelease
				}
				feed(w)
			}))
			defer a.Close()
			defer once.Do(func() { close(firstRelease) })
			secondSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { second.Add(1); feed(w) }))
			defer secondSrv.Close()
			for k, url := range map[string]string{"a": a.URL, "b": secondSrv.URL} {
				raw, _ := json.Marshal(feedsource.Source{ID: k, Kind: "rss", Name: k, Address: url, Enabled: true})
				if e := ds.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
					_, e := tx.ExecContext(c, `INSERT INTO app_config(section,key,value_json,updated_at) VALUES('external_sources',?,?,?)`, k, string(raw), "fixture")
					return e
				}); e != nil {
					t.Fatal(e)
				}
			}
			jc := jobcenter.New(jobcenter.DefaultConfig())
			jc.Start(1, 1)
			defer func() { once.Do(func() { close(firstRelease) }); jc.Drain(ctx) }()
			// No actual acquisition transport or playback, only two local RSS mocks.
			orch := orchestrator.New(ds, jc, nil, nil, orchestrator.Config{ShadowMode: true})
			var sub string
			if e := ds.Core.ReadDB().QueryRow("SELECT id FROM subscription").Scan(&sub); e != nil {
				t.Fatal(e)
			}
			id, e := orch.EnqueueReconcile(ctx, sub, jobcenter.LaneUnattended, "manual")
			if e != nil {
				t.Fatal(e)
			}
			select {
			case <-firstEntered:
			case <-time.After(5 * time.Second):
				once.Do(func() { close(firstRelease) })
				t.Fatal("first source not reached")
			}
			switch action {
			case "cancel_restore":
				call("DELETE", path, "", token, 200)
				call("POST", "/api/v1/subscribe/", body, token, 200)
			case "disable":
				call("PUT", setting, `{"enabled":false,"allowRemove":false,"autoFollow":false}`, "admin", 200)
				call("GET", path, "", token, 401)
			case "rotate":
				call("POST", setting+"/devices/"+dev["id"].(string)+"/rotate", "", "admin", 200)
				call("GET", path, "", token, 401)
			case "revoke":
				call("DELETE", setting+"/sessions", "", "admin", 200)
				call("GET", path, "", token, 401)
			}
			once.Do(func() { close(firstRelease) })
			wait := func(j, want string) {
				t.Helper()
				deadline := time.Now().Add(3 * time.Second)
				var st string
				for time.Now().Before(deadline) {
					_ = ds.Runtime.ReadDB().QueryRow("SELECT status FROM job_run WHERE id=?", j).Scan(&st)
					if st == want {
						return
					}
					time.Sleep(10 * time.Millisecond)
				}
				t.Fatal(j, st, want)
			}
			wait(id, "cancelled")
			if second.Load() != 0 {
				t.Fatal("stale job contacted another provider", second.Load())
			}
			verifyAuthSession(t, s, cookie, csrf, true)
			if action == "cancel_restore" {
				id, e = orch.EnqueueReconcile(ctx, sub, jobcenter.LaneUnattended, "manual")
				if e != nil {
					t.Fatal(e)
				}
				wait(id, "succeeded")
				if second.Load() != 1 {
					t.Fatal("new declaration did not execute a new lookup", second.Load())
				}
			}
		})
	}
}
