package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"automedia/internal/adapter/pansou"
	"automedia/internal/adapter/tmdb"
	"automedia/internal/settings"
)

const settingsPath = "/api/v1/settings"

func TestConfigReviewUnsupportedIsReadableButNeverEditable(t *testing.T) {
	s, _, c, csrf := settingsHTTPWithLegacy(t, `{"jobRetentionDays":73,"tgBotToken":"synthetic-bot-fixture"}`)
	for _, draft := range []string{`{"jobRetentionDays":0}`, `{"tgBotToken":null}`, `{"enableTgIntake":true,"tempDir":"/changed"}`} {
		w := configReq(s, "PATCH", settingsPath, `{"expectedRevision":1,"changes":`+draft+`}`, c, csrf)
		if w.Code != 400 {
			t.Fatal(w.Code)
		}
	}
	w := configReq(s, "GET", settingsPath, "", c, csrf)
	var body struct {
		Revision int64
		Fields   map[string]apiSettingField
	}
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil || body.Revision != 1 || body.Fields["tempDir"].Value != "/MediaTemp" || body.Fields["jobRetentionDays"].Value != float64(73) || !body.Fields["tgBotToken"].Configured || strings.Contains(w.Body.String(), "synthetic-bot-fixture") {
		t.Fatal("historical data lost or disclosed")
	}
	for k, f := range body.Fields {
		if !f.Supported && f.Editable {
			t.Fatalf("unsupported %s claimed editable", k)
		}
	}
}
func TestConfigReviewPreviewHonorsEffectiveDefaultsAndRedactsPrivateBefore(t *testing.T) {
	s, _, c, csrf := settingsHTTPWithLegacy(t, `{"tmdbAPIBaseURL":"https://origin.example.test/internal-fixture","playBaseURL":"https://origin.example.test/personal-play-fixture"}`)
	w := configReq(s, "POST", settingsPath+"/import/preview", `{"expectedRevision":1,"manifest":{"format":"automedia.settings.v1","settings":{"tmdbAPIBaseURL":"https://api.tmdb.org/3","playBaseURL":"/proxy/play","logBufferSize":2000,"tmdbUseProxy":false}}}`, c, csrf)
	var p struct {
		Changes []struct {
			Key                             string
			Before                          any
			BeforeRedacted, RestartRequired bool
		}
	}
	if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &p) != nil || len(p.Changes) != 4 || strings.Contains(w.Body.String(), "origin.example.test") || strings.Contains(w.Body.String(), "fixture") {
		t.Fatal("unsafe or invalid preview", w.Code)
	}
	for _, d := range p.Changes {
		if d.Key == "tmdbAPIBaseURL" || d.Key == "playBaseURL" {
			if !d.BeforeRedacted || d.Before != nil || !d.RestartRequired {
				t.Fatalf("private before value: %s", d.Key)
			}
		} else if d.BeforeRedacted || d.RestartRequired {
			t.Fatalf("default needs restart: %s", d.Key)
		}
	}
	w = configReq(s, "PATCH", settingsPath, `{"expectedRevision":1,"changes":{"tmdbUseProxy":false,"logBufferSize":2000}}`, c, csrf)
	if w.Code != 200 || !strings.Contains(w.Body.String(), `"restartRequiredKeys":[]`) || !strings.Contains(w.Body.String(), `"revision":2`) {
		t.Fatal("default changed boot value", w.Code)
	}
}
func TestConfigReviewLegacyRootRemainsLocalAndExportRoundTrips(t *testing.T) {
	s, _, c, csrf := settingsHTTPWithLegacy(t, `{"localMediaRoot":"/","embyMediaRoot":"/","tempDir":"/stage"}`)
	w := configReq(s, "GET", settingsPath+"/export", "", c, csrf)
	var data struct {
		Settings  map[string]any
		Omissions []portableOmission
	}
	if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &data) != nil || len(data.Settings) != 1 || len(data.Omissions) != 2 || data.Settings["tempDir"] != "/stage" {
		t.Fatal("export did not omit nonportable roots", w.Code)
	}
	for _, row := range data.Omissions {
		if row.Reason != "not_portable" {
			t.Fatal(row.Reason)
		}
	}
	rb, _ := json.Marshal(map[string]any{"manifestText": w.Body.String(), "expectedRevision": 1})
	if got := configReq(s, "POST", settingsPath+"/import/preview", string(rb), c, csrf); got.Code != 200 {
		t.Fatal(got.Code)
	}
}
func TestConfigReviewCanonicalPreviewBinding(t *testing.T) {
	p := previewEntry{rev: 3, owner: "synthetic-fixture", sourceDigest: "x", changes: []settings.Change{{Key: "tempDir", Value: json.RawMessage(`"/one"`)}}}
	a, err := p.bindingDigest()
	if err != nil || len(a) != 64 {
		t.Fatal(err)
	}
	p.changes[0].Value = json.RawMessage(`"/two"`)
	b, err := p.bindingDigest()
	if err != nil || a == b {
		t.Fatal("distinct selected values must have distinct bindings")
	}
	p.changes[0].Value = json.RawMessage(`not JSON`)
	if _, err = p.bindingDigest(); err == nil {
		t.Fatal("malformed canonical serialization must fail closed")
	}
}
func TestConfigReviewOldTGProcessCannotReadOrClearNewSession(t *testing.T) {
	s, d, c, csrf := settingsHTTPWithLegacy(t, `{"telegramAPIId":"111","telegramAPIHash":"old-fixture"}`)
	ctx := context.Background()
	old := &coreTelegramSessionStore{store: d, effective: s.effectiveConfig}
	if err := old.SaveSession(ctx, []byte("session-A")); err != nil {
		t.Fatal(err)
	}
	if err := old.ClearSession(ctx); err != nil {
		t.Fatal(err)
	}
	w := configReq(s, "PATCH", settingsPath, `{"expectedRevision":1,"changes":{"telegramAPIId":"222","telegramAPIHash":"new-fixture"}}`, c, csrf)
	if w.Code != 200 {
		t.Fatal(w.Code)
	}
	snap, err := s.configStore.Read(ctx)
	if err != nil {
		t.Fatal(err)
	}
	current := &coreTelegramSessionStore{store: d, effective: snap}
	if err := current.SaveSession(ctx, []byte("session-B")); err != nil {
		t.Fatal(err)
	}
	if _, err := old.LoadSession(ctx); !errors.Is(err, settings.ErrConflict) {
		t.Fatal("stale process read newer session", err)
	}
	if err := old.ClearSession(ctx); !errors.Is(err, settings.ErrConflict) {
		t.Fatal("stale logout was accepted", err)
	}
	b, err := current.LoadSession(ctx)
	if err != nil || string(b) != "session-B" {
		t.Fatal("current session not preserved", err)
	}
}
func TestConfigReviewMalformedDiagnosticsNeverFallback(t *testing.T) {
	var hits atomic.Int64
	fake := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		if r.URL.Path == "/configuration" {
			fmt.Fprint(w, `{"images":{"base_url":"https://images.fixture.invalid/","poster_sizes":["original"]}}`)
			return
		}
		fmt.Fprint(w, `{"status":"ok"}`)
	}))
	defer fake.Close()
	s, _, c, csrf := settingsHTTP(t)
	s.AttachClients(tmdb.NewClient(tmdb.Config{APIKey: "fixture", BaseURL: fake.URL}), pansou.NewClient(pansou.Config{BaseURL: fake.URL}))
	for key, path := range map[string]string{"tmdbAPIKey": "tmdb", "pansouToken": "pansou"} {
		for _, draft := range []string{" ", "null", "`", "[]", `{}{}`, `{"` + key + `":true}`, `{"` + key + `":null}`, `{"` + key + `":"","` + key + `":""}`, `{"unknown":2}`} {
			rec := configReq(s, "POST", settingsPath+"/test/"+path, draft, c, csrf)
			if rec.Code != 400 {
				t.Fatalf("%s malformed payload accepted: %d", path, rec.Code)
			}
		}
	}
	if hits.Load() != 0 {
		t.Fatal("invalid diagnostic invoked provider")
	}
	for _, path := range []string{"tmdb", "pansou"} {
		w := configReq(s, "POST", settingsPath+"/test/"+path, "{}", c, csrf)
		if w.Code != 200 || !strings.Contains(w.Body.String(), `"status":"ok"`) {
			t.Fatal(path, w.Code)
		}
	}
	if hits.Load() != 2 {
		t.Fatal("valid requests failed", hits.Load())
	}
}

func TestConfigReviewProviderHealthUsesActualReply(t *testing.T) {
	for _, tc := range []struct {
		name, provider, body, message string
		code                          int
		ok                            bool
	}{
		{"tmdb landing", "tmdb", "<html>fixture-secret</html>", "有效的 TMDB 配置响应", 200, false},
		{"tmdb arbitrary json", "tmdb", `{}`, "有效的 TMDB 配置响应", 200, false},
		{"tmdb missing required data", "tmdb", `{"images":{"base_url":"https://images.fixture.invalid/"}}`, "有效的 TMDB 配置响应", 200, false},
		{"tmdb auth http", "tmdb", `{"status_message":"fixture-secret"}`, "拒绝凭据", 401, false},
		{"tmdb auth status", "tmdb", `{"success":false,"status_code":7,"status_message":"fixture-secret"}`, "拒绝凭据", 200, false},
		{"tmdb rate", "tmdb", `{"status_message":"fixture-secret"}`, "请求受限", 429, false},
		{"tmdb remote unavailable", "tmdb", "fixture-secret", "连接失败", 503, false},
		{"tmdb valid", "tmdb", `{"images":{"secure_base_url":"https://images.fixture.invalid/","poster_sizes":["w185","original"]},"change_keys":["title"]}`, "连接正常", 200, true},
		{"pansou landing", "pansou", "<html>fixture-secret</html>", "有效的盘搜健康响应", 200, false},
		{"pansou arbitrary json", "pansou", `{}`, "有效的盘搜健康响应", 200, false},
		{"pansou malformed count", "pansou", `{"status":"ok","plugin_count":"fixture-secret"}`, "有效的盘搜健康响应", 200, false},
		{"pansou unhealthy", "pansou", `{"status":"unhealthy","message":"fixture-secret"}`, "未正常运行", 200, false},
		{"pansou contradictory failure", "pansou", `{"status":"ok","success":false,"message":"fixture-secret"}`, "未正常运行", 200, false},
		{"pansou auth http", "pansou", `{"message":"fixture-secret"}`, "拒绝访问", 403, false},
		{"pansou rate", "pansou", "fixture-secret", "请求受限", 429, false},
		{"pansou remote unavailable", "pansou", "fixture-secret", "连接失败", 503, false},
		{"pansou valid public", "pansou", `{"status":"ok","auth_enabled":true,"plugin_count":2,"channels_count":1,"channels":["demo"]}`, "凭据未验证", 200, true},
		{"pansou valid legacy counts", "pansou", `{"status":"ok","liveness":{"plugin_total":2,"channel_total":1}}`, "服务响应正常 · 2 个插件 · 1 个频道", 200, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var hits atomic.Int32
			fake := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				hits.Add(1)
				want := "/configuration"
				if tc.provider == "pansou" {
					want = "/api/health"
				}
				if r.Method != "GET" || r.URL.Path != want {
					t.Errorf("unexpected diagnostic method or path")
				}
				w.WriteHeader(tc.code)
				fmt.Fprint(w, tc.body)
			}))
			defer fake.Close()
			s, _, c, csrf := settingsHTTP(t)
			s.AttachClients(tmdb.NewClient(tmdb.Config{APIKey: "fixture-secret-key", BaseURL: fake.URL}), pansou.NewClient(pansou.Config{Token: "fixture-secret-token", BaseURL: fake.URL}))
			w := configReq(s, "POST", settingsPath+"/test/"+tc.provider, "{}", c, csrf)
			var v struct {
				Status, Message           string
				PluginCount, ChannelCount int
			}
			if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &v) != nil || (v.Status == "ok") != tc.ok || !strings.Contains(v.Message, tc.message) ||
				strings.Contains(w.Body.String(), "fixture-secret") || strings.Contains(w.Body.String(), fake.URL) || hits.Load() != 1 {
				t.Fatalf("incorrect or unsafe probe result status=%d result=%s requests=%d", w.Code, v.Status, hits.Load())
			}
			if tc.name == "pansou valid legacy counts" && (v.PluginCount != 2 || v.ChannelCount != 1) {
				t.Fatalf("lost compatible counts")
			}
		})
	}
}

type discoveryTMDBTransport func(*http.Request) (*http.Response, error)

func (f discoveryTMDBTransport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestDiscoveryTMDBErrorsNeverExposeCredentials(t *testing.T) {
	const key = "fixture-private-key"
	type probe struct{ path, result string }
	paths := []probe{
		{"/api/v1/discovery/search?kind=tv&q=fixture-private-query", "Fixture TV"},
		{"/api/v1/discovery/search?kind=movie&q=fixture-private-query", "Fixture film"},
		{"/api/v1/discovery/tv/91", "Fixture TV"},
		{"/api/v1/discovery/movie/92", "Fixture film"},
	}
	for _, tc := range []struct {
		name             string
		code             int
		upstream, detail string
	}{
		{"transport failure", 0, "", "服务暂不可用"},
		{"authentication rejected", 401, "fixture-private-response", "请检查 API Key"},
		{"rate limit", 429, "fixture-private-response", "请求受限"},
		{"generic provider status", 404, "fixture-private-response", "HTTP 404"},
		{"bad response", 200, "<fixture-private-response>", "服务返回格式错误"},
		{"valid", 200, "", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var hits atomic.Int32
			fake := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				hits.Add(1)
				if r.URL.Query().Get("api_key") != key {
					t.Error("expected fixture credential sent to own endpoint")
				}
				w.WriteHeader(tc.code)
				if tc.name != "valid" {
					fmt.Fprint(w, tc.upstream)
					return
				}
				switch r.URL.Path {
				case "/search/tv":
					fmt.Fprint(w, `{"results":[{"id":91,"name":"Fixture TV"}]}`)
				case "/search/movie":
					fmt.Fprint(w, `{"results":[{"id":92,"title":"Fixture film"}]}`)
				case "/tv/91":
					fmt.Fprint(w, `{"id":91,"name":"Fixture TV"}`)
				case "/movie/92":
					fmt.Fprint(w, `{"id":92,"title":"Fixture film"}`)
				default:
					t.Error("unexpected fixture path")
				}
			}))
			defer fake.Close()
			cfg := tmdb.Config{APIKey: key, BaseURL: fake.URL}
			if tc.code == 0 {
				cfg.HTTPClient = &http.Client{Transport: discoveryTMDBTransport(func(r *http.Request) (*http.Response, error) {
					hits.Add(1)
					return nil, fmt.Errorf("fixture-private-transport %s", r.URL.String())
				})}
			}
			s, _, c, csrf := settingsHTTP(t)
			s.AttachClients(tmdb.NewClient(cfg), nil)
			for _, p := range paths {
				w := configReq(s, "GET", p.path, "", c, csrf)
				status, want := 502, tc.detail
				if tc.name == "valid" {
					status, want = 200, p.result
				}
				if w.Code != status || !strings.Contains(w.Body.String(), want) || strings.Contains(w.Body.String(), "fixture-private-") || strings.Contains(w.Body.String(), fake.URL) {
					t.Fatalf("unexpected status or unsafe discovery response (status %d, category %s)", w.Code, tc.name)
				}
			}
			if hits.Load() != int32(len(paths)) {
				t.Fatal("unexpected request count")
			}
		})
	}
}

type candidatePanSouTransport func(*http.Request) (*http.Response, error)

func (f candidatePanSouTransport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestCandidateAndResourcePanSouErrorsNeverExposeCredentials(t *testing.T) {
	const base = "https://fixture-private-endpoint.invalid?key=fixture-private-query"
	const token = "fixture-private-token"
	for _, tc := range []struct {
		name         string
		code         int
		body, detail string
	}{
		{"transport", 0, "", "服务暂不可用"},
		{"malformed", 200, "<fixture-private-body>", "服务返回格式错误"},
		{"envelope rejected", 200, `{"success":false,"message":"fixture-private-body"}`, "服务暂不可用"},
		{"envelope auth", 200, `{"code":403,"message":"fixture-private-body"}`, "请检查盘搜认证配置"},
		{"envelope rate", 200, `{"code":"429","message":"fixture-private-body"}`, "请求受限"},
		{"HTTP auth", 401, "fixture-private-body", "请检查盘搜认证配置"},
		{"HTTP rate", 429, "fixture-private-body", "请求受限"},
		{"HTTP generic", 503, "fixture-private-body", "HTTP 503"},
		{"valid", 200, "", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var hits atomic.Int32
			mock := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				hits.Add(1)
				if r.Header.Get("Authorization") != "Bearer "+token {
					t.Error("fixture auth missing")
				}
				w.WriteHeader(tc.code)
				if tc.name != "valid" {
					fmt.Fprint(w, tc.body)
					return
				}
				switch r.URL.Path {
				case "/api/search":
					fmt.Fprint(w, `{"code":0,"data":{"total":0}}`)
				case "/api/check/links":
					fmt.Fprint(w, `{"results":[{"url":"code115://fixture-share","state":"ok","summary":"available"}]}`)
				default:
					t.Error("unexpected fixture URL path")
				}
			}))
			defer mock.Close()
			legacy, _ := json.Marshal(map[string]string{"pansouAPIAddress": base, "pansouToken": token})
			s, d, cookie, csrf := settingsHTTPWithLegacy(t, string(legacy))
			ctx := context.Background()
			if e := d.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
				if _, e := tx.ExecContext(wctx, `INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:91','tv',91,'Fixture work','now')`); e != nil {
					return e
				}
				_, e := tx.ExecContext(wctx, `INSERT INTO media_episode(id,work_id,season_number,episode_number,title) VALUES('tv:91:S01E01','tv:91',1,1,'Fixture episode')`)
				return e
			}); e != nil {
				t.Fatal(e)
			}
			if e := d.Runtime.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
				_, e := tx.ExecContext(wctx, `INSERT INTO discovered_resource(id,work_id,work_title,subscription_id,title,share_url,access_code,link_type,provider,source_name,matched,blocked,resolve_reason,coverage_label,link_state,published_at,checked_at,created_at,updated_at) VALUES('fixture-res','tv:91','Fixture work','','Fixture episode','code115://fixture-share','','pan115_share','pansou','fixture',1,0,'matched','S01E01','unchecked','now','','now','now')`)
				return e
			}); e != nil {
				t.Fatal(e)
			}
			cfg := pansou.Config{BaseURL: mock.URL, Token: token}
			if tc.code == 0 {
				cfg.BaseURL = s.effectiveConfig.String("pansouAPIAddress")
				cfg.Token = s.effectiveConfig.String("pansouToken")
				cfg.HTTPClient = &http.Client{Transport: candidatePanSouTransport(func(r *http.Request) (*http.Response, error) {
					hits.Add(1)
					return nil, fmt.Errorf("fixture-private-transport %s %s", r.URL.String(), r.Header.Get("Authorization"))
				})}
			}
			s.AttachClients(nil, pansou.NewClient(cfg))
			for _, p := range []struct{ path, body, valid string }{
				{"/api/v1/tasks/tv:91:S01E01/candidates/refresh", "{}", `"candidateCount":1`},
				{"/api/v1/tasks/tv:91:S01E01/candidates/check", "{}", `"checked":1`},
				{"/api/v1/resources/check", `{"resourceId":"fixture-res"}`, `"available":1`},
			} {
				w := configReq(s, "POST", p.path, p.body, cookie, csrf)
				wantStatus, wantText := 502, tc.detail
				if tc.name == "valid" {
					wantStatus, wantText = 200, p.valid
				}
				if w.Code != wantStatus || !strings.Contains(w.Body.String(), wantText) || strings.Contains(w.Body.String(), "fixture-private-") || strings.Contains(w.Body.String(), mock.URL) {
					t.Fatalf("wrong or unsafe PanSou response (%s, %d)", p.path, w.Code)
				}
			}
			wantRequests := int32(3)
			if tc.name == "envelope rate" || tc.name == "HTTP rate" {
				wantRequests = 1
			}
			if hits.Load() != wantRequests {
				t.Fatalf("unexpected request count %d, want %d", hits.Load(), wantRequests)
			}
			var state string
			if e := d.Runtime.ReadDB().QueryRowContext(ctx, "SELECT link_state FROM discovered_resource WHERE id='fixture-res'").Scan(&state); e != nil {
				t.Fatal(e)
			}
			if tc.name == "valid" && state != "available" || tc.name != "valid" && state != "unchecked" {
				t.Fatal("unexpected candidate state after response")
			}
		})
	}
}
