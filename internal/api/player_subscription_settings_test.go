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
	ctx, dir := context.Background(), t.TempDir()
	s, ds := newAuthFixture(t, dir)
	c, csrf := authLoginFixture(t, s, "fixture", "fixture-only-secret", true)
	server := httptest.NewServer(s.Handler())
	defer func() { server.Close(); ds.Close(ctx) }()

	const path = "/api/v1/player-subscriptions"
	const cond = " WHERE section='player_subscriptions' AND key='settings'"
	request := func(method, endpoint, body string, want int, session bool) string {
		t.Helper()
		req, err := http.NewRequest(method, server.URL+endpoint, strings.NewReader(body))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Content-Type", "application/json")
		if session {
			req.AddCookie(c)
			req.Header.Set("X-CSRF-Token", csrf)
		} else {
			req.Header.Set("Authorization", "Bearer synthetic-player-token")
		}
		resp, err := server.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		out, err := io.ReadAll(resp.Body)
		if err != nil {
			t.Fatal(err)
		}
		if resp.StatusCode != want {
			t.Fatalf("%s %s: want %d got %d %s", method, endpoint, want, resp.StatusCode, out)
		}
		return string(out)
	}
	write := func(q string, args ...any) {
		t.Helper()
		if err := ds.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error { _, err := tx.ExecContext(ctx, q, args...); return err }); err != nil {
			t.Fatal(err)
		}
	}
	scalar := func(q string) string {
		t.Helper()
		var v string
		if err := ds.Core.ReadDB().QueryRowContext(ctx, q).Scan(&v); err != nil {
			t.Fatal(err)
		}
		return v
	}
	assertView := func(method, body string, stored, remove bool) {
		t.Helper()
		raw := request(method, path, body, 200, true)
		var resp map[string]any
		if err := json.Unmarshal([]byte(raw), &resp); err != nil {
			t.Fatal(err)
		}
		if resp["runtimeStatus"] != "unavailable" || resp["enabled"] != false || resp["allowRemove"] != false || resp["storedEnabled"] != stored || resp["storedAllowRemove"] != remove {
			t.Fatalf("settings: %s", raw)
		}
	}
	cfg := `{"enabled":true,"allowRemove":true,"name":"kept","sessionsRevokedAt":"previous-legacy-marker","other":{"preserve":1}}`
	clear := `{"enabled":false,"allowRemove":false}`
	assertView("GET", "", false, false)
	assertView("PUT", clear, false, false)
	if n := scalar("SELECT count(*) FROM app_config" + cond); n != "0" {
		t.Fatal("defaults wrote an activation/disable record")
	}
	write("INSERT INTO app_config(section,key,value_json,updated_at) VALUES ('player_subscriptions','settings',?,'legacy')", cfg)
	assertView("GET", "", true, true)
	for _, input := range []string{`{}`, `null`, `{"enabled":null}`, `{"enabled":false,"typo":true}`, clear + "{}"} {
		request("PUT", path, input, 400, true)
	}
	request("GET", path, "", 401, false)
	for i := 0; i < 2; i++ {
		request("PUT", path, `{"enabled":true}`, 501, true)
		request("PUT", path, `{"enabled":false,"allowRemove":true}`, 501, true)
		raw := request("DELETE", path+"/sessions", "", 501, true)
		if strings.Contains(raw, "revokedAt") || !strings.Contains(raw, "player_runtime_unavailable") {
			t.Fatalf("false revocation: %s", raw)
		}
		if scalar("SELECT value_json FROM app_config"+cond) != cfg {
			t.Fatal("unsupported operation changed old preferences")
		}
	}
	// Synthetic requests against each historical MoviePilot route. No player login, grant,
	// list, subscription write or cancellation exists in this Go build.
	for _, tc := range []struct{ m, p string }{{"POST", "/api/v1/login/access-token"}, {"GET", "/api/v1/subscribe/user/fixture"}, {"POST", "/api/v1/subscribe/"}, {"GET", "/api/v1/subscribe/media/tmdb:123"}, {"DELETE", "/api/v1/subscribe/media/tmdb:123"}} {
		request(tc.m, tc.p, `{"media_id":"123"}`, 404, false)
	}
	write(`CREATE TRIGGER failplayer BEFORE UPDATE OF value_json ON app_config WHEN OLD.section='player_subscriptions' BEGIN SELECT RAISE(ABORT,'private-test-error'); END`)
	if raw := request("PUT", path, clear, 500, true); strings.Contains(raw, "private-test-error") {
		t.Fatal("internal database detail leaked")
	}
	assertView("GET", "", true, true)
	write("DROP TRIGGER failplayer")
	// If a DB hook silently ignores or drops the row, do not manufacture a receipt.
	for _, trigger := range []string{
		"CREATE TRIGGER skipplayer BEFORE UPDATE ON app_config WHEN OLD.section='player_subscriptions' BEGIN SELECT RAISE(IGNORE); END",
		"CREATE TRIGGER skipplayer AFTER UPDATE ON app_config WHEN OLD.section='player_subscriptions' BEGIN DELETE FROM app_config WHERE section=OLD.section AND key=OLD.key; END",
	} {
		write(trigger)
		request("PUT", path, clear, 500, true)
		if scalar("SELECT value_json FROM app_config"+cond) != cfg {
			t.Fatal("transaction rolled forward on missing update")
		}
		write("DROP TRIGGER skipplayer")
	}
	assertView("PUT", clear, false, false)
	after := scalar("SELECT value_json FROM app_config" + cond)
	if !strings.Contains(after, "previous-legacy-marker") || !strings.Contains(after, `"preserve":1`) || !strings.Contains(after, `"name":"kept"`) {
		t.Fatal("local deactivation lost unrelated preferences")
	}
	assertView("PUT", clear, false, false)
	if after != scalar("SELECT value_json FROM app_config"+cond) {
		t.Fatal("replay unnecessarily rewrote preferences")
	}
	server.Close()
	if err := ds.Close(ctx); err != nil {
		t.Fatal(err)
	}
	s, ds = newAuthFixture(t, dir)
	server = httptest.NewServer(s.Handler())
	assertView("GET", "", false, false)
	verifyAuthSession(t, s, c, csrf, true)
	if n := scalar("SELECT count(*) FROM subscription"); n != "0" {
		t.Fatal("unexpected subscription mutation")
	}
	write("UPDATE app_config SET value_json='null'" + cond)
	request("GET", path, "", 500, true)
	request("PUT", path, clear, 500, true)
	if raw := scalar("SELECT value_json FROM app_config" + cond); raw != "null" {
		t.Fatal("unreadable preferences overwritten")
	}
}

func TestPlayerSettingsNoStoreNeverSucceeds(t *testing.T) {
	s := Server{}
	for _, tc := range []struct {
		fn           http.HandlerFunc
		method, body string
		want         int
	}{
		{s.handleV6PlayerSubscriptionsGet, "GET", "", 503},
		{s.handleV6PlayerSubscriptionsPut, "PUT", `{"enabled":false}`, 503},
		{s.handleV6PlayerSubscriptionsRevoke, "DELETE", "", 501},
	} {
		w := httptest.NewRecorder()
		tc.fn(w, httptest.NewRequest(tc.method, "/", strings.NewReader(tc.body)))
		if w.Code != tc.want {
			t.Fatalf("%s %d", tc.method, w.Code)
		}
	}
}
