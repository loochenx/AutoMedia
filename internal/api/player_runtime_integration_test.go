package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"automedia/internal/runtime/jobcenter"
	"automedia/internal/runtime/orchestrator"
)

func TestPlayerProtocolStandardSchedulerAndRecovery(t *testing.T) {
	t.Setenv("AUTOMEDIA_AUTH_DISABLED", "false")
	t.Setenv("AUTOMEDIA_ADMIN_USERNAME", "fixture")
	t.Setenv("AUTOMEDIA_ADMIN_PASSWORD", "fixture-only-secret")
	ctx := context.Background()
	s, ds := newAuthFixture(t, t.TempDir())
	defer ds.Close(ctx)
	cookie, csrf := authLoginFixture(t, s, "fixture", "fixture-only-secret", true)
	srv := httptest.NewTLSServer(s.Handler())
	defer srv.Close()
	call := func(m, p, b, a string) (int, string) {
		req, _ := http.NewRequest(m, srv.URL+p, strings.NewReader(b))
		req.Header.Set("Content-Type", "application/json")
		if a == "admin" {
			req.AddCookie(cookie)
			req.Header.Set("X-CSRF-Token", csrf)
		} else if a != "" {
			req.Header.Set("Authorization", "Bearer "+a)
		}
		resp, e := srv.Client().Do(req)
		if e != nil {
			t.Error(e)
			return 0, ""
		}
		defer resp.Body.Close()
		var raw json.RawMessage
		_ = json.NewDecoder(resp.Body).Decode(&raw)
		return resp.StatusCode, string(raw)
	}
	must := func(m, p, b, a string, want int) map[string]any {
		t.Helper()
		n, raw := call(m, p, b, a)
		if n != want {
			t.Fatalf("%s %s: %d != %d %s", m, p, n, want, raw)
		}
		var x map[string]any
		_ = json.Unmarshal([]byte(raw), &x)
		return x
	}
	const settings = "/api/v1/player-subscriptions"
	const create = "/api/v1/subscribe/"
	const lookup = "/api/v1/subscribe/media/tmdb:321?season=0"
	count := func(runtime bool, q string, want int) {
		t.Helper()
		db := ds.Core.ReadDB()
		if runtime {
			db = ds.Runtime.ReadDB()
		}
		var n int
		if e := db.QueryRowContext(ctx, q).Scan(&n); e != nil || n != want {
			t.Fatalf("%s: %d want %d: %v", q, n, want, e)
		}
	}
	write := func(runtime bool, q string) {
		t.Helper()
		db := ds.Core
		if runtime {
			db = ds.Runtime
		}
		if e := db.Write(ctx, func(ctx context.Context, tx *sql.Tx) error { _, e := tx.ExecContext(ctx, q); return e }); e != nil {
			t.Fatal(e)
		}
	}
	must("PUT", settings, `{"enabled":true,"allowRemove":true,"autoFollow":true}`, "admin", 200)
	dev := must("POST", settings+"/devices", `{"username":"test-player"}`, "admin", 200)
	login := func(d map[string]any) string {
		b, _ := json.Marshal(map[string]any{"username": d["username"], "password": d["password"]})
		return must("POST", "/api/v1/login/access-token", string(b), "", 200)["access_token"].(string)
	}
	tok := login(dev)
	write(false, `INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:321','tv',321,'Synthetic known','x');
 INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES('ep0','tv:321',0,1,'2020-01-01'),('ep1','tv:321',1,1,'2020-01-01');
 INSERT INTO work_external_anchor(id,primary_work_id,provider,external_id,mapped_season,created_at,updated_at) VALUES('anchor','tv:321','tmdb_alias','555',0,'x','x');
 INSERT INTO episode_redirect(id,anchor_id,alias_provider,alias_external_id,alias_season,alias_episode,canonical_episode_id,updated_at) VALUES('red','anchor','tmdb_alias','555',1,1,'ep0','x');`)
	const body = `{"media_source":"themoviedb","media_id":"321","name":"Known","type":"电视剧","season":0}`
	const alias = `{"media_source":"themoviedb","media_id":"555","name":"Alias","type":"电视剧","season":1}`
	// Failure of runtime projection cannot fake a runtime job, but exact core
	// command survives and is projected once on the next idempotent submission.
	write(true, `CREATE TRIGGER fail_player_receipt BEFORE INSERT ON job_run WHEN NEW.job_kind='player_subscription_change' BEGIN SELECT RAISE(ABORT,'fixture');END;`)
	first := must("POST", create, body, tok, 200)["data"].(map[string]any)
	if first["subscriptionStatus"] != "active" {
		t.Fatal(first)
	}
	count(false, "SELECT count(*) FROM player_command WHERE projected=0", 1)
	count(true, "SELECT count(*) FROM job_run", 0)
	write(true, "DROP TRIGGER fail_player_receipt")
	aliasResult := must("POST", create, alias, tok, 200)["data"].(map[string]any)
	if aliasResult["id"] != first["id"] || aliasResult["receiptId"] != first["receiptId"] {
		t.Fatal("alias did not preserve identity", aliasResult)
	}
	count(false, "SELECT count(*) FROM player_command WHERE projected=1", 1)
	count(true, "SELECT count(*) FROM job_run WHERE job_kind='player_subscription_change'", 1)
	// Concurrent replays of exact same ownership and scope are one receipt.
	var wg sync.WaitGroup
	for i := 0; i < 4; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			n, _ := call("POST", create, body, tok)
			if n != 200 {
				t.Error(n)
			}
		}()
	}
	wg.Wait()
	count(false, "SELECT count(*) FROM subscription", 1)
	count(false, "SELECT count(*) FROM player_command", 1)
	must("POST", create, `{"media_source":"themoviedb","media_id":"321","name":"Conflict","type":"电影"}`, tok, 409)
	must("POST", create, `{"media_source":"themoviedb","media_id":"999","name":"Unknown specials","type":"电视剧","season":0}`, tok, 409)
	must("DELETE", "/api/v1/subscribe/media/tmdb:321", "", tok, 409)
	must("GET", "/api/v1/subscribe/media/tmdb:321?season=0&season=1", "", tok, 422)
	// Real standard scheduler selects the active declaration (never uses a
	// player-only fake acquisition job). Hold workers; cancel then restore.
	jc := jobcenter.New(jobcenter.DefaultConfig())
	orch := orchestrator.New(ds, jc, nil, nil, orchestrator.Config{ShadowMode: true})
	oldJob, n, e := orch.EnqueueSweepAllWithSource(ctx, "manual")
	if e != nil || n != 1 {
		t.Fatal(oldJob, n, e)
	}
	must("DELETE", lookup, "", tok, 200)
	must("POST", create, body, tok, 200)
	jc.Start(1, 1)
	defer jc.Drain(ctx)
	wait := func(id, want string) {
		t.Helper()
		deadline := time.Now().Add(3 * time.Second)
		var status string
		for time.Now().Before(deadline) {
			_ = ds.Runtime.ReadDB().QueryRowContext(ctx, `SELECT status FROM job_run WHERE id=?`, id).Scan(&status)
			if status == want {
				return
			}
			time.Sleep(15 * time.Millisecond)
		}
		t.Fatalf("%s %s != %s", id, status, want)
	}
	wait(oldJob, "cancelled")
	nextJob, n, e := orch.EnqueueSweepAllWithSource(ctx, "manual")
	if e != nil || n != 1 {
		t.Fatal(nextJob, n, e)
	}
	wait(nextJob, "succeeded")
	count(true, "SELECT count(*) FROM job_run WHERE job_kind='subscription_reconcile' AND status='succeeded'", 1)
	count(true, "SELECT count(*) FROM transfer_execution", 0)
	// Credential rotation revokes every former token AND pauses owned work.
	rot := must("POST", settings+"/devices/"+dev["id"].(string)+"/rotate", "", "admin", 200)
	must("GET", lookup, "", tok, 401)
	newTok := login(rot)
	count(false, "SELECT count(*) FROM subscription WHERE status='paused'", 1)
	_, n, e = orch.EnqueueSweepAllWithSource(ctx, "manual")
	if e != nil || n != 0 {
		t.Fatal("paused auto-follow was scheduled", n, e)
	}
	must("DELETE", lookup, "", newTok, 200)
	// A persistent failure on session revocation cannot report success.
	write(false, `CREATE TRIGGER fail_player_revoke BEFORE DELETE ON player_session BEGIN SELECT RAISE(ABORT,'fixture'); END;`)
	must("DELETE", settings+"/sessions", "", "admin", 503)
	must("GET", lookup, "", newTok, 200)
	write(false, "DROP TRIGGER fail_player_revoke")
	must("DELETE", settings+"/sessions", "", "admin", 200)
	must("GET", lookup, "", newTok, 401)
	verifyAuthSession(t, s, cookie, csrf, true)
}
