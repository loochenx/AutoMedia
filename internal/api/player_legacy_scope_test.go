package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestPlayerSeasonlessReadOnlyOwnUniqueScope(t *testing.T) {
	t.Setenv("AUTOMEDIA_AUTH_DISABLED", "false")
	t.Setenv("AUTOMEDIA_ADMIN_USERNAME", "fixture")
	t.Setenv("AUTOMEDIA_ADMIN_PASSWORD", "fixture-only-secret")
	ctx := context.Background()
	s, ds := newAuthFixture(t, t.TempDir())
	defer ds.Close(ctx)
	cookie, csrf := authLoginFixture(t, s, "fixture", "fixture-only-secret", true)
	srv := httptest.NewTLSServer(s.Handler())
	defer srv.Close()
	call := func(m, p, b, a string, want int) map[string]any {
		t.Helper()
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
			t.Fatal(e)
		}
		defer resp.Body.Close()
		var raw json.RawMessage
		_ = json.NewDecoder(resp.Body).Decode(&raw)
		if resp.StatusCode != want {
			t.Fatalf("%s %s => %d %s", m, p, resp.StatusCode, raw)
		}
		var out map[string]any
		_ = json.Unmarshal(raw, &out)
		return out
	}
	const cfg = "/api/v1/player-subscriptions"
	const lookup = "/api/v1/subscribe/media/tmdb:"
	call("PUT", cfg, `{"enabled":true,"allowRemove":true,"autoFollow":false}`, "admin", 200)
	login := func(name string) string {
		d := call("POST", cfg+"/devices", `{"username":"`+name+`"}`, "admin", 200)
		b, _ := json.Marshal(map[string]any{"username": d["username"], "password": d["password"]})
		return call("POST", "/api/v1/login/access-token", string(b), "", 200)["access_token"].(string)
	}
	a, b, c := login("fixture-a"), login("fixture-b"), login("fixture-c")
	if e := ds.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(c, `INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:77','tv',77,'fixture','x');
 INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES('ep0','tv:77',0,1,'2020-01-01'),('ep1','tv:77',1,1,'2020-01-01'),('ep2','tv:77',2,1,'2020-01-01');
 INSERT INTO work_external_anchor(id,primary_work_id,provider,external_id,mapped_season,created_at,updated_at) VALUES('a','tv:77','tmdb_alias','88',0,'x','x');
 INSERT INTO episode_redirect(id,anchor_id,alias_provider,alias_external_id,alias_season,alias_episode,canonical_episode_id,updated_at) VALUES('red','a','tmdb_alias','88',1,1,'ep0','x');`)
		return e
	}); e != nil {
		t.Fatal(e)
	}
	add := func(tok, season string) map[string]any {
		return call("POST", "/api/v1/subscribe/", `{"media_source":"themoviedb","media_id":"77","name":"fixture","type":"电视剧","season":`+season+`}`, tok, 200)["data"].(map[string]any)
	}
	s0, s1 := add(a, "0"), add(b, "1")
	if got := call("GET", lookup+"77", "", a, 200); got["id"] != s0["id"] || got["season"] != float64(0) {
		t.Fatal(got)
	}
	if got := call("GET", lookup+"77", "", b, 200); got["id"] != s1["id"] {
		t.Fatal(got)
	}
	if got := call("GET", lookup+"77", "", c, 200); got["id"] != nil {
		t.Fatal("other principals disclosed", got)
	}
	if got := call("GET", lookup+"88", "", a, 200); got["id"] != s0["id"] {
		t.Fatal("unique alias missing", got)
	}
	if got := call("GET", lookup+"88", "", b, 200); got["id"] != nil {
		t.Fatal("alias disclosed other scope", got)
	}
	_ = add(a, "2")
	call("GET", lookup+"77", "", a, 409)
	if got := call("GET", lookup+"88", "", a, 200); got["id"] != s0["id"] {
		t.Fatal("unrelated owned season made exact alias ambiguous", got)
	}
	call("DELETE", lookup+"77", "", a, 409) // write scope remains explicit
}
