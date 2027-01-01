package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestPlayerSubscriptionSettingsHTTPBoundary(t *testing.T) {
	t.Setenv("AUTOMEDIA_AUTH_DISABLED", "false")
	t.Setenv("AUTOMEDIA_ADMIN_USERNAME", "fixture")
	t.Setenv("AUTOMEDIA_ADMIN_PASSWORD", "fixture-only-secret")
	t.Setenv("AUTOMEDIA_PLAYER_TRUSTED_PROXY_IP", "")
	ctx, dir := context.Background(), t.TempDir()
	s, ds := newAuthFixture(t, dir)
	c, csrf := authLoginFixture(t, s, "fixture", "fixture-only-secret", true)
	server := httptest.NewTLSServer(s.Handler())
	defer func() { server.Close(); ds.Close(ctx) }()
	const path = "/api/v1/player-subscriptions"
	request := func(method, endpoint, body string, want int, auth, contentType string) string {
		t.Helper()
		req, e := http.NewRequest(method, server.URL+endpoint, strings.NewReader(body))
		if e != nil {
			t.Fatal(e)
		}
		req.Header.Set("Content-Type", contentType)
		if auth == "admin" {
			req.AddCookie(c)
			req.Header.Set("X-CSRF-Token", csrf)
		} else if auth != "" {
			req.Header.Set("Authorization", "Bearer "+auth)
		}
		resp, e := server.Client().Do(req)
		if e != nil {
			t.Fatal(e)
		}
		defer resp.Body.Close()
		out, e := io.ReadAll(resp.Body)
		if e != nil {
			t.Fatal(e)
		}
		if resp.StatusCode != want {
			t.Fatalf("%s %s: wanted %d got %d %s", method, endpoint, want, resp.StatusCode, out)
		}
		if endpoint == "/api/v1/login/access-token" && resp.Header.Get("Set-Cookie") != "" {
			t.Fatal("player login issued console cookie")
		}
		return string(out)
	}
	req := func(m, p, b string, w int, a string) string { return request(m, p, b, w, a, "application/json") }
	write := func(q string, args ...any) {
		t.Helper()
		if e := ds.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error { _, e := tx.ExecContext(ctx, q, args...); return e }); e != nil {
			t.Fatal(e)
		}
	}
	count := func(q string, want int) {
		t.Helper()
		var n int
		if e := ds.Core.ReadDB().QueryRowContext(ctx, q).Scan(&n); e != nil || n != want {
			t.Fatalf("%s: %d expected %d %v", q, n, want, e)
		}
	}
	decode := func(raw string) map[string]any {
		t.Helper()
		var m map[string]any
		if e := json.Unmarshal([]byte(raw), &m); e != nil {
			t.Fatal(e)
		}
		return m
	}
	write(`INSERT INTO app_config(section,key,value_json,updated_at) VALUES ('player_subscriptions','settings','{"enabled":true,"allowRemove":true,"name":"kept"}','legacy')`)
	state := decode(req("GET", path, "", 200, "admin"))
	if state["runtimeStatus"] != "disabled" || state["enabled"] != false || state["storedEnabled"] != true {
		t.Fatal(state)
	}
	req("POST", "/api/v1/login/access-token", `{"username":"fixture","password":"fixture-only-secret"}`, 401, "")
	req("PUT", path, `{"enabled":true,"allowRemove":true,"autoFollow":false}`, 200, "admin")
	dev := decode(req("POST", path+"/devices", `{"username":"player-one"}`, 200, "admin"))
	dev2 := decode(req("POST", path+"/devices", `{"username":"player-two"}`, 200, "admin"))
	login := func(d map[string]any) string {
		b, _ := json.Marshal(map[string]any{"username": d["username"], "password": d["password"]})
		return decode(req("POST", "/api/v1/login/access-token", string(b), 200, ""))["access_token"].(string)
	}
	tok, tok2 := login(dev), login(dev2)
	tokenForm := decode(request("POST", "/api/v1/login/access-token", "username=player-one&password="+dev["password"].(string), 200, "", "application/x-www-form-urlencoded"))["access_token"].(string)
	if tok == tokenForm {
		t.Fatal("reused token")
	}
	var stored string
	if e := ds.Core.ReadDB().QueryRowContext(ctx, `SELECT token_sha256 FROM player_session WHERE token_sha256=?`, playerHash(tok)).Scan(&stored); e != nil || stored == tok {
		t.Fatal("token not hashed", e)
	}
	req("GET", path, "", 401, tok)
	req("GET", "/api/v1/subscribe/user/player-one", "", 401, "admin")
	req("GET", "/api/v1/subscribe/user/player-two", "", 200, tok)
	payload := `{"media_source":"themoviedb","media_id":"1234","tmdbid":1234,"name":"Synthetic","type":"电视剧","season":1,"year":"2026"}`
	lookup := "/api/v1/subscribe/media/tmdb:1234?season=1"
	create := func(token string) map[string]any {
		return decode(req("POST", "/api/v1/subscribe/", payload, 200, token))["data"].(map[string]any)
	}
	first := create(tok)
	if first["subscriptionStatus"] != "paused" {
		t.Fatal(first)
	}
	if second := create(tok); second["id"] != first["id"] {
		t.Fatal("id changed")
	}
	count("SELECT count(*) FROM subscription", 1)
	count("SELECT count(*) FROM player_command", 1)
	var runtimeCount int
	if e := ds.Runtime.ReadDB().QueryRowContext(ctx, `SELECT count(*) FROM job_run WHERE job_kind='player_subscription_change' AND status='succeeded'`).Scan(&runtimeCount); e != nil || runtimeCount != 1 {
		t.Fatal(runtimeCount, e)
	}
	if e := ds.Runtime.ReadDB().QueryRowContext(ctx, `SELECT count(*) FROM acquisition_order`).Scan(&runtimeCount); e != nil || runtimeCount != 0 {
		t.Fatal("unexpected acquisition", e)
	}
	req("POST", "/api/v1/subscribe/", payload, 409, tok2)
	absent := req("DELETE", "/api/v1/subscribe/media/tmdb:99999?season=1", "", 404, tok2)
	if other := req("DELETE", lookup, "", 404, tok2); other != absent {
		t.Fatal("unowned and absent subscription responses differ")
	}
	count("SELECT count(*) FROM subscription WHERE status='archived'", 0)
	if decode(req("GET", lookup, "", 200, tok2))["id"] != nil {
		t.Fatal("other device visibility")
	}
	if got := decode(req("GET", lookup, "", 200, tok)); got["id"] != first["id"] {
		t.Fatal(got)
	}
	server.Close()
	if e := ds.Close(ctx); e != nil {
		t.Fatal(e)
	}
	s, ds = newAuthFixture(t, dir)
	server = httptest.NewTLSServer(s.Handler())
	if got := decode(req("GET", lookup, "", 200, tok)); got["id"] != first["id"] {
		t.Fatal("restart lost mapping", got)
	}
	verifyAuthSession(t, s, c, csrf, true)
	req("DELETE", lookup, "", 200, tok)
	req("DELETE", lookup, "", 200, tok)
	count("SELECT count(*) FROM player_command", 2)
	if got := create(tok); got["id"] != first["id"] {
		t.Fatal("restore changed id")
	}
	count("SELECT count(*) FROM player_command", 3)
	// Existing native scope can't be acquired or cancelled by device.
	write(`UPDATE subscription SET status='active' WHERE id IN(SELECT subscription_id FROM player_subscription_origin)`)
	req("POST", "/api/v1/subscribe/", payload, 409, tok)
	req("DELETE", lookup, "", 409, tok)
	count("SELECT count(*) FROM subscription WHERE status='active'", 1)
	req("DELETE", path+"/sessions", "", 200, "admin")
	req("GET", lookup, "", 401, tok)
	req("GET", lookup, "", 401, tokenForm)
	req("GET", lookup, "", 401, tok2)
	verifyAuthSession(t, s, c, csrf, true)
}
func TestPlayerSettingsTransport(t *testing.T) {
	t.Setenv("AUTOMEDIA_PLAYER_TRUSTED_PROXY_IP", "")
	r := httptest.NewRequest("GET", "http://example.test/", nil)
	r.Header.Set("X-Forwarded-Proto", "https")
	r.RemoteAddr = "10.0.0.7:1234"
	if playerSecure(r) {
		t.Fatal("untrusted forwarded protocol")
	}
	t.Setenv("AUTOMEDIA_PLAYER_TRUSTED_PROXY_IP", "10.0.0.7")
	if !playerSecure(r) {
		t.Fatal("explicit trusted termination not recognized")
	}
	r.Header.Add("X-Forwarded-Proto", "https")
	if playerSecure(r) {
		t.Fatal("duplicate forwarded protocol")
	}
}
func TestPlayerSettingsNoStoreNeverSucceeds(t *testing.T) {
	s := Server{}
	for _, tc := range []struct {
		fn           http.HandlerFunc
		method, body string
	}{{s.handleV6PlayerSubscriptionsGet, "GET", ""}, {s.handleV6PlayerSubscriptionsPut, "PUT", `{"enabled":false}`}, {s.handleV6PlayerSubscriptionsRevoke, "DELETE", ""}} {
		w := httptest.NewRecorder()
		tc.fn(w, httptest.NewRequest(tc.method, "/", strings.NewReader(tc.body)))
		if w.Code < 400 {
			t.Fatal(tc.method, w.Code)
		}
	}
}
