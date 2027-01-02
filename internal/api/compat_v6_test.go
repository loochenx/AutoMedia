package api

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"

	"strings"

	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/pansou"
	"automedia/internal/adapter/tmdb"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/runtime/lifecycle"
	"automedia/internal/runtime/logbuf"
	"automedia/internal/runtime/orchestrator"
	"automedia/internal/storage/db"
)

func TestReadinessReleasesBothPoolsAndFailsClosed(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer ds.Close(ctx)
	srv := NewServer(lifecycle.NewManager(), NewSSEHub(), pan115.NewCoordinator(time.Millisecond, nil), "", "7.0.4")
	srv.AttachStore(ds)
	probe := func(want int) {
		t.Helper()
		rr := httptest.NewRecorder()
		srv.Handler().ServeHTTP(rr, httptest.NewRequest(http.MethodGet, "/readyz", nil))
		if rr.Header().Get("Cache-Control") != "no-store" {
			t.Fatal("readiness must never be cached across a process switch")
		}
		if rr.Code != want || strings.Contains(rr.Body.String(), `"telegram"`) {
			t.Fatalf("readyz %d: %s", rr.Code, rr.Body.String())
		}
		for _, pool := range []*db.SingleWriterPool{ds.Core, ds.Runtime} {
			if n := pool.ReadDB().Stats().InUse; n != 0 {
				t.Fatalf("readiness leaked %d connections", n)
			}
		}
	}
	for i := 0; i < 16; i++ {
		probe(http.StatusOK)
	}
	if err := ds.Runtime.ReadDB().Close(); err != nil {
		t.Fatal(err)
	}
	probe(http.StatusServiceUnavailable)
}

func TestV6CompatAuthCSRFAndCRUD(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatalf("open dual store: %v", err)
	}
	defer ds.Close(ctx)

	lm := lifecycle.NewManager()
	sse := NewSSEHub()
	coord := pan115.NewCoordinator(10*time.Millisecond, nil)
	srv := NewServer(lm, sse, coord, "", "7.0.0-test")
	attachTestConfig(t, srv, ds)
	srv.AttachStore(ds)
	h := srv.Handler()

	// 1. /readyz should be 200 without auth
	req := httptest.NewRequest(http.MethodGet, "/readyz", nil)
	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusOK {
		t.Fatalf("readyz status = %d, want 200", rr.Code)
	}

	// 2. Unauthenticated /api/v1/dashboard -> 401
	req = httptest.NewRequest(http.MethodGet, "/api/v1/dashboard", nil)
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusUnauthorized {
		t.Fatalf("unauth dashboard = %d, want 401", rr.Code)
	}

	// 3. Login with default credentials -> cookie + csrfToken + 64-hex fileReviewScope
	loginBody, _ := json.Marshal(map[string]any{"username": "automedia", "password": "automedia", "remember": true})
	req = httptest.NewRequest(http.MethodPost, "/api/v1/auth/login", bytes.NewReader(loginBody))
	req.Header.Set("Content-Type", "application/json")
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusOK {
		t.Fatalf("login status = %d, body = %s", rr.Code, rr.Body.String())
	}
	var loginResp struct {
		Authenticated   bool   `json:"authenticated"`
		CSRFToken       string `json:"csrfToken"`
		FileReviewScope string `json:"fileReviewScope"`
	}
	if err := json.Unmarshal(rr.Body.Bytes(), &loginResp); err != nil {
		t.Fatalf("decode login: %v", err)
	}
	if !loginResp.Authenticated || loginResp.CSRFToken == "" || len(loginResp.FileReviewScope) != 64 {
		t.Fatalf("unexpected login response: %+v", loginResp)
	}
	cookies := rr.Result().Cookies()
	if len(cookies) == 0 {
		t.Fatalf("expected session cookie")
	}

	// 4. POST /api/v1/subscriptions without CSRF -> 403
	subBody, _ := json.Marshal(map[string]any{"title": "逆天邪神", "tmdbId": 259231, "kind": "tv"})
	req = httptest.NewRequest(http.MethodPost, "/api/v1/subscriptions", bytes.NewReader(subBody))
	req.AddCookie(cookies[0])
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusForbidden {
		t.Fatalf("missing csrf status = %d, want 403", rr.Code)
	}

	// 5. POST /api/v1/subscriptions with CSRF -> 200
	req = httptest.NewRequest(http.MethodPost, "/api/v1/subscriptions", bytes.NewReader(subBody))
	req.AddCookie(cookies[0])
	req.Header.Set("X-CSRF-Token", loginResp.CSRFToken)
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusOK {
		t.Fatalf("create sub status = %d, body = %s", rr.Code, rr.Body.String())
	}

	// 6. GET /api/v1/subscriptions & /api/v1/dashboard & /api/v1/library & /api/v1/jobs/summary
	for _, ep := range []string{
		"/api/v1/subscriptions",
		"/api/v1/dashboard",
		"/api/v1/library",
		"/api/v1/assets/overview",
		"/api/v1/jobs/summary",
		"/api/v1/jobs",
		"/api/v1/reviews/inbox",
		"/api/v1/drives",
		"/api/v1/drives/115/risk-status",
		"/api/v1/telegram/stats",
		"/api/v1/notifications",
		"/api/v1/settings",
		"/api/v1/system/connections",
		"/api/v1/system/status",
	} {
		req = httptest.NewRequest(http.MethodGet, ep, nil)
		req.AddCookie(cookies[0])
		rr = httptest.NewRecorder()
		h.ServeHTTP(rr, req)
		if rr.Code != http.StatusOK {
			t.Fatalf("GET %s = %d, body = %s", ep, rr.Code, rr.Body.String())
		}
	}
}

func TestV6CompatOrchestratorEndToEnd(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatalf("open dual store: %v", err)
	}
	defer ds.Close(ctx)

	lm := lifecycle.NewManager()
	sse := NewSSEHub()
	coord := pan115.NewCoordinator(10*time.Millisecond, nil)
	jc := jobcenter.New(jobcenter.Config{})
	jc.Start(1, 1)
	defer jc.Drain(ctx)

	orch := orchestrator.New(ds, jc, nil, sse, orchestrator.Config{ShadowMode: true})
	srv := NewServer(lm, sse, coord, "", "7.0.0-test")
	srv.AttachStore(ds)
	srv.AttachOrchestrator(orch)
	h := srv.Handler()

	// Login
	loginBody, _ := json.Marshal(map[string]any{"username": "automedia", "password": "automedia"})
	req := httptest.NewRequest(http.MethodPost, "/api/v1/auth/login", bytes.NewReader(loginBody))
	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	var loginResp struct {
		CSRFToken string `json:"csrfToken"`
	}
	_ = json.Unmarshal(rr.Body.Bytes(), &loginResp)
	cookie := rr.Result().Cookies()[0]

	// Create subscription
	subBody, _ := json.Marshal(map[string]any{"title": "完美世界", "tmdbId": 124003, "kind": "tv"})
	req = httptest.NewRequest(http.MethodPost, "/api/v1/subscriptions", bytes.NewReader(subBody))
	req.AddCookie(cookie)
	req.Header.Set("X-CSRF-Token", loginResp.CSRFToken)
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	var subResp struct {
		ID string `json:"id"`
	}
	_ = json.Unmarshal(rr.Body.Bytes(), &subResp)
	if subResp.ID == "" {
		t.Fatalf("expected subscription id, got %s", rr.Body.String())
	}

	// Trigger manual Express reconcile
	req = httptest.NewRequest(http.MethodPost, "/api/v1/subscriptions/"+subResp.ID+"/reconcile", nil)
	req.AddCookie(cookie)
	req.Header.Set("X-CSRF-Token", loginResp.CSRFToken)
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusAccepted {
		t.Fatalf("reconcile status = %d, body = %s", rr.Code, rr.Body.String())
	}
	var recResp struct {
		JobID string `json:"jobId"`
	}
	_ = json.Unmarshal(rr.Body.Bytes(), &recResp)
	if recResp.JobID == "" {
		t.Fatalf("expected jobId")
	}

	// Poll GET /api/v1/jobs/{id} until succeeded
	deadline := time.Now().Add(3 * time.Second)
	var state string
	for time.Now().Before(deadline) {
		req = httptest.NewRequest(http.MethodGet, "/api/v1/jobs/"+recResp.JobID, nil)
		req.AddCookie(cookie)
		rr = httptest.NewRecorder()
		h.ServeHTTP(rr, req)
		var detail struct {
			State string `json:"state"`
			Title string `json:"title"`
		}
		_ = json.Unmarshal(rr.Body.Bytes(), &detail)
		state = detail.State
		if state == "succeeded" {
			break
		}
		time.Sleep(25 * time.Millisecond)
	}
	if state != "succeeded" {
		t.Fatalf("job state = %q, want succeeded", state)
	}

	// Clear completed jobs
	req = httptest.NewRequest(http.MethodPost, "/api/v1/jobs/clear-completed", nil)
	req.AddCookie(cookie)
	req.Header.Set("X-CSRF-Token", loginResp.CSRFToken)
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusOK {
		t.Fatalf("clear-completed status = %d, body = %s", rr.Code, rr.Body.String())
	}
}

func TestV6CompatDiscoveryAndPansouPrewarm(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatalf("open dual store: %v", err)
	}
	defer ds.Close(ctx)

	// Mock TMDB server
	tmdbSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/configuration":
			_, _ = w.Write([]byte(`{"images":{"base_url":"https://images.fixture.invalid/","poster_sizes":["w185","original"]}}`))
		case "/search/tv":
			_, _ = w.Write([]byte(`{"results":[{"id":106557,"name":"凡人修仙传","original_name":"凡人修仙传","first_air_date":"2020-07-25","poster_path":"/fanren.jpg"}]}`))
		case "/search/movie":
			_, _ = w.Write([]byte(`{"results":[]}`))
		case "/tv/106557":
			_, _ = w.Write([]byte(`{"id":106557,"name":"凡人修仙传","original_name":"凡人修仙传","status":"Returning Series","first_air_date":"2020-07-25","poster_path":"/fanren.jpg","overview":"韩立修仙之路","vote_average":8.6,"genres":[{"name":"动画"}],"seasons":[{"season_number":1,"name":"第 1 季","episode_count":124}],"translations":{"translations":[]}}`))
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer tmdbSrv.Close()

	// Mock PanSou server
	sampleMagnet := "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"
	pansouSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/api/health":
			_, _ = w.Write([]byte(`{"status":"ok","auth_enabled":false,"plugin_count":12,"channel_count":25,"plugins":["p1"],"channels":["c1"]}`))
		case "/api/search":
			resp := map[string]any{
				"success": true,
				"data": map[string]any{
					"total": 1,
					"merged_by_type": map[string]any{
						"magnet": []map[string]any{
							{"url": sampleMagnet, "note": "凡人修仙传 S01E01 2160P", "source": "tg:test"},
						},
					},
				},
			}
			_ = json.NewEncoder(w).Encode(resp)
		case "/api/check/links":
			resp := map[string]any{
				"results": []map[string]any{
					{"url": sampleMagnet, "state": "bad", "summary": "expired"},
				},
			}
			_ = json.NewEncoder(w).Encode(resp)
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer pansouSrv.Close()

	tmdbClient := tmdb.NewClient(tmdb.Config{APIKey: "test-key", BaseURL: tmdbSrv.URL})
	psClient := pansou.NewClient(pansou.Config{BaseURL: pansouSrv.URL})

	lm := lifecycle.NewManager()
	sse := NewSSEHub()
	coord := pan115.NewCoordinator(10*time.Millisecond, nil)
	jc := jobcenter.New(jobcenter.Config{})
	jc.Start(1, 1)
	defer jc.Drain(ctx)

	orch := orchestrator.New(ds, jc, psClient, sse, orchestrator.Config{ShadowMode: true})
	srv := NewServer(lm, sse, coord, "", "7.0.0-test")
	srv.AttachStore(ds)
	srv.AttachOrchestrator(orch)
	srv.AttachClients(tmdbClient, psClient)
	h := srv.Handler()

	// Login
	loginBody, _ := json.Marshal(map[string]any{"username": "automedia", "password": "automedia"})
	req := httptest.NewRequest(http.MethodPost, "/api/v1/auth/login", bytes.NewReader(loginBody))
	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	var loginResp struct {
		CSRFToken string `json:"csrfToken"`
	}
	_ = json.Unmarshal(rr.Body.Bytes(), &loginResp)
	cookie := rr.Result().Cookies()[0]

	// 1. Dashboard reports live PanSou & TMDB readiness
	req = httptest.NewRequest(http.MethodGet, "/api/v1/dashboard", nil)
	req.AddCookie(cookie)
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusOK {
		t.Fatalf("dashboard = %d, body = %s", rr.Code, rr.Body.String())
	}
	var dash struct {
		Connections struct {
			Pansou struct {
				Healthy      bool `json:"healthy"`
				PluginCount  int  `json:"pluginCount"`
				ChannelCount int  `json:"channelCount"`
			} `json:"pansou"`
			TMDB struct {
				Configured bool `json:"configured"`
			} `json:"tmdb"`
		} `json:"connections"`
	}
	_ = json.Unmarshal(rr.Body.Bytes(), &dash)
	if !dash.Connections.Pansou.Healthy || dash.Connections.Pansou.PluginCount != 12 || !dash.Connections.TMDB.Configured {
		t.Fatalf("unexpected dashboard connections: %+v", dash.Connections)
	}

	// 2. Test PanSou & TMDB endpoints
	for _, ep := range []string{"/api/v1/settings/test/pansou", "/api/v1/settings/test/tmdb"} {
		req = httptest.NewRequest(http.MethodPost, ep, nil)
		req.AddCookie(cookie)
		req.Header.Set("X-CSRF-Token", loginResp.CSRFToken)
		rr = httptest.NewRecorder()
		h.ServeHTTP(rr, req)
		if rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), `"status":"ok"`) {
			t.Fatalf("POST %s = %d, body = %s", ep, rr.Code, rr.Body.String())
		}
	}

	// 3. Discovery search + detail + subscription-preview
	req = httptest.NewRequest(http.MethodGet, "/api/v1/discovery/search?query=凡人修仙传", nil)
	req.AddCookie(cookie)
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), "凡人修仙传") {
		t.Fatalf("discovery search = %d, body = %s", rr.Code, rr.Body.String())
	}

	req = httptest.NewRequest(http.MethodGet, "/api/v1/discovery/tv/106557", nil)
	req.AddCookie(cookie)
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), "韩立修仙之路") {
		t.Fatalf("discovery detail = %d, body = %s", rr.Code, rr.Body.String())
	}

	req = httptest.NewRequest(http.MethodGet, "/api/v1/discovery/tv/106557/seasons/1/subscription-preview", nil)
	req.AddCookie(cookie)
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), `"followFromEpisode":null`) || !strings.Contains(rr.Body.String(), `"scheduleState":"unavailable"`) {
		t.Fatalf("subscription preview = %d, body = %s", rr.Code, rr.Body.String())
	}

	// 4. Create subscription + trigger prewarm -> verify live PanSou hits in job detail
	subBody, _ := json.Marshal(map[string]any{"title": "凡人修仙传", "tmdbId": 106557, "kind": "tv"})
	req = httptest.NewRequest(http.MethodPost, "/api/v1/subscriptions", bytes.NewReader(subBody))
	req.AddCookie(cookie)
	req.Header.Set("X-CSRF-Token", loginResp.CSRFToken)
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	var subResp struct {
		ID string `json:"id"`
	}
	_ = json.Unmarshal(rr.Body.Bytes(), &subResp)

	req = httptest.NewRequest(http.MethodPost, "/api/v1/subscriptions/"+subResp.ID+"/prewarm", nil)
	req.AddCookie(cookie)
	req.Header.Set("X-CSRF-Token", loginResp.CSRFToken)
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusAccepted {
		t.Fatalf("prewarm = %d, body = %s", rr.Code, rr.Body.String())
	}
	var prewarmResp struct {
		JobID string `json:"jobId"`
	}
	_ = json.Unmarshal(rr.Body.Bytes(), &prewarmResp)

	deadline := time.Now().Add(3 * time.Second)
	var finalSummary string
	var finalState string
	for time.Now().Before(deadline) {
		req = httptest.NewRequest(http.MethodGet, "/api/v1/jobs/"+prewarmResp.JobID, nil)
		req.AddCookie(cookie)
		rr = httptest.NewRecorder()
		h.ServeHTTP(rr, req)
		var detail struct {
			State   string `json:"state"`
			Summary string `json:"summary"`
		}
		_ = json.Unmarshal(rr.Body.Bytes(), &detail)
		finalState = detail.State
		finalSummary = detail.Summary
		if finalState == "succeeded" {
			break
		}
		time.Sleep(25 * time.Millisecond)
	}
	if finalState != "succeeded" || !strings.Contains(finalSummary, "盘搜 1 条") {
		t.Fatalf("prewarm job state=%q summary=%q", finalState, finalSummary)
	}

	// 5. Persisted resources list, detail, stats, and live PanSou link check -> link_negative_cache
	req = httptest.NewRequest(http.MethodGet, "/api/v1/resources?query=凡人", nil)
	req.AddCookie(cookie)
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusOK {
		t.Fatalf("resources list = %d, body = %s", rr.Code, rr.Body.String())
	}
	var resList struct {
		Total int `json:"total"`
		Items []struct {
			ID            string `json:"id"`
			CoverageLabel string `json:"coverageLabel"`
		} `json:"items"`
	}
	_ = json.Unmarshal(rr.Body.Bytes(), &resList)
	if resList.Total != 1 || len(resList.Items) != 1 || resList.Items[0].CoverageLabel != "S01E01" {
		t.Fatalf("unexpected resources list: %+v", resList)
	}

	req = httptest.NewRequest(http.MethodGet, "/api/v1/resources/"+resList.Items[0].ID, nil)
	req.AddCookie(cookie)
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), "tg:test") {
		t.Fatalf("resource detail = %d, body = %s", rr.Code, rr.Body.String())
	}

	req = httptest.NewRequest(http.MethodGet, "/api/v1/resources/"+resList.Items[0].ID+"/episode-resolution", nil)
	req.AddCookie(cookie)
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), `"status":"ambiguous"`) || !strings.Contains(rr.Body.String(), `"declaredEpisode":1`) {
		t.Fatalf("resource episode-resolution = %d, body = %s", rr.Code, rr.Body.String())
	}

	checkBody, _ := json.Marshal(map[string]any{"resourceId": resList.Items[0].ID})
	req = httptest.NewRequest(http.MethodPost, "/api/v1/resources/check", bytes.NewReader(checkBody))
	req.AddCookie(cookie)
	req.Header.Set("X-CSRF-Token", loginResp.CSRFToken)
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), `"invalid":1`) {
		t.Fatalf("resources check = %d, body = %s", rr.Code, rr.Body.String())
	}

	req = httptest.NewRequest(http.MethodGet, "/api/v1/resources/stats", nil)
	req.AddCookie(cookie)
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), `"permanentInvalidCount":1`) {
		t.Fatalf("resources stats = %d, body = %s", rr.Code, rr.Body.String())
	}

	// 6. Subscription detail reports prewarm count and gaps lists missing episodes
	req = httptest.NewRequest(http.MethodGet, "/api/v1/subscriptions/"+subResp.ID, nil)
	req.AddCookie(cookie)
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), `"resultCount":1`) {
		t.Fatalf("subscription detail = %d, body = %s", rr.Code, rr.Body.String())
	}

	req = httptest.NewRequest(http.MethodGet, "/api/v1/subscriptions/gaps", nil)
	req.AddCookie(cookie)
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusOK {
		t.Fatalf("gaps = %d, body = %s", rr.Code, rr.Body.String())
	}
}

func TestV6CompatOperationsAndLogs(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatalf("open dual store: %v", err)
	}
	defer ds.Close(ctx)

	lm := lifecycle.NewManager()
	sse := NewSSEHub()
	logs := logbuf.New(100)
	logs.Info("main", "v7 runtime test started")
	coord := pan115.NewCoordinator(10*time.Millisecond, nil)
	jc := jobcenter.New(jobcenter.Config{})
	jc.Start(1, 1)
	defer jc.Drain(ctx)

	orch := orchestrator.New(ds, jc, nil, sse, orchestrator.Config{ShadowMode: true})
	orch.SetLogBuffer(logs)
	srv := NewServer(lm, sse, coord, "", "7.0.0-test")
	srv.AttachStore(ds)
	srv.AttachOrchestrator(orch)
	srv.AttachLogBuffer(logs)
	h := srv.Handler()

	// Login
	loginBody, _ := json.Marshal(map[string]any{"username": "automedia", "password": "automedia"})
	req := httptest.NewRequest(http.MethodPost, "/api/v1/auth/login", bytes.NewReader(loginBody))
	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	var loginResp struct {
		CSRFToken string `json:"csrfToken"`
	}
	_ = json.Unmarshal(rr.Body.Bytes(), &loginResp)
	cookie := rr.Result().Cookies()[0]

	// 1. GET /api/v1/operations lists canonical ops
	req = httptest.NewRequest(http.MethodGet, "/api/v1/operations", nil)
	req.AddCookie(cookie)
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), "temp.organize.preview") {
		t.Fatalf("operations = %d, body = %s", rr.Code, rr.Body.String())
	}

	// 2. POST /api/v1/operations/temp.organize.preview/run -> 202 and job succeeds
	req = httptest.NewRequest(http.MethodPost, "/api/v1/operations/temp.organize.preview/run", nil)
	req.AddCookie(cookie)
	req.Header.Set("X-CSRF-Token", loginResp.CSRFToken)
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusAccepted {
		t.Fatalf("run preview = %d, body = %s", rr.Code, rr.Body.String())
	}
	var runResp struct {
		JobID string `json:"jobId"`
	}
	_ = json.Unmarshal(rr.Body.Bytes(), &runResp)

	deadline := time.Now().Add(3 * time.Second)
	var state string
	for time.Now().Before(deadline) {
		req = httptest.NewRequest(http.MethodGet, "/api/v1/jobs/"+runResp.JobID, nil)
		req.AddCookie(cookie)
		rr = httptest.NewRecorder()
		h.ServeHTTP(rr, req)
		var detail struct {
			State string `json:"state"`
		}
		_ = json.Unmarshal(rr.Body.Bytes(), &detail)
		state = detail.State
		if state == "succeeded" {
			break
		}
		time.Sleep(25 * time.Millisecond)
	}
	if state != "succeeded" {
		t.Fatalf("preview job state = %q, want succeeded", state)
	}

	// 3. Shadow-mode write guard blocks temp.organize (409) and emits WARNING log
	req = httptest.NewRequest(http.MethodPost, "/api/v1/operations/temp.organize/run", nil)
	req.AddCookie(cookie)
	req.Header.Set("X-CSRF-Token", loginResp.CSRFToken)
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusConflict {
		t.Fatalf("shadow guard status = %d, want 409", rr.Code)
	}

	// 4. PUT /api/v1/operations/subscription.reconcile/schedule persists toggle
	schedBody, _ := json.Marshal(map[string]any{"enabled": false, "cron": "*/15 * * * *"})
	req = httptest.NewRequest(http.MethodPut, "/api/v1/operations/subscription.reconcile/schedule", bytes.NewReader(schedBody))
	req.AddCookie(cookie)
	req.Header.Set("X-CSRF-Token", loginResp.CSRFToken)
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusOK {
		t.Fatalf("schedule update = %d, body = %s", rr.Code, rr.Body.String())
	}

	// 5. GET /api/v1/logs?level=all & ?level=problems returns structured entries
	req = httptest.NewRequest(http.MethodGet, "/api/v1/logs?level=all&limit=50", nil)
	req.AddCookie(cookie)
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), "v7 runtime test started") {
		t.Fatalf("logs all = %d, body = %s", rr.Code, rr.Body.String())
	}

	req = httptest.NewRequest(http.MethodGet, "/api/v1/logs?level=problems&limit=50", nil)
	req.AddCookie(cookie)
	rr = httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), "temp.organize") {
		t.Fatalf("logs problems = %d, body = %s", rr.Code, rr.Body.String())
	}
}

func TestV6SubscriptionEditAndEpisodeIdentity(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatalf("OpenDualStore: %v", err)
	}
	defer ds.Close(ctx)

	now := time.Now().UTC().Format(time.RFC3339)
	if err := ds.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(wctx, `
			INSERT INTO media_work (id, media_type, primary_tmdb_id, title, original_title, updated_at)
			VALUES ('tv:1001', 'tv', 1001, '三体', 'Three-Body', ?),
			       ('tv:2002', 'tv', 2002, '三体 动画版', 'Three-Body Animation', ?)
		`, now, now)
		if err != nil {
			return err
		}
		_, err = tx.ExecContext(wctx, `
			INSERT INTO media_episode (id, work_id, season_number, episode_number, air_date, title)
			VALUES ('tv:1001:S01E01', 'tv:1001', 1, 1, '2023-01-15', '第 1 集'),
			       ('tv:1001:S01E02', 'tv:1001', 1, 2, '2023-01-16', '第 2 集'),
			       ('tv:2002:S01E01', 'tv:2002', 1, 1, '2023-01-15', '别名第 1 集')
		`)
		if err != nil {
			return err
		}
		_, err = tx.ExecContext(wctx, `
			INSERT INTO subscription (id, work_id, season_number, status, quality_policy_json, source_pref_json, created_at, updated_at)
			VALUES ('sub_1001', 'tv:1001', 1, 'active', '{}', '{}', ?, ?)
		`, now, now)
		if err != nil {
			return err
		}
		_, err = tx.ExecContext(wctx, `
			INSERT INTO numbering_segment_rule (id, work_id, source_origin, source_season, source_ep_start, source_ep_end, target_season, target_ep_start, state, created_at, updated_at)
			VALUES ('rev_1', 'tv:1001', 'PanSou Release A', 1, 1, 2, 1, 1, 'active', ?, ?)
		`, now, now)
		return err
	}); err != nil {
		t.Fatalf("seed core: %v", err)
	}

	lm := lifecycle.NewManager()
	sse := NewSSEHub()
	logs := logbuf.New(100)
	coord := pan115.NewCoordinator(10*time.Millisecond, nil)
	jc := jobcenter.New(jobcenter.Config{})
	jc.Start(1, 1)
	defer jc.Drain(ctx)

	orch := orchestrator.New(ds, jc, nil, sse, orchestrator.Config{ShadowMode: true})
	srv := NewServer(lm, sse, coord, "", "7.0.0-test")
	srv.AttachStore(ds)
	srv.AttachOrchestrator(orch)
	srv.AttachLogBuffer(logs)
	h := srv.Handler()

	// Login
	loginBody, _ := json.Marshal(map[string]any{"username": "automedia", "password": "automedia"})
	req := httptest.NewRequest(http.MethodPost, "/api/v1/auth/login", bytes.NewReader(loginBody))
	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	var loginResp struct {
		CSRFToken string `json:"csrfToken"`
	}
	_ = json.Unmarshal(rr.Body.Bytes(), &loginResp)
	cookie := rr.Result().Cookies()[0]

	doReq := func(method, path string, body any) *httptest.ResponseRecorder {
		var rdr *bytes.Reader
		if body != nil {
			b, _ := json.Marshal(body)
			rdr = bytes.NewReader(b)
		} else {
			rdr = bytes.NewReader(nil)
		}
		rq := httptest.NewRequest(method, path, rdr)
		rq.AddCookie(cookie)
		if method != http.MethodGet {
			rq.Header.Set("X-CSRF-Token", loginResp.CSRFToken)
		}
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, rq)
		return rec
	}

	// 1. PUT /api/v1/subscriptions/{id} updates range, prefs, and pause/resume
	rec := doReq(http.MethodPut, "/api/v1/subscriptions/sub_1001", map[string]any{
		"wholeSeries":     true,
		"category":        "动漫",
		"startEpisode":    2,
		"preferredSource": "pansou",
		"resolution":      "4K",
		"quality":         "Dolby Vision,HEVC",
		"enabled":         false,
	})
	if rec.Code != http.StatusOK {
		t.Fatalf("PUT sub = %d, body = %s", rec.Code, rec.Body.String())
	}
	var subDetail map[string]any
	_ = json.Unmarshal(rec.Body.Bytes(), &subDetail)
	if subDetail["season"] != nil || subDetail["startEpisode"] != float64(2) || subDetail["preferredSource"] != "pansou" || subDetail["resolution"] != "4K" || subDetail["enabled"] != false {
		t.Fatalf("unexpected updated sub detail: %+v", subDetail)
	}

	// Clear preferredSource & resume
	rec = doReq(http.MethodPut, "/api/v1/subscriptions/sub_1001", map[string]any{
		"preferredSource": nil,
		"season":          1,
		"enabled":         true,
	})
	if rec.Code != http.StatusOK {
		t.Fatalf("PUT sub resume = %d, body = %s", rec.Code, rec.Body.String())
	}
	_ = json.Unmarshal(rec.Body.Bytes(), &subDetail)
	if subDetail["category"] != "动漫" || subDetail["preferredSource"] != nil || subDetail["season"] != float64(1) || subDetail["enabled"] != true {
		t.Fatalf("unexpected resumed sub detail: %+v", subDetail)
	}

	// 2. Archive -> Restore -> Restart -> History
	if rec := doReq(http.MethodDelete, "/api/v1/subscriptions/sub_1001", nil); rec.Code != http.StatusOK {
		t.Fatalf("DELETE archive = %d", rec.Code)
	}
	rec = doReq(http.MethodGet, "/api/v1/subscriptions/sub_1001", nil)
	_ = json.Unmarshal(rec.Body.Bytes(), &subDetail)
	if subDetail["archivedAt"] == nil {
		t.Fatalf("expected non-nil archivedAt after archive")
	}
	if rec := doReq(http.MethodPost, "/api/v1/subscriptions/sub_1001/restore", nil); rec.Code != http.StatusOK {
		t.Fatalf("POST restore = %d, body = %s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodPost, "/api/v1/subscriptions/sub_1001/restart", nil); rec.Code != http.StatusAccepted {
		t.Fatalf("POST restart = %d, body = %s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodGet, "/api/v1/subscriptions/sub_1001/history?offset=0", nil); rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"items"`) {
		t.Fatalf("GET history = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 3. TMDB Siblings add -> state -> map -> season-aliases -> reject
	if rec := doReq(http.MethodPost, "/api/v1/subscriptions/sub_1001/tmdb-siblings", map[string]any{"tmdbId": 2002, "title": "三体 动画版"}); rec.Code != http.StatusOK {
		t.Fatalf("POST sibling add = %d, body = %s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodPost, "/api/v1/subscriptions/sub_1001/tmdb-siblings/2002", map[string]any{"state": "duplicate"}); rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"date_ref"`) {
		t.Fatalf("POST sibling state = %d, body = %s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodPost, "/api/v1/subscriptions/sub_1001/tmdb-siblings/2002/map", nil); rec.Code != http.StatusOK {
		t.Fatalf("POST sibling map = %d, body = %s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodGet, "/api/v1/subscriptions/sub_1001/season-aliases", nil); rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "2002") {
		t.Fatalf("GET season-aliases = %d, body = %s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodPost, "/api/v1/subscriptions/sub_1001/episode-mapping/2002/reject", nil); rec.Code != http.StatusOK {
		t.Fatalf("POST reject = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 4. Episode Identities view, episodes, associate (with revision guard), withdraw, source-numbering-review
	rec = doReq(http.MethodGet, "/api/v1/episode-identities/1001", nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("GET identity = %d, body = %s", rec.Code, rec.Body.String())
	}
	var idView struct {
		Revision int `json:"revision"`
	}
	_ = json.Unmarshal(rec.Body.Bytes(), &idView)

	if rec := doReq(http.MethodGet, "/api/v1/episode-identities/1001/episodes?season=1", nil); rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "第 1 集") {
		t.Fatalf("GET identity episodes = %d, body = %s", rec.Code, rec.Body.String())
	}

	// Stale revision must return 409
	staleRec := doReq(http.MethodPut, "/api/v1/episode-identities/associations/assoc_stale", map[string]any{
		"primaryTmdbId":           1001,
		"secondaryTmdbId":         2002,
		"confirmedPrimaryTmdbId":  1001,
		"expectedPrimaryRevision": idView.Revision + 99,
		"pairs":                   []any{},
	})
	if staleRec.Code != http.StatusConflict {
		t.Fatalf("expected 409 on stale revision, got %d", staleRec.Code)
	}

	// Valid association with episode pair
	assocRec := doReq(http.MethodPut, "/api/v1/episode-identities/associations/assoc_1001_2002", map[string]any{
		"primaryTmdbId":           1001,
		"secondaryTmdbId":         2002,
		"confirmedPrimaryTmdbId":  1001,
		"expectedPrimaryRevision": idView.Revision,
		"pairs": []map[string]any{
			{
				"source": map[string]any{"tmdbId": 2002, "season": 1, "episode": 1},
				"target": map[string]any{"tmdbId": 1001, "season": 1, "episode": 1},
			},
		},
	})
	if assocRec.Code != http.StatusOK || !strings.Contains(assocRec.Body.String(), `"active"`) {
		t.Fatalf("PUT associate = %d, body = %s", assocRec.Code, assocRec.Body.String())
	}

	// Secondary episodes now show mappingState == "mapped"
	if rec := doReq(http.MethodGet, "/api/v1/episode-identities/2002/episodes", nil); rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"mapped"`) {
		t.Fatalf("GET secondary episodes = %d, body = %s", rec.Code, rec.Body.String())
	}

	// Withdraw association
	if rec := doReq(http.MethodPut, "/api/v1/episode-identities/associations/assoc_1001_2002/withdraw", map[string]any{}); rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"withdrawn"`) {
		t.Fatalf("PUT withdraw = %d, body = %s", rec.Code, rec.Body.String())
	}

	// Source numbering review GET & DELETE
	if rec := doReq(http.MethodGet, "/api/v1/episode-identities/1001/source-numbering-review", nil); rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "rev_1") {
		t.Fatalf("GET numbering review = %d, body = %s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodDelete, "/api/v1/episode-identities/1001/source-numbering-review/rev_1", nil); rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"revoked":true`) {
		t.Fatalf("DELETE numbering review = %d, body = %s", rec.Code, rec.Body.String())
	}
}

func TestV6SettingsPersistenceAndRestart(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatalf("OpenDualStore: %v", err)
	}
	defer ds.Close(ctx)

	pansouSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"status":"ok","auth_enabled":true,"plugin_count":8,"channel_count":15,"plugins":["p1"],"channels":["c1"]}`))
	}))
	defer pansouSrv.Close()

	tmdbSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"images":{"base_url":"https://images.fixture.invalid/","poster_sizes":["w185","original"]}}`))
	}))
	defer tmdbSrv.Close()

	lm := lifecycle.NewManager()
	sse := NewSSEHub()
	logs := logbuf.New(100)
	coord := pan115.NewCoordinator(10*time.Millisecond, nil)
	srv := NewServer(lm, sse, coord, "", "7.0.0-test")
	seedLegacyHTTPSettings(t, ds, `{"tgBotToken":"secret-tg-token","jobRetentionDays":90}`)
	attachTestConfig(t, srv, ds)
	srv.AttachStore(ds)
	srv.AttachLogBuffer(logs)
	h := srv.Handler()

	// Login
	loginBody, _ := json.Marshal(map[string]any{"username": "automedia", "password": "automedia"})
	req := httptest.NewRequest(http.MethodPost, "/api/v1/auth/login", bytes.NewReader(loginBody))
	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	var loginResp struct {
		CSRFToken string `json:"csrfToken"`
	}
	_ = json.Unmarshal(rr.Body.Bytes(), &loginResp)
	cookie := rr.Result().Cookies()[0]

	doReq := func(method, path string, body any) *httptest.ResponseRecorder {
		if path == "/api/v1/settings" && method == http.MethodPatch {
			snap, err := srv.configStore.Read(ctx)
			if err != nil {
				t.Fatal(err)
			}
			body = map[string]any{"expectedRevision": snap.Revision, "changes": body}
		}
		var rdr *bytes.Reader
		if body != nil {
			b, _ := json.Marshal(body)
			rdr = bytes.NewReader(b)
		} else {
			rdr = bytes.NewReader(nil)
		}
		rq := httptest.NewRequest(method, path, rdr)
		rq.AddCookie(cookie)
		if method != http.MethodGet {
			rq.Header.Set("X-CSRF-Token", loginResp.CSRFToken)
		}
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, rq)
		return rec
	}

	// 1. Invalid path or URL must return 400
	if rec := doReq(http.MethodPatch, "/api/v1/settings", map[string]any{"tempDir": "relative/path"}); rec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for relative tempDir, got %d", rec.Code)
	}
	if rec := doReq(http.MethodPatch, "/api/v1/settings", map[string]any{"redirectBaseURL": "not-a-url"}); rec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for invalid redirectBaseURL, got %d", rec.Code)
	}

	// 2. PATCH settings persists supported paths, limits, PanSou and TMDB without changing active clients
	rec := doReq(http.MethodPatch, "/api/v1/settings", map[string]any{
		"tempDir":          "/MediaTemp2",
		"targetDir":        "/Media2",
		"localMediaRoot":   "/mnt/media",
		"redirectBaseURL":  "http://192.168.0.4:1159",
		"pansouAPIAddress": pansouSrv.URL,
		"pansouToken":      "secret-pansou-token",
		"tmdbAPIKey":       "secret-tmdb-key",
		"tmdbAPIBaseURL":   tmdbSrv.URL,
		"logBufferSize":    5000,
	})
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"status":"ok"`) {
		t.Fatalf("PATCH settings = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 3. GET settings returns persisted values and masks all secrets
	rec = doReq(http.MethodGet, "/api/v1/settings", nil)
	body := rec.Body.String()
	if rec.Code != http.StatusOK || !strings.Contains(body, "/MediaTemp2") || !strings.Contains(body, `"jobRetentionDays":90`) || !strings.Contains(body, `"pansouTokenConfigured":true`) || !strings.Contains(body, `"tmdbAPIKeyConfigured":true`) {
		t.Fatalf("GET settings = %d, body = %s", rec.Code, body)
	}
	if strings.Contains(body, "secret-pansou-token") || strings.Contains(body, "secret-tmdb-key") || strings.Contains(body, "secret-tg-token") {
		t.Fatalf("settings leaked raw secret: %s", body)
	}

	// 4. Saving did not hot-swap clients. Restart builds workers & API from the same snapshot.
	if srv.getTMDBClient() != nil || srv.getPansouClient() != nil {
		t.Fatal("save silently replaced boot clients")
	}
	attachTestConfig(t, srv, ds)
	snap := srv.effectiveConfig
	srv.AttachClients(tmdb.NewClient(tmdb.Config{APIKey: snap.String("tmdbAPIKey"), BaseURL: snap.String("tmdbAPIBaseURL")}), pansou.NewClient(pansou.Config{Token: snap.String("pansouToken"), BaseURL: snap.String("pansouAPIAddress")}))

	if rec := doReq(http.MethodPost, "/api/v1/settings/test/pansou", map[string]any{}); rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"pluginCount":8`) {
		t.Fatalf("test pansou = %d, body = %s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodPost, "/api/v1/settings/test/tmdb", map[string]any{}); rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"status":"ok"`) {
		t.Fatalf("test tmdb = %d, body = %s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodPost, "/api/v1/settings/test/telegram", map[string]any{}); rec.Code != http.StatusNotImplemented || !strings.Contains(rec.Body.String(), `"status":"unsupported"`) {
		t.Fatalf("test telegram = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 5. Clearing supported secrets preserves unsupported historical credentials.
	if rec := doReq(http.MethodPatch, "/api/v1/settings", map[string]any{"pansouToken": nil, "tmdbAPIKey": nil}); rec.Code != http.StatusOK {
		t.Fatalf("clear secrets = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/settings", nil)
	if strings.Contains(rec.Body.String(), `"pansouTokenConfigured":true`) || strings.Contains(rec.Body.String(), `"tmdbAPIKeyConfigured":true`) || !strings.Contains(rec.Body.String(), `"tgBotTokenConfigured":true`) {
		t.Fatalf("expected cleared secrets, got %s", rec.Body.String())
	}
}

func TestV6DecisionInboxAndTaskControls(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatalf("OpenDualStore: %v", err)
	}
	defer ds.Close(ctx)

	now := time.Now().UTC().Format(time.RFC3339)
	if err := ds.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		if _, err := tx.ExecContext(wctx, `
			INSERT INTO media_work (id, media_type, primary_tmdb_id, title, original_title, updated_at)
			VALUES ('tv:3003', 'tv', 3003, '遮天', 'Shrouding the Heavens', ?)
		`, now); err != nil {
			return err
		}
		if _, err := tx.ExecContext(wctx, `
			INSERT INTO media_episode (id, work_id, season_number, episode_number, air_date, title)
			VALUES ('tv:3003:S01E01', 'tv:3003', 1, 1, '2023-05-03', '第 1 集'),
			       ('tv:3003:S01E02', 'tv:3003', 1, 2, '2023-05-10', '第 2 集')
		`); err != nil {
			return err
		}
		_, err := tx.ExecContext(wctx, `
			INSERT INTO subscription (id, work_id, season_number, status, quality_policy_json, source_pref_json, created_at, updated_at)
			VALUES ('sub_3003', 'tv:3003', 1, 'active', '{}', '{}', ?, ?)
		`, now, now)
		return err
	}); err != nil {
		t.Fatalf("seed core: %v", err)
	}

	shareOK := "code115://sw_ok_3003"
	shareDead := "code115://sw_dead_3003"
	if err := ds.Runtime.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		if _, err := tx.ExecContext(wctx, `
			INSERT INTO acquisition_order (
				id, work_id, canonical_episode_id, trigger_type, trigger_ref_id, lane, stage, status,
				active_lock_key, failure_code, failure_reason, retry_count, created_at, updated_at
			) VALUES (
				'ord_3003_e1', 'tv:3003', 'tv:3003:S01E01', 'subscription', 'sub_3003', 'express', 'select', 'waiting_user',
				'tv:3003:S01E01', 'ambiguous_source', '存在多个候选源需要人工选择', 0, ?, ?
			)
		`, now, now); err != nil {
			return err
		}
		if _, err := tx.ExecContext(wctx, `
			INSERT INTO discovered_resource (
				id, work_id, work_title, subscription_id, title, share_url, access_code,
				link_type, provider, source_name, matched, blocked, resolve_reason,
				coverage_label, link_state, published_at, checked_at, created_at, updated_at
			) VALUES
				('res_ok_1', 'tv:3003', '遮天', 'sub_3003', '遮天 S01E01 4K', ?, '1234', 'pan115_share', 'pansou', 'tg:zhetian', 1, 0, 'matched', 'S01E01', 'unchecked', ?, '', ?, ?),
				('res_dead_1', 'tv:3003', '遮天', 'sub_3003', '遮天 S01E01 失效', ?, '', 'pan115_share', 'pansou', 'tg:zhetian', 1, 0, 'matched', 'S01E01', 'permanent_invalid', ?, '', ?, ?)
		`, shareOK, now, now, now, shareDead, now, now, now); err != nil {
			return err
		}
		if _, err := tx.ExecContext(wctx, `
			INSERT INTO transfer_execution (
				id, provider, transfer_mode, canonical_link_key, source_url, idempotency_key,
				isolated_dir_path, state, received_files_json, error_code, error_message, created_at, updated_at
			) VALUES (
				'tr_3003_1', 'pan115', 'share_receive', 'sw_ok_3003', ?, 'idem_3003_1',
				'/MediaTemp/_am_job_tr_3003_1', 'ready', '[{"id":"f1","path":"/MediaTemp/_am_job_tr_3003_1/S01E01.mkv","state":"received"}]',
				'', '', ?, ?
			)
		`, shareOK, now, now); err != nil {
			return err
		}
		_, err := tx.ExecContext(wctx, `INSERT INTO order_transfer_link (order_id, transfer_id) VALUES ('ord_3003_e1', 'tr_3003_1')`)
		return err
	}); err != nil {
		t.Fatalf("seed runtime: %v", err)
	}

	newShareCode := "sw_new_3003"
	pansouSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/api/search":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"success": true,
				"data": map[string]any{
					"total": 1,
					"merged_by_type": map[string]any{
						"115": []map[string]any{
							{"url": newShareCode, "note": "遮天 S01E01 2160P HQ", "source": "tg:fresh", "password": "abcd"},
						},
					},
				},
			})
		case "/api/check/links":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"results": []map[string]any{
					{"url": shareOK, "state": "ok"},
					{"url": "code115://" + newShareCode + "?password=abcd", "state": "ok"},
				},
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer pansouSrv.Close()

	psClient := pansou.NewClient(pansou.Config{BaseURL: pansouSrv.URL})
	lm := lifecycle.NewManager()
	sse := NewSSEHub()
	logs := logbuf.New(100)
	coord := pan115.NewCoordinator(10*time.Millisecond, nil)
	jc := jobcenter.New(jobcenter.Config{})
	jc.Start(1, 1)
	defer jc.Drain(ctx)

	orch := orchestrator.New(ds, jc, psClient, sse, orchestrator.Config{ShadowMode: true})
	srv := NewServer(lm, sse, coord, "", "7.0.0-test")
	srv.AttachStore(ds)
	srv.AttachOrchestrator(orch)
	srv.AttachClients(nil, psClient)
	srv.AttachLogBuffer(logs)
	h := srv.Handler()

	// Login
	loginBody, _ := json.Marshal(map[string]any{"username": "automedia", "password": "automedia"})
	req := httptest.NewRequest(http.MethodPost, "/api/v1/auth/login", bytes.NewReader(loginBody))
	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	var loginResp struct {
		CSRFToken string `json:"csrfToken"`
	}
	_ = json.Unmarshal(rr.Body.Bytes(), &loginResp)
	cookie := rr.Result().Cookies()[0]

	doReq := func(method, path string, body any) *httptest.ResponseRecorder {
		var rdr *bytes.Reader
		if body != nil {
			b, _ := json.Marshal(body)
			rdr = bytes.NewReader(b)
		} else {
			rdr = bytes.NewReader(nil)
		}
		rq := httptest.NewRequest(method, path, rdr)
		rq.AddCookie(cookie)
		if method != http.MethodGet {
			rq.Header.Set("X-CSRF-Token", loginResp.CSRFToken)
		}
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, rq)
		return rec
	}

	// 1. Decision Inbox, Reviews Page & Upgrade Reviews
	rec := doReq(http.MethodGet, "/api/v1/reviews/inbox?scope=all&limit=20", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "ord_3003_e1") || !strings.Contains(rec.Body.String(), "遮天 S01E01") || !strings.Contains(rec.Body.String(), `"reason":"source_choice"`) || !strings.Contains(rec.Body.String(), `"id":"media:ord_3003_e1"`) {
		t.Fatalf("reviews inbox = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/reviews/page?limit=10", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "ord_3003_e1") {
		t.Fatalf("reviews page = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/reviews?scope=upgrade", nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("reviews upgrade = %d, body = %s", rec.Code, rec.Body.String())
	}

	for _, prefix := range []string{"media:", "job:"} {
		detail := doReq(http.MethodGet, "/api/v1/jobs/"+prefix+"ord_3003_e1", nil)
		if detail.Code != 200 || !strings.Contains(detail.Body.String(), `"domainTaskId":"ord_3003_e1"`) {
			t.Fatalf("missing decision detail %s", detail.Body.String())
		}
	}

	// 2. Subscription detail & gaps expose real taskId
	rec = doReq(http.MethodGet, "/api/v1/subscriptions/sub_3003", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "ord_3003_e1") {
		t.Fatalf("sub detail missing real taskId: %s", rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/subscriptions/gaps?subscriptionId=sub_3003", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"group":"review"`) {
		t.Fatalf("sub gaps missing review group: %s", rec.Body.String())
	}

	// 3. Task detail, candidates, refresh & check
	rec = doReq(http.MethodGet, "/api/v1/tasks/ord_3003_e1", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"stage":"select"`) {
		t.Fatalf("task detail = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/tasks/ord_3003_e1/candidates", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "res_ok_1") {
		t.Fatalf("task candidates = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodPost, "/api/v1/tasks/ord_3003_e1/candidates/refresh", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "tg:fresh") {
		t.Fatalf("candidates refresh = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodPost, "/api/v1/tasks/ord_3003_e1/candidates/check", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"checked":2`) {
		t.Fatalf("candidates check = %d, body = %s", rec.Code, rec.Body.String())
	}

	// Simulate a catalog projection left behind by an older process. Neither
	// the user-selected override nor a fresh server process may bypass the durable mark.
	if err := ds.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		if _, e := tx.Exec("UPDATE discovered_resource SET link_state='available' WHERE id='res_dead_1'"); e != nil {
			return e
		}
		_, e := tx.Exec("INSERT OR REPLACE INTO link_negative_cache(canonical_link_key,reason_code,created_at) VALUES(?,'pansou_dead','fixture')", shareDead)
		return e
	}); err != nil {
		t.Fatal(err)
	}
	if rec := doReq(http.MethodPost, "/api/v1/tasks/ord_3003_e1/select-candidate", map[string]any{"candidateId": "res_dead_1", "force": true}); rec.Code != 409 || !strings.Contains(rec.Body.String(), "已失效") {
		t.Fatalf("projected live overrode durable death: %d %s", rec.Code, rec.Body.String())
	}

	// 4. Select candidate: reject dead without force (409), reject stale expectedDecisionAt (409), succeed in shadow mode
	if rec := doReq(http.MethodPost, "/api/v1/tasks/ord_3003_e1/select-candidate", map[string]any{"candidateId": "res_dead_1"}); rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 for dead candidate without force, got %d", rec.Code)
	}
	if rec := doReq(http.MethodPost, "/api/v1/tasks/ord_3003_e1/select-candidate", map[string]any{"candidateId": "res_ok_1", "expectedDecisionAt": "1999-01-01T00:00:00Z"}); rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 for stale expectedDecisionAt, got %d", rec.Code)
	}
	rec = doReq(http.MethodPost, "/api/v1/tasks/ord_3003_e1/select-candidate", map[string]any{"candidateId": "res_ok_1", "expectedDecisionAt": now})
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"status":"shadow_recorded"`) {
		t.Fatalf("select candidate shadow = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 5. Transfer files, prior-file preflight & shadow-guarded write endpoints
	rec = doReq(http.MethodGet, "/api/v1/tasks/ord_3003_e1/transfer-files?verify=true", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "S01E01.mkv") {
		t.Fatalf("transfer files = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/tasks/ord_3003_e1/prior-file-preflight", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"reasonCode":"no_local_candidate"`) {
		t.Fatalf("prior-file-preflight = %d, body = %s", rec.Code, rec.Body.String())
	}
	for _, act := range []string{"confirm-file", "adopt-existing", "replace-source", "recheck-transfer-files"} {
		if rec := doReq(http.MethodPost, "/api/v1/tasks/ord_3003_e1/"+act, map[string]any{}); rec.Code != http.StatusConflict {
			t.Fatalf("expected 409 shadow guard for %s, got %d", act, rec.Code)
		}
	}

	// 6. Retry, Batch Retry (including virtual episode ID) & Cancel
	if rec := doReq(http.MethodPost, "/api/v1/tasks/ord_3003_e1/retry", nil); rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"retryCount":1`) || !strings.Contains(rec.Body.String(), `"selectedResourceId":null`) {
		t.Fatalf("task retry = %d, body = %s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodPost, "/api/v1/tasks/batch-retry", map[string]any{"taskIds": []string{"ord_3003_e1", "tv:3003:S01E02"}}); rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"retried":2`) {
		t.Fatalf("batch retry = %d, body = %s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodPost, "/api/v1/tasks/ord_3003_e1/cancel", nil); rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"status":"cancelled"`) {
		t.Fatalf("task cancel = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 7. Transfer Batch List & Detail
	if rec := doReq(http.MethodGet, "/api/v1/transfers", nil); rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "tr_3003_1") {
		t.Fatalf("transfers list = %d, body = %s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodGet, "/api/v1/transfers/tr_3003_1", nil); rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"work_title":"遮天"`) || !strings.Contains(rec.Body.String(), "S01E01.mkv") {
		t.Fatalf("transfer detail = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 8. Pack Fill endpoints (shadow-guarded)
	if rec := doReq(http.MethodGet, "/api/v1/subscriptions/sub_3003/pack/scan", nil); rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"scan":null`) {
		t.Fatalf("pack scan resume = %d, body = %s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodPost, "/api/v1/subscriptions/sub_3003/pack/scan", map[string]any{"url": shareOK}); rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 shadow guard for pack scan start, got %d", rec.Code)
	}
	if rec := doReq(http.MethodPost, "/api/v1/subscriptions/sub_3003/pack/commit", map[string]any{"url": shareOK}); rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 shadow guard for pack commit, got %d", rec.Code)
	}
	if rec := doReq(http.MethodGet, "/api/v1/subscriptions/sub_3003/pack/operations/missing_op", nil); rec.Code != http.StatusNotFound {
		t.Fatalf("expected 404 for unknown pack operation, got %d", rec.Code)
	}
}

func TestV6UpgradesStorageAndRecycle(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatalf("OpenDualStore: %v", err)
	}
	defer ds.Close(ctx)

	now := time.Now().UTC().Format(time.RFC3339)
	if err := ds.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		if _, err := tx.ExecContext(wctx, `
			INSERT INTO media_work (id, media_type, primary_tmdb_id, title, original_title, updated_at)
			VALUES ('tv:4004', 'tv', 4004, '吞噬星空', 'Swallowed Star', ?)
		`, now); err != nil {
			return err
		}
		if _, err := tx.ExecContext(wctx, `
			INSERT INTO media_episode (id, work_id, season_number, episode_number, air_date, title)
			VALUES ('tv:4004:S01E01', 'tv:4004', 1, 1, '2020-11-29', '第 1 集')
		`); err != nil {
			return err
		}
		_, err := tx.ExecContext(wctx, `
			INSERT INTO media_asset (
				id, work_id, episode_id, remote_id, remote_path, strm_path, file_size_bytes,
				resolution, hdr_format, bit_depth, status, created_at, updated_at
			) VALUES
				('ast_4004_active', 'tv:4004', 'tv:4004:S01E01', 'fid_4004_active', '/Media/吞噬星空/S01E01.2160p.mkv', '/strm/吞噬星空/S01E01.strm', 4294967296, '2160p', 'HDR10', 10, 'active', ?, ?),
				('ast_4004_replaced', 'tv:4004', 'tv:4004:S01E01', 'fid_4004_replaced', '/Media/吞噬星空/S01E01.1080p.mkv', '/strm/吞噬星空/S01E01.old.strm', 2147483648, '1080p', '', 8, 'replaced', ?, ?)
		`, now, now, now, now)
		return err
	}); err != nil {
		t.Fatalf("seed core: %v", err)
	}

	if err := ds.Runtime.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(wctx, `
			INSERT INTO transfer_execution (
				id, provider, transfer_mode, canonical_link_key, source_url, idempotency_key,
				isolated_dir_path, state, received_files_json, error_code, error_message, created_at, updated_at
			) VALUES (
				'tr_4004_1', 'pan115', 'share_receive', 'sw_4004', 'code115://sw_4004', 'idem_4004_1',
				'/MediaTemp/_am_job_tr_4004_1', 'ready', '[{"id":"f1","path":"S01E01.mkv"}]',
				'', '', ?, ?
			)
		`, now, now)
		return err
	}); err != nil {
		t.Fatalf("seed runtime: %v", err)
	}

	lm := lifecycle.NewManager()
	sse := NewSSEHub()
	logs := logbuf.New(100)
	coord := pan115.NewCoordinator(10*time.Millisecond, nil)
	jc := jobcenter.New(jobcenter.Config{})
	jc.Start(1, 1)
	defer jc.Drain(ctx)

	orch := orchestrator.New(ds, jc, nil, sse, orchestrator.Config{ShadowMode: true})
	srv := NewServer(lm, sse, coord, "", "7.0.0-test")
	srv.AttachStore(ds)
	srv.AttachOrchestrator(orch)
	srv.AttachLogBuffer(logs)
	h := srv.Handler()

	// Login
	loginBody, _ := json.Marshal(map[string]any{"username": "automedia", "password": "automedia"})
	req := httptest.NewRequest(http.MethodPost, "/api/v1/auth/login", bytes.NewReader(loginBody))
	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	var loginResp struct {
		CSRFToken string `json:"csrfToken"`
	}
	_ = json.Unmarshal(rr.Body.Bytes(), &loginResp)
	cookie := rr.Result().Cookies()[0]

	doReq := func(method, path string, body any) *httptest.ResponseRecorder {
		var rdr *bytes.Reader
		if body != nil {
			b, _ := json.Marshal(body)
			rdr = bytes.NewReader(b)
		} else {
			rdr = bytes.NewReader(nil)
		}
		rq := httptest.NewRequest(method, path, rdr)
		rq.AddCookie(cookie)
		if method != http.MethodGet {
			rq.Header.Set("X-CSRF-Token", loginResp.CSRFToken)
		}
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, rq)
		return rec
	}

	// 1. Capabilities & Assets & Shadow-guarded asset bind
	rec := doReq(http.MethodGet, "/api/v1/upgrade-capabilities", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"automaticAcquisition":false`) {
		t.Fatalf("upgrade-capabilities = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/upgrade-assets", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "ast_4004_active") {
		t.Fatalf("upgrade-assets = %d, body = %s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodPost, "/api/v1/upgrade-assets/ast_4004_active/bind", map[string]any{"ownership": "user", "confirm": true}); rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 shadow guard for asset bind, got %d", rec.Code)
	}

	// 2. Upgrade Rules CRUD + Shadow Guard + Version Guard + Check & Receipt
	if rec := doReq(http.MethodPost, "/api/v1/upgrade-rules", map[string]any{
		"enabled": true,
		"policy":  map[string]any{"kind": "tv", "tmdbId": 4004, "season": 1, "autoAcquire": true},
	}); rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 shadow guard for autoAcquire rule, got %d", rec.Code)
	}

	rec = doReq(http.MethodPost, "/api/v1/upgrade-rules", map[string]any{
		"enabled": true,
		"policy":  map[string]any{"kind": "tv", "tmdbId": 4004, "season": 1, "minResolution": 2160},
	})
	if rec.Code != http.StatusOK {
		t.Fatalf("create rule = %d, body = %s", rec.Code, rec.Body.String())
	}
	var createdRule struct {
		ID      string `json:"id"`
		Version int    `json:"version"`
	}
	_ = json.Unmarshal(rec.Body.Bytes(), &createdRule)
	if createdRule.ID == "" || createdRule.Version != 1 {
		t.Fatalf("unexpected created rule: %+v", createdRule)
	}

	// Stale version -> 409
	if rec := doReq(http.MethodPatch, "/api/v1/upgrade-rules/"+createdRule.ID, map[string]any{"version": 99, "enabled": false}); rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 on stale rule version, got %d", rec.Code)
	}

	// Valid patch -> version 2
	rec = doReq(http.MethodPatch, "/api/v1/upgrade-rules/"+createdRule.ID, map[string]any{"version": 1, "enabled": false})
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"version":2`) {
		t.Fatalf("patch rule = %d, body = %s", rec.Code, rec.Body.String())
	}

	// Rule check -> creates preview run + receipt
	rec = doReq(http.MethodPost, "/api/v1/upgrade-rules/"+createdRule.ID+"/check", map[string]any{"operationId": "chk_test_1", "version": 2})
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"state":"checked"`) {
		t.Fatalf("rule check = %d, body = %s", rec.Code, rec.Body.String())
	}
	var checkResp struct {
		RunID string `json:"runId"`
	}
	_ = json.Unmarshal(rec.Body.Bytes(), &checkResp)
	if checkResp.RunID == "" {
		t.Fatalf("expected runId from rule check")
	}

	rec = doReq(http.MethodGet, "/api/v1/upgrade-rules/"+createdRule.ID+"/checks/chk_test_1", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), checkResp.RunID) {
		t.Fatalf("rule check receipt = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 3. Upgrade Runs Page, Legacy List, Manual Preview & Detail
	rec = doReq(http.MethodGet, "/api/v1/upgrade-runs/page?limit=10", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), checkResp.RunID) || !strings.Contains(rec.Body.String(), `"total":1`) {
		t.Fatalf("upgrade-runs page = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/upgrade-runs/"+checkResp.RunID, nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "ast_4004_active") {
		t.Fatalf("upgrade-run detail = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodPost, "/api/v1/upgrade-runs", map[string]any{
		"policy":    map[string]any{"kind": "tv", "tmdbId": 4004, "season": 1},
		"scopeMode": "selected",
		"assets":    []string{"ast_4004_active"},
	})
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"id":"urun_`) {
		t.Fatalf("manual upgrade run = %d, body = %s", rec.Code, rec.Body.String())
	}

	// Delete rule
	if rec := doReq(http.MethodDelete, "/api/v1/upgrade-rules/"+createdRule.ID, map[string]any{"version": 2}); rec.Code != http.StatusOK {
		t.Fatalf("delete rule = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 4. Storage Resources (files, recycle, transfers) & Recycle Bin Decisions
	for _, view := range []string{"files", "recycle", "transfers"} {
		rec = doReq(http.MethodGet, "/api/v1/storage/resources?view="+view, nil)
		if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"total":`) {
			t.Fatalf("storage resources view=%s -> %d, body = %s", view, rec.Code, rec.Body.String())
		}
	}
	rec = doReq(http.MethodGet, "/api/v1/recycle-entries", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "ast_4004_replaced") {
		t.Fatalf("recycle-entries = %d, body = %s", rec.Code, rec.Body.String())
	}
	// Restore/confirm blocked in shadow mode (409)
	if rec := doReq(http.MethodPost, "/api/v1/recycle-entries/ast_4004_replaced/restore", map[string]any{"version": 1}); rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 shadow guard for recycle restore, got %d", rec.Code)
	}
	// Stale version -> 409
	if rec := doReq(http.MethodPost, "/api/v1/recycle-entries/ast_4004_replaced/keep", map[string]any{"version": 99, "operationId": "rop_stale"}); rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 on stale recycle version, got %d", rec.Code)
	}
	// Valid keep -> version 2 + operation receipt
	rec = doReq(http.MethodPost, "/api/v1/recycle-entries/ast_4004_replaced/keep", map[string]any{"operationId": "rop_keep_1", "version": 1})
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"state":"kept"`) {
		t.Fatalf("recycle keep = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/recycle-entries/ast_4004_replaced/operations/rop_keep_1", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"state":"kept"`) {
		t.Fatalf("recycle op receipt = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 5. Temp Import endpoints
	if rec := doReq(http.MethodGet, "/api/v1/temp-import/runs/latest", nil); rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"state":"idle"`) {
		t.Fatalf("temp-import latest = %d, body = %s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodGet, "/api/v1/temp-import/sources", nil); rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"/MediaTemp"`) {
		t.Fatalf("temp-import sources = %d, body = %s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodPost, "/api/v1/temp-import/runs", map[string]any{}); rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 shadow guard for temp-import start, got %d", rec.Code)
	}
}

func TestV6IntegrationsAndSystemEndpoints(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatalf("OpenDualStore: %v", err)
	}
	defer ds.Close(ctx)

	now := time.Now().UTC().Format(time.RFC3339)
	if err := ds.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		if _, err := tx.ExecContext(wctx, `
			INSERT INTO media_work (id, media_type, primary_tmdb_id, title, original_title, updated_at)
			VALUES ('tv:5005', 'tv', 5005, '灵笼', 'Ling Cage', ?)
		`, now); err != nil {
			return err
		}
		if _, err := tx.ExecContext(wctx, `
			INSERT INTO media_episode (id, work_id, season_number, episode_number, air_date, title)
			VALUES ('tv:5005:S01E01', 'tv:5005', 1, 1, '2019-07-13', '第 1 集')
		`); err != nil {
			return err
		}
		_, err := tx.ExecContext(wctx, `
			INSERT INTO media_asset (
				id, work_id, episode_id, remote_id, remote_path, strm_path, file_size_bytes,
				status, created_at, updated_at
			) VALUES (
				'ast_5005_orphan', 'tv:5005', 'tv:5005:S01E01', 'fid_5005', '/Media/灵笼/S01E01.mkv', '/strm/灵笼/S01E01.strm', 1024,
				'missing', ?, ?
			)
		`, now, now)
		return err
	}); err != nil {
		t.Fatalf("seed core: %v", err)
	}

	extSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`<rss><channel><title>OK</title></channel></rss>`))
	}))
	defer extSrv.Close()

	lm := lifecycle.NewManager()
	sse := NewSSEHub()
	logs := logbuf.New(100)
	coord := pan115.NewCoordinator(10*time.Millisecond, nil)
	jc := jobcenter.New(jobcenter.Config{})
	jc.Start(1, 1)
	defer jc.Drain(ctx)

	orch := orchestrator.New(ds, jc, nil, sse, orchestrator.Config{ShadowMode: true})
	srv := NewServer(lm, sse, coord, "", "7.0.0-test")
	srv.AttachStore(ds)
	srv.AttachOrchestrator(orch)
	srv.AttachLogBuffer(logs)
	h := srv.Handler()

	// Login
	loginBody, _ := json.Marshal(map[string]any{"username": "automedia", "password": "automedia"})
	req := httptest.NewRequest(http.MethodPost, "/api/v1/auth/login", bytes.NewReader(loginBody))
	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	var loginResp struct {
		CSRFToken string `json:"csrfToken"`
	}
	_ = json.Unmarshal(rr.Body.Bytes(), &loginResp)
	cookie := rr.Result().Cookies()[0]

	doReq := func(method, path string, body any) *httptest.ResponseRecorder {
		var rdr *bytes.Reader
		if body != nil {
			b, _ := json.Marshal(body)
			rdr = bytes.NewReader(b)
		} else {
			rdr = bytes.NewReader(nil)
		}
		rq := httptest.NewRequest(method, path, rdr)
		rq.AddCookie(cookie)
		if method != http.MethodGet {
			rq.Header.Set("X-CSRF-Token", loginResp.CSRFToken)
		}
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, rq)
		return rec
	}

	// 1. Account update (wrong currentPassword -> 400; valid -> 200)
	if rec := doReq(http.MethodPost, "/api/v1/auth/account", map[string]any{"username": "automedia", "currentPassword": "wrong", "newPassword": "newpassword12"}); rec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 on wrong password, got %d", rec.Code)
	}
	if rec := doReq(http.MethodPost, "/api/v1/auth/account", map[string]any{"username": "admin_v7", "currentPassword": "automedia", "newPassword": "newpassword12"}); rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"username":"admin_v7"`) {
		t.Fatalf("account update = %d, body = %s", rec.Code, rec.Body.String())
	}

	// All sessions are revoked by the account change; the rest of the test uses a new login.
	cookie, loginResp.CSRFToken = authLoginFixture(t, srv, "admin_v7", "newpassword12", false)

	// 2. 115 Drive shadow-guarded endpoints
	for _, ep := range []struct {
		method string
		path   string
	}{
		{http.MethodGet, "/api/v1/drives/115/folders?cid=0"},
		{http.MethodGet, "/api/v1/drives/115/qrcode/token?app=web"},
		{http.MethodPost, "/api/v1/drives/default/test"},
		{http.MethodPost, "/api/v1/drives/default/capabilities/check"},
		{http.MethodPost, "/api/v1/drives/default/transfer-test"},
		{http.MethodDelete, "/api/v1/drives/default"},
	} {
		if rec := doReq(ep.method, ep.path, map[string]any{}); rec.Code != http.StatusConflict {
			t.Fatalf("expected 409 shadow guard for %s %s, got %d", ep.method, ep.path, rec.Code)
		}
	}

	// 3. External Sources CRUD + draft/saved HTTP connectivity test + token masking
	if rec := doReq(http.MethodPost, "/api/v1/external-sources/test", map[string]any{"kind": "rss", "url": extSrv.URL}); rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"ok":true`) {
		t.Fatalf("external source draft test = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec := doReq(http.MethodPost, "/api/v1/external-sources", map[string]any{
		"name":    "测试 RSS",
		"kind":    "rss",
		"url":     extSrv.URL,
		"token":   "super-secret-ext-token",
		"enabled": true,
	})
	if rec.Code != http.StatusOK || strings.Contains(rec.Body.String(), "super-secret-ext-token") || !strings.Contains(rec.Body.String(), `"tokenConfigured":true`) {
		t.Fatalf("external source create = %d, body = %s", rec.Code, rec.Body.String())
	}
	var createdExt struct {
		ID string `json:"id"`
	}
	_ = json.Unmarshal(rec.Body.Bytes(), &createdExt)
	if rec := doReq(http.MethodPost, "/api/v1/external-sources/"+createdExt.ID+"/test", nil); rec.Code != http.StatusOK {
		t.Fatalf("external source saved test = %d, body = %s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodPatch, "/api/v1/external-sources/"+createdExt.ID, map[string]any{"enabled": false, "clearToken": true}); rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"tokenConfigured":false`) {
		t.Fatalf("external source patch = %d, body = %s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodDelete, "/api/v1/external-sources/"+createdExt.ID, nil); rec.Code != http.StatusOK {
		t.Fatalf("external source delete = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 4. Player Subscriptions GET / PUT / DELETE sessions
	rec = doReq(http.MethodGet, "/api/v1/player-subscriptions", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"username":"admin_v7"`) {
		t.Fatalf("player-subscriptions get = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodPut, "/api/v1/player-subscriptions", map[string]any{"enabled": true, "allowRemove": true})
	if rec.Code != http.StatusForbidden {
		t.Fatalf("player-subscriptions put = %d, body = %s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodDelete, "/api/v1/player-subscriptions/sessions", nil); rec.Code != http.StatusForbidden {
		t.Fatalf("player-subscriptions revoke = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 5. Telegram channels preview, CRUD, status & shadow-guarded sync
	rec = doReq(http.MethodPost, "/api/v1/telegram/channels/preview", map[string]any{"raw": "@my_anime_ch\ninvalid_line"})
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"canSave":true`) || !strings.Contains(rec.Body.String(), `"canSave":false`) {
		t.Fatalf("telegram preview = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodPost, "/api/v1/telegram/channels", map[string]any{"raw": "@my_anime_ch", "trustScore": 80})
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "@my_anime_ch") {
		t.Fatalf("telegram create = %d, body = %s", rec.Code, rec.Body.String())
	}
	var tgSaved []struct {
		ID string `json:"id"`
	}
	_ = json.Unmarshal(rec.Body.Bytes(), &tgSaved)
	if len(tgSaved) != 1 {
		t.Fatalf("expected 1 saved tg channel, got %d", len(tgSaved))
	}
	if rec := doReq(http.MethodPatch, "/api/v1/telegram/channels/"+tgSaved[0].ID, map[string]any{"enabled": false}); rec.Code != http.StatusOK {
		t.Fatalf("telegram patch = %d, body = %s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodDelete, "/api/v1/telegram/channels/"+tgSaved[0].ID, nil); rec.Code != http.StatusOK {
		t.Fatalf("telegram delete = %d, body = %s", rec.Code, rec.Body.String())
	}
	for _, ep := range []string{"/api/v1/telegram/account", "/api/v1/telegram/index/status", "/api/v1/telegram/access-codes/status", "/api/v1/telegram/access-codes/reconcile/status"} {
		if rec := doReq(http.MethodGet, ep, nil); rec.Code != http.StatusOK {
			t.Fatalf("GET %s = %d", ep, rec.Code)
		}
	}
	if rec := doReq(http.MethodPost, "/api/v1/telegram/sync", map[string]any{}); rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 shadow guard for telegram sync, got %d", rec.Code)
	}

	// 6. STRM Orphans list & shadow-guarded delete/generate/rebuild
	rec = doReq(http.MethodGet, "/api/v1/system/strm/orphans", nil)
	if rec.Code != http.StatusOK || strings.Contains(rec.Body.String(), "/strm/灵笼/S01E01.strm") || !strings.Contains(rec.Body.String(), `"state":"unverified"`) {
		t.Fatalf("strm orphans = %d, body = %s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodPost, "/api/v1/system/strm/orphans/delete", map[string]any{"paths": []string{"/strm/灵笼/S01E01.strm"}}); rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 shadow guard for strm orphans delete, got %d", rec.Code)
	}
	if rec := doReq(http.MethodPost, "/api/v1/system/strm/generate", map[string]any{}); rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 shadow guard for strm generate, got %d", rec.Code)
	}
}

func TestV6CloseoutParityEndpoints(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatalf("OpenDualStore: %v", err)
	}
	defer ds.Close(ctx)

	now := time.Now().UTC().Format(time.RFC3339)
	if err := ds.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		if _, err := tx.ExecContext(wctx, `
			INSERT INTO media_work (id, media_type, primary_tmdb_id, title, original_title, updated_at)
			VALUES ('tv:6006', 'tv', 6006, '仙逆', 'Renegade Immortal', ?)
		`, now); err != nil {
			return err
		}
		if _, err := tx.ExecContext(wctx, `
			INSERT INTO media_episode (id, work_id, season_number, episode_number, air_date, title)
			VALUES ('tv:6006:S01E01', 'tv:6006', 1, 1, '2023-09-25', '第 1 集')
		`); err != nil {
			return err
		}
		if _, err := tx.ExecContext(wctx, `
			INSERT INTO subscription (id, work_id, season_number, status, quality_policy_json, source_pref_json, created_at, updated_at)
			VALUES ('sub_6006', 'tv:6006', 1, 'active', '{}', '{}', ?, ?)
		`, now, now); err != nil {
			return err
		}
		_, err := tx.ExecContext(wctx, `
			INSERT INTO media_asset (
				id, work_id, episode_id, remote_id, remote_path, strm_path, file_size_bytes,
				resolution, hdr_format, bit_depth, status, created_at, updated_at
			) VALUES (
				'ast_6006_1', 'tv:6006', 'tv:6006:S01E01', 'fid_6006_1', '/Media/仙逆/S01E01.2160p.mkv', '/strm/仙逆/S01E01.strm', 3145728,
				'2160p', 'HDR10', 10, 'active', ?, ?
			)
		`, now, now)
		return err
	}); err != nil {
		t.Fatalf("seed core: %v", err)
	}

	if err := ds.Runtime.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		if _, err := tx.ExecContext(wctx, `
			INSERT INTO job_run (id, lane, job_kind, status, payload_json, last_error, created_at, updated_at)
			VALUES
				('job_track_1', 'express', 'subscription_reconcile', 'succeeded', '{"work_title":"仙逆","present_episodes":1,"planned_orders":0}', '', ?, ?),
				('job_fail_1', 'unattended', 'library_scan', 'failed', '{}', 'mock failure', ?, ?)
		`, now, now, now, now); err != nil {
			return err
		}
		if _, err := tx.ExecContext(wctx, `
			INSERT INTO acquisition_order (
				id, work_id, canonical_episode_id, trigger_type, trigger_ref_id, lane, stage, status,
				active_lock_key, failure_code, failure_reason, retry_count, created_at, updated_at
			) VALUES (
				'ord_6006_1', 'tv:6006', 'tv:6006:S01E01', 'subscription', 'sub_6006', 'express', 'select', 'queued',
				'tv:6006:S01E01', '', '', 0, ?, ?
			)
		`, now, now); err != nil {
			return err
		}
		_, err := tx.ExecContext(wctx, `
			INSERT INTO discovered_resource (
				id, work_id, work_title, subscription_id, title, share_url, access_code,
				link_type, provider, source_name, matched, blocked, resolve_reason,
				coverage_label, link_state, published_at, checked_at, created_at, updated_at
			) VALUES (
				'res_6006_1', 'tv:6006', '仙逆', 'sub_6006', '仙逆 S01E01 4K', 'magnet:?xt=urn:btih:abcdef0123456789abcdef0123456789abcdef01', '',
				'magnet', 'pansou', 'tg:xianni', 1, 0, 'matched', 'S01E01', 'available', ?, ?, ?, ?
			)
		`, now, now, now, now)
		return err
	}); err != nil {
		t.Fatalf("seed runtime: %v", err)
	}

	lm := lifecycle.NewManager()
	sse := NewSSEHub()
	logs := logbuf.New(100)
	coord := pan115.NewCoordinator(10*time.Millisecond, nil)
	jc := jobcenter.New(jobcenter.Config{})
	jc.Start(1, 1)
	defer jc.Drain(ctx)

	orch := orchestrator.New(ds, jc, nil, sse, orchestrator.Config{ShadowMode: true})
	srv := NewServer(lm, sse, coord, "", "7.0.0-test")
	srv.AttachStore(ds)
	srv.AttachOrchestrator(orch)
	srv.AttachLogBuffer(logs)
	h := srv.Handler()

	loginBody, _ := json.Marshal(map[string]any{"username": "automedia", "password": "automedia"})
	req := httptest.NewRequest(http.MethodPost, "/api/v1/auth/login", bytes.NewReader(loginBody))
	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	var loginResp struct {
		CSRFToken string `json:"csrfToken"`
	}
	_ = json.Unmarshal(rr.Body.Bytes(), &loginResp)
	cookie := rr.Result().Cookies()[0]

	doReq := func(method, path string, body any) *httptest.ResponseRecorder {
		var rdr *bytes.Reader
		if body != nil {
			b, _ := json.Marshal(body)
			rdr = bytes.NewReader(b)
		} else {
			rdr = bytes.NewReader(nil)
		}
		rq := httptest.NewRequest(method, path, rdr)
		rq.AddCookie(cookie)
		if method != http.MethodGet {
			rq.Header.Set("X-CSRF-Token", loginResp.CSRFToken)
		}
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, rq)
		return rec
	}

	// 1. GET /api/v1/jobs/track (with job: prefix & missing ID) + POST /api/v1/jobs/clear-failed
	rec := doReq(http.MethodGet, "/api/v1/jobs/track?ids=job:job_track_1&ids=job:does_not_exist", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"id":"job:job_track_1"`) || !strings.Contains(rec.Body.String(), `"job:does_not_exist"`) {
		t.Fatalf("jobs track = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodPost, "/api/v1/jobs/clear-failed", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"hiddenJobs":1`) {
		t.Fatalf("jobs clear-failed = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 2. Notification item ack / delete
	if rec := doReq(http.MethodPost, "/api/v1/notifications/n1/read", nil); rec.Code != http.StatusNotFound {
		t.Fatalf("notification item read = %d", rec.Code)
	}
	if rec := doReq(http.MethodDelete, "/api/v1/notifications/n1", nil); rec.Code != http.StatusNotFound {
		t.Fatalf("notification item delete = %d", rec.Code)
	}

	// 3. GET /api/v1/tasks
	rec = doReq(http.MethodGet, "/api/v1/tasks?state=queued", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "ord_6006_1") {
		t.Fatalf("tasks list = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 4. GET /api/v1/cloud-files/{id} + POST /api/v1/assets/register (shadow 409)
	rec = doReq(http.MethodGet, "/api/v1/cloud-files/ast_6006_1", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"history"`) || !strings.Contains(rec.Body.String(), "/Media/仙逆/S01E01.2160p.mkv") {
		t.Fatalf("cloud-files detail = %d, body = %s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodPost, "/api/v1/assets/register", map[string]any{"path": "/Media/test.mkv"}); rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 shadow guard for assets register, got %d", rec.Code)
	}

	// 5. Message intake preview / commit (409) / operations/{id} (404)
	rec = doReq(http.MethodPost, "/api/v1/message/preview", map[string]any{
		"text": "仙逆 S01E01 4K magnet:?xt=urn:btih:abcdef0123456789abcdef0123456789abcdef01",
	})
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"linkCount":1`) || !strings.Contains(rec.Body.String(), `"subscriptionId":"sub_6006"`) {
		t.Fatalf("message preview = %d, body = %s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodPost, "/api/v1/message/commit", map[string]any{"text": "test"}); rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 shadow guard for message commit, got %d", rec.Code)
	}
	if rec := doReq(http.MethodGet, "/api/v1/message/operations/op_missing", nil); rec.Code != http.StatusNotFound {
		t.Fatalf("expected 404 for missing message op, got %d", rec.Code)
	}

	// 6. Wash workspace (read-only W1 facts) & wash batches (shadow 409)
	rec = doReq(http.MethodPost, "/api/v1/wash/workspace", map[string]any{
		"kind":   "tv",
		"tmdbId": 6006,
		"scope":  "season",
		"season": 1,
		"goal":   "4k",
		"mode":   "standard",
	})
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"present":1`) || !strings.Contains(rec.Body.String(), `"writesEnabled":false`) || !strings.Contains(rec.Body.String(), "S01E01") {
		t.Fatalf("wash workspace = %d, body = %s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodPost, "/api/v1/wash/batches", map[string]any{"kind": "tv", "tmdbId": 6006}); rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 shadow guard for wash batches, got %d", rec.Code)
	}
}

func TestV6ReviewsInboxFiltersArchivedAndSupersededFailedTransfers(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatalf("open dual store: %v", err)
	}
	defer ds.Close(ctx)

	lm := lifecycle.NewManager()
	sse := NewSSEHub()
	coord := pan115.NewCoordinator(10*time.Millisecond, nil)
	jc := jobcenter.New(jobcenter.Config{})
	jc.Start(1, 1)
	defer jc.Drain(ctx)
	orch := orchestrator.New(ds, jc, nil, sse, orchestrator.Config{ShadowMode: true})
	webDist := ""
	if os.Getenv("AUTOMEDIA_TEST_INBOX_BROWSER") == "1" {
		webDist = "../../WebFrontend/dist"
	}
	srv := NewServer(lm, sse, coord, webDist, "7.0.0-test")
	srv.AttachStore(ds)
	srv.AttachOrchestrator(orch)
	h := srv.Handler()

	if err := ds.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		stmts := []string{
			`INSERT INTO acquisition_order (id, work_id, canonical_episode_id, trigger_type, trigger_ref_id, lane, stage, status, created_at, updated_at)
			 VALUES ('ord_ok', 'tv:1', 'tv:1:S01E01', 'subscription', 'sub_1', 'express', 'deliver', 'succeeded', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'),
			        ('ord_fail', 'tv:1', 'tv:1:S01E02', 'subscription', 'sub_1', 'express', 'transfer', 'failed', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')`,
			`INSERT INTO transfer_execution (id, provider, transfer_mode, canonical_link_key, source_url, idempotency_key, isolated_dir_path, state, error_message, created_at, updated_at)
			 VALUES ('tr_hist', 'pan115', 'share_receive', 'sub:1:a', 'code115://a', 'sub:1:a/episodes/e1/history/tr_hist', '/Temp/h', 'failed', 'old failure', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'),
			        ('tr_fallback_ok', 'pan115', 'share_receive', 'sub:1:b', 'code115://b', 'sub:1:b/episodes/e1', '/Temp/b', 'failed', 'share b failed before share c succeeded', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'),
			        ('tr_still_fail', 'pan115', 'share_receive', 'sub:1:c', 'code115://c', 'sub:1:c/episodes/e2', '/Temp/c', 'failed', 'still failing', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'),
			        ('tr_orphan1', 'pan115', 'share_receive', 'orphan1', '', 'orphan1', '/Temp/X', 'failed', '115 share expired or cancelled: sensitive-placeholder', '1', '1'),
                    ('tr_orphan2', 'pan115', 'share_receive', 'orphan2', '', 'orphan2', '/Temp/Y', 'failed', 'failure', '1', '1'),
                    ('tr_poll', 'pan115', 'share_receive', 'poll', '', 'poll', '/Temp/Z', 'polling', '', '1', '1'),
                    ('tr_unknown', 'pan115', 'share_receive', 'sub:1:d', 'code115://d', 'sub:1:d/episodes/e3', '/Temp/d', 'unknown_remote', 'needs inspection', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')`,
			`INSERT INTO order_transfer_link (order_id, transfer_id)
			 VALUES ('ord_ok', 'tr_fallback_ok'), ('ord_fail', 'tr_still_fail')`,
		}
		for _, q := range stmts {
			if _, err := tx.ExecContext(ctx, q); err != nil {
				return err
			}
		}
		return nil
	}); err != nil {
		t.Fatalf("seed runtime: %v", err)
	}

	loginBody, _ := json.Marshal(map[string]any{"username": "automedia", "password": "automedia"})
	loginReq := httptest.NewRequest(http.MethodPost, "/api/v1/auth/login", bytes.NewReader(loginBody))
	loginRec := httptest.NewRecorder()
	h.ServeHTTP(loginRec, loginReq)
	cookie := loginRec.Result().Cookies()[0]

	req := httptest.NewRequest(http.MethodGet, "/api/v1/reviews/inbox?scope=all&limit=20", nil)
	req.AddCookie(cookie)
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("inbox status = %d, body = %s", rec.Code, rec.Body.String())
	}
	body := rec.Body.String()
	if strings.Contains(body, "tr_hist") {
		t.Fatalf("archived history failed transfer should be hidden: %s", body)
	}
	if strings.Contains(body, "tr_fallback_ok") {
		t.Fatalf("failed transfer superseded by succeeded order should be hidden: %s", body)
	}
	if strings.Contains(body, "tr_orphan") || strings.Contains(body, "tr_still_fail") || strings.Contains(body, "tr_poll") {
		t.Fatalf("terminal batches and background polling are not decisions: %s", body)
	}
	if !strings.Contains(body, "media:ord_fail") || !strings.Contains(body, "transfer:tr_unknown") || !strings.Contains(body, `"total":2`) || !strings.Contains(body, `"all":2`) {
		t.Fatalf("order decision and unresolved remote must remain counted: %s", body)
	}
	read := func(path string) string {
		t.Helper()
		r := httptest.NewRequest("GET", path, nil)
		r.AddCookie(cookie)
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		if w.Code != 200 {
			t.Fatalf("%s: %d", path, w.Code)
		}
		return w.Body.String()
	}
	for _, id := range []string{"tr_orphan1", "tr_orphan2", "tr_still_fail", "tr_poll"} {
		if body := read("/api/v1/reviews/inbox?decisionId=transfer:" + id); !strings.Contains(body, `"items":[]`) {
			t.Fatalf("obsolete decision %s: %s", id, body)
		}
		if body := read("/api/v1/transfers/" + id); !strings.Contains(body, `"id":"`+id+`"`) || !strings.Contains(body, `"canRecheck":false`) {
			t.Fatalf("missing read-only record: %s", body)
		}
	}
	if list := read("/api/v1/storage/resources?view=transfers&state=failed"); !strings.Contains(list, "tr_orphan1") || !strings.Contains(list, "tr_orphan2") {
		t.Fatal("history lost", list)
	}
	if detail := read("/api/v1/transfers/tr_orphan1"); !strings.Contains(detail, `"failureCategory":"share_expired"`) || strings.Contains(detail, "sensitive-placeholder") {
		t.Fatal("missing safe local failure category", detail)
	}
	if webDist != "" {
		app := httptest.NewServer(h)
		defer app.Close()
		cmd := exec.CommandContext(ctx, "node", "../../WebFrontend/e2e/support/inbox-transfer-real.mjs", app.URL)
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("real browser: %v\n%s", err, out)
		} else {
			t.Log(string(out))
		}
	}
	// A provider that accepted asynchronously may keep polling while a linked
	// order explicitly needs human verification. Keep one decision, not two.
	if err := ds.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `INSERT INTO acquisition_order(id,work_id,canonical_episode_id,trigger_type,stage,status,failure_code,created_at,updated_at)
           VALUES('ord_hold','w','ep-held','manual_import','transfer','waiting_user','unknown_remote','1','1');
           INSERT INTO order_transfer_link(order_id,transfer_id) VALUES('ord_hold','tr_poll')`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	if held := read("/api/v1/reviews/inbox"); !strings.Contains(held, "transfer:tr_poll") || strings.Contains(held, "job:ord_hold") || !strings.Contains(held, `"total":3`) {
		t.Fatal("held polling request needs exactly one decision", held)
	}
	if err := ds.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, "UPDATE transfer_execution SET error_code='unknown_remote' WHERE id='tr_orphan2'")
		return err
	}); err != nil {
		t.Fatal(err)
	}
	if conflict := read("/api/v1/reviews/inbox?decisionId=transfer:tr_orphan2"); !strings.Contains(conflict, `"reason":"original_request"`) {
		t.Fatalf("explicit uncertainty must not be archived: %s", conflict)
	}
	if webDist != "" {
		// Add an old order alias and enough newer rows to cross the prior
		// LIMIT 50 and the real browser inbox's 40-row page boundary.
		if err := ds.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
			if _, err := tx.ExecContext(ctx, `INSERT INTO acquisition_order(id,work_id,canonical_episode_id,trigger_type,stage,status,failure_code,created_at,updated_at)
				VALUES('ord_legacy','w','ep-legacy','manual_import','transfer','waiting_user','unknown_remote','0','0');
				INSERT INTO order_transfer_link(order_id,transfer_id) VALUES('ord_legacy','tr_orphan2')`); err != nil {
				return err
			}
			for i := 0; i < 50; i++ {
				id := fmt.Sprintf("tr_new_%02d", i)
				if _, err := tx.ExecContext(ctx, `INSERT INTO transfer_execution(id,transfer_mode,canonical_link_key,source_url,idempotency_key,isolated_dir_path,state,created_at,updated_at)
					VALUES(?,'share_receive',?,'',?,'/Temp/test','unknown_remote','3','3')`, id, id, id); err != nil {
					return err
				}
			}
			return nil
		}); err != nil {
			t.Fatal(err)
		}
		app := httptest.NewServer(h)
		defer app.Close()
		cmd := exec.CommandContext(ctx, "node", "../../WebFrontend/e2e/support/inbox-transfer-pagination-real.mjs", app.URL)
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("real paginated browser: %v\n%s", err, out)
		} else {
			t.Log(string(out))
		}
	}
}

func TestAgentPlaybackStatusInReadyzAndSystemStatus(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer ds.Close(ctx)

	srv := NewServer(lifecycle.NewManager(), NewSSEHub(), pan115.NewCoordinator(time.Millisecond, nil), "", "7.4.2")
	attachTestConfig(t, srv, ds)
	srv.AttachStore(ds)
	h := srv.Handler()

	readReadyz := func() map[string]any {
		t.Helper()
		rr := httptest.NewRecorder()
		h.ServeHTTP(rr, httptest.NewRequest(http.MethodGet, "/readyz", nil))
		if rr.Code != http.StatusOK {
			t.Fatalf("readyz status = %d, body = %s", rr.Code, rr.Body.String())
		}
		var out struct {
			Components map[string]map[string]any `json:"components"`
		}
		if err := json.Unmarshal(rr.Body.Bytes(), &out); err != nil {
			t.Fatal(err)
		}
		return out.Components["agentPlayback"]
	}

	// Default: disabled
	ap := readReadyz()
	if ap["ready"] != true || ap["enabled"] != false || ap["lastError"] != nil {
		t.Fatalf("default agentPlayback = %#v", ap)
	}

	// Enabled with public host
	srv.AttachAgentPlayback(AgentPlaybackStatus{Enabled: true, Mode: "managed", PublicEnabled: true})
	ap = readReadyz()
	if ap["ready"] != true || ap["enabled"] != true || ap["mode"] != "managed" || ap["publicEnabled"] != true || ap["lastError"] != nil {
		t.Fatalf("enabled readyz agentPlayback = %#v", ap)
	}

	// Authenticated /api/v1/system/status reflects the same state
	loginBody, _ := json.Marshal(map[string]any{"username": "automedia", "password": "automedia"})
	loginReq := httptest.NewRequest(http.MethodPost, "/api/v1/auth/login", bytes.NewReader(loginBody))
	loginReq.Header.Set("Content-Type", "application/json")
	loginRR := httptest.NewRecorder()
	h.ServeHTTP(loginRR, loginReq)
	if loginRR.Code != http.StatusOK {
		t.Fatalf("login failed: %d %s", loginRR.Code, loginRR.Body.String())
	}
	cookies := loginRR.Result().Cookies()

	stReq := httptest.NewRequest(http.MethodGet, "/api/v1/system/status", nil)
	for _, c := range cookies {
		stReq.AddCookie(c)
	}
	stRR := httptest.NewRecorder()
	h.ServeHTTP(stRR, stReq)
	if stRR.Code != http.StatusOK {
		t.Fatalf("system/status = %d %s", stRR.Code, stRR.Body.String())
	}
	var stOut struct {
		Components map[string]map[string]any `json:"components"`
	}
	if err := json.Unmarshal(stRR.Body.Bytes(), &stOut); err != nil {
		t.Fatal(err)
	}
	stAP := stOut.Components["agentPlayback"]
	if stAP["ready"] != true || stAP["enabled"] != true || stAP["mode"] != "managed" || stAP["publicEnabled"] != true || stAP["lastError"] != nil {
		t.Fatalf("system/status agentPlayback = %#v", stAP)
	}
}

func TestV6SubscriptionHistoryUsesCanonicalColumns(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer ds.Close(ctx)

	now := time.Now().UTC().Format(time.RFC3339)
	if err := ds.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(c, `
			INSERT INTO media_work(id, media_type, primary_tmdb_id, title, updated_at) VALUES('tv:9001', 'tv', 9001, '历史测试剧', ?);
			INSERT INTO subscription(id, work_id, status, created_at, updated_at) VALUES('sub_hist', 'tv:9001', 'active', ?, ?);
			INSERT INTO media_episode(id, work_id, season_number, episode_number, title) VALUES
				('tv:9001:S01E01', 'tv:9001', 1, 1, '第1集'),
				('tv:9001:S01E02', 'tv:9001', 1, 2, '第2集');
		`, now, now, now)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	if err := ds.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(c, `
			INSERT INTO acquisition_order(id, work_id, canonical_episode_id, trigger_type, trigger_ref_id, stage, status, created_at, updated_at) VALUES
				('ord_1', 'tv:9001', 'tv:9001:S01E01', 'subscription', 'sub_hist', 'deliver', 'succeeded', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'),
				('ord_2', 'tv:9001', 'tv:9001:S01E02', 'subscription', 'sub_hist', 'transfer', 'waiting_user', '2026-01-02T00:00:00Z', '2026-01-02T00:00:00Z');
		`)
		return err
	}); err != nil {
		t.Fatal(err)
	}

	srv := NewServer(lifecycle.NewManager(), NewSSEHub(), pan115.NewCoordinator(time.Millisecond, nil), "", "7.4.3-test")
	attachTestConfig(t, srv, ds)
	srv.AttachStore(ds)
	h := srv.Handler()

	loginBody, _ := json.Marshal(map[string]any{"username": "automedia", "password": "automedia"})
	loginReq := httptest.NewRequest(http.MethodPost, "/api/v1/auth/login", bytes.NewReader(loginBody))
	loginReq.Header.Set("Content-Type", "application/json")
	loginRR := httptest.NewRecorder()
	h.ServeHTTP(loginRR, loginReq)
	if loginRR.Code != http.StatusOK {
		t.Fatalf("login failed: %d %s", loginRR.Code, loginRR.Body.String())
	}
	cookies := loginRR.Result().Cookies()

	req := httptest.NewRequest(http.MethodGet, "/api/v1/subscriptions/sub_hist/history?limit=1&offset=0", nil)
	for _, c := range cookies {
		req.AddCookie(c)
	}
	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusOK {
		t.Fatalf("history status = %d, body = %s", rr.Code, rr.Body.String())
	}
	var out struct {
		Items []struct {
			ID      string `json:"id"`
			State   string `json:"state"`
			Season  int    `json:"season"`
			Episode int    `json:"episode"`
		} `json:"items"`
		NextOffset *int `json:"nextOffset"`
	}
	if err := json.Unmarshal(rr.Body.Bytes(), &out); err != nil {
		t.Fatal(err)
	}
	if len(out.Items) != 1 || out.Items[0].ID != "ord_2" || out.Items[0].Season != 1 || out.Items[0].Episode != 2 {
		t.Fatalf("unexpected first page items: %+v", out.Items)
	}
	if out.NextOffset == nil || *out.NextOffset != 1 {
		t.Fatalf("expected nextOffset=1, got %v", out.NextOffset)
	}

	req2 := httptest.NewRequest(http.MethodGet, "/api/v1/subscriptions/sub_hist/history?limit=1&offset=1", nil)
	for _, c := range cookies {
		req2.AddCookie(c)
	}
	rr2 := httptest.NewRecorder()
	h.ServeHTTP(rr2, req2)
	if rr2.Code != http.StatusOK {
		t.Fatalf("history page 2 status = %d, body = %s", rr2.Code, rr2.Body.String())
	}
	if err := json.Unmarshal(rr2.Body.Bytes(), &out); err != nil {
		t.Fatal(err)
	}
	if len(out.Items) != 1 || out.Items[0].ID != "ord_1" || out.Items[0].Season != 1 || out.Items[0].Episode != 1 || out.NextOffset != nil {
		t.Fatalf("unexpected second page: %+v next=%v", out.Items, out.NextOffset)
	}
}

func TestV6EpisodeResolutionPutOrganizeCancelAndLiveDriveProbes(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer ds.Close(ctx)

	now := time.Now().UTC().Format(time.RFC3339)
	if err := ds.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(c, `
			INSERT INTO app_config(section, key, value_json, updated_at) VALUES
				('cloud_drive', 'v6_imported', '[{"id":"d1","name":"主力115","kind":"pan115","isDefault":true}]', ?);
		`, now)
		if e != nil {
			return e
		}
		if _, e = tx.ExecContext(c, `INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:500','tv',500,'剧集A',?)`, now); e != nil {
			return e
		}
		_, e = tx.ExecContext(c, `INSERT INTO media_episode(id,work_id,season_number,episode_number) VALUES('tv:500:S01E01','tv:500',1,1),('tv:500:S02E01','tv:500',2,1)`)
		return e
	}); err != nil {
		t.Fatal(err)
	}
	runPayload, _ := json.Marshal(persistedUpgradeRun{
		ID:      "upg_1",
		Version: 1,
		State:   "preview",
		Items: []map[string]any{
			{"id": "plan_item_1", "state": "review", "cancellablePlanVersion": 1},
		},
		CreatedAt: now,
		UpdatedAt: now,
	})
	if err := ds.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		if _, e := tx.ExecContext(c, `INSERT INTO discovered_resource(id, work_id, work_title, title, share_url, matched, blocked, resolve_reason, coverage_label, link_state, created_at, updated_at)
			VALUES('res_ep1', 'tv:500', '剧集A', '剧集A S01E01', 'code115://s1', 1, 0, 'direct_or_anchor_match', 'S01E01', 'unchecked', ?, ?)`, now, now); e != nil {
			return e
		}
		_, e := tx.ExecContext(c, `INSERT INTO job_run(id, job_kind, lane, status, payload_json, created_at, updated_at)
			VALUES('upg_1', 'upgrade_run', 'express', 'succeeded', ?, ?, ?)`, string(runPayload), now, now)
		return e
	}); err != nil {
		t.Fatal(err)
	}

	mock115 := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/files":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"state": true,
				"path":  []map[string]any{{"cid": "0", "name": "根目录"}},
				"data":  []map[string]any{{"cid": "42", "n": "Media", "file_type": "0"}},
			})
		case "/files/getid":
			if r.URL.Query().Get("path") == "/Media" {
				_ = json.NewEncoder(w).Encode(map[string]any{"state": true, "id": "42"})
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"state": false, "error": "not found"})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer mock115.Close()

	coord := pan115.NewCoordinator(0, nil)
	pan := pan115.NewClient(pan115.ClientConfig{Cookie: "UID=1; CID=2; SEID=3", WebAPIBase: mock115.URL}, coord)
	srv := NewServer(lifecycle.NewManager(), NewSSEHub(), coord, "", "7.4.3-test")
	seedLegacyHTTPSettings(t, ds, `{"pan115DriveId":"d1","pan115Cookie":"UID=1; CID=2; SEID=3","tempDir":"/MediaTemp","targetDir":"/Media","recycleDir":"/MediaRecycle"}`)
	attachTestConfig(t, srv, ds)
	srv.AttachStore(ds)
	srv.AttachOrchestrator(orchestrator.New(ds, nil, nil, nil, orchestrator.Config{ShadowMode: false}))
	srv.AttachPan115Client(pan)
	h := srv.Handler()

	cookies, csrf := loginForFenceTest(t, h)
	reqDo := func(method, path string, body any) *httptest.ResponseRecorder {
		var rdr *bytes.Reader
		if body != nil {
			b, _ := json.Marshal(body)
			rdr = bytes.NewReader(b)
		} else {
			rdr = bytes.NewReader(nil)
		}
		req := httptest.NewRequest(method, path, rdr)
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("X-CSRF-Token", csrf)
		for _, c := range cookies {
			req.AddCookie(c)
		}
		rr := httptest.NewRecorder()
		h.ServeHTTP(rr, req)
		return rr
	}

	// 1. PUT episode-resolution + GET persistence + preview
	var firstView struct {
		Items []struct {
			StatementID string `json:"statementId"`
		} `json:"items"`
	}
	if rr := reqDo(http.MethodGet, "/api/v1/resources/res_ep1/episode-resolution", nil); rr.Code != 200 || json.Unmarshal(rr.Body.Bytes(), &firstView) != nil || len(firstView.Items) != 1 {
		t.Fatalf("GET declaration %d %s", rr.Code, rr.Body.String())
	}
	putBody := map[string]any{
		"statementId":      firstView.Items[0].StatementID,
		"originId":         "origin_res_ep1",
		"episodes":         []int{1},
		"expectedRevision": 1,
		"mode":             "auto",
		"expectedTargets": []map[string]any{
			{"declaredEpisode": 1, "episodeId": "tv:500:S01E01", "output": map[string]any{"tmdbId": 500, "season": 1, "episode": 1}},
		},
	}
	// Authored output/episode/statement fields cannot create a new mapping.
	for field, bad := range map[string]any{"originId": "forged", "episodes": []int{2}, "mode": "seasonal", "expectedTargets": []any{}, "expectedRevision": 99} {
		prev := putBody[field]
		putBody[field] = bad
		if rr := reqDo(http.MethodPut, "/api/v1/resources/res_ep1/episode-resolution", putBody); rr.Code != 400 && rr.Code != 409 {
			t.Fatalf("forged %s accepted: %d %s", field, rr.Code, rr.Body.String())
		}
		putBody[field] = prev
	}
	oldTargets := putBody["expectedTargets"]
	putBody["expectedTargets"] = []map[string]any{{"declaredEpisode": 1, "episodeId": "tv:500:S02E01", "output": map[string]any{"tmdbId": 500, "season": 2, "episode": 1}}}
	if rr := reqDo(http.MethodPut, "/api/v1/resources/res_ep1/episode-resolution", putBody); rr.Code != 409 {
		t.Fatalf("forged canonical target = %d %s", rr.Code, rr.Body.String())
	}
	putBody["expectedTargets"] = oldTargets
	// Change the live Core1 numbering rule without refreshing cached coverage.
	// The old declaration and its original target are no longer authoritative.
	if err := ds.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(c, `INSERT INTO numbering_segment_rule(id,work_id,source_origin,source_season,source_ep_start,source_ep_end,target_season,target_ep_start,state,created_at,updated_at) VALUES('changed_segment','tv:500','',1,1,1,2,1,'active',?,?)`, now, now)
		return e
	}); err != nil {
		t.Fatal(err)
	}
	if rr := reqDo(http.MethodPut, "/api/v1/resources/res_ep1/episode-resolution", putBody); rr.Code != 409 {
		t.Fatalf("stale live mapping accepted: %d %s", rr.Code, rr.Body)
	}
	if rr := reqDo(http.MethodGet, "/api/v1/resources/res_ep1/episode-resolution", nil); rr.Code != 200 || !strings.Contains(rr.Body.String(), `"status":"ambiguous"`) || !strings.Contains(rr.Body.String(), `"targets":[]`) {
		t.Fatalf("stale cache shown as confirmed: %d %s", rr.Code, rr.Body)
	}
	if err := ds.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(c, `UPDATE numbering_segment_rule SET state='withdrawn' WHERE id='changed_segment'`)
		return e
	}); err != nil {
		t.Fatal(err)
	}
	// A new source label with the same output must also invalidate the old
	// preview even before any manual revision was written.
	if err := ds.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(c, `UPDATE discovered_resource SET source_name='new-source' WHERE id='res_ep1'`)
		return e
	}); err != nil {
		t.Fatal(err)
	}
	if rr := reqDo(http.MethodPut, "/api/v1/resources/res_ep1/episode-resolution", putBody); rr.Code != 409 {
		t.Fatalf("stale source accepted: %d %s", rr.Code, rr.Body)
	}
	if rr := reqDo(http.MethodGet, "/api/v1/resources/res_ep1/episode-resolution", nil); rr.Code != 200 || json.Unmarshal(rr.Body.Bytes(), &firstView) != nil || len(firstView.Items) != 1 {
		t.Fatalf("fresh declaration: %d %s", rr.Code, rr.Body)
	}
	putBody["statementId"] = firstView.Items[0].StatementID

	if rr := reqDo(http.MethodPut, "/api/v1/resources/res_ep1/episode-resolution", putBody); rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), `"revision":2`) {
		t.Fatalf("PUT episode-resolution = %d %s", rr.Code, rr.Body.String())
	}
	if rr := reqDo(http.MethodPut, "/api/v1/resources/res_ep1/episode-resolution", putBody); rr.Code != http.StatusConflict {
		t.Fatalf("stale PUT episode-resolution = %d, want 409", rr.Code)
	}
	if rr := reqDo(http.MethodGet, "/api/v1/resources/res_ep1/episode-resolution", nil); rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), `"mode":"auto"`) || !strings.Contains(rr.Body.String(), `"revision":2`) {
		t.Fatalf("GET saved episode-resolution = %d %s", rr.Code, rr.Body.String())
	}
	if rr := reqDo(http.MethodGet, "/api/v1/resources/res_ep1/episode-resolution?previewMode=continuous", nil); rr.Code != http.StatusConflict {
		t.Fatalf("GET preview episode-resolution = %d %s", rr.Code, rr.Body.String())
	}

	var coverage, reason string
	if e := ds.Runtime.ReadDB().QueryRow(`SELECT coverage_label,resolve_reason FROM discovered_resource WHERE id='res_ep1'`).Scan(&coverage, &reason); e != nil || coverage != "S01E01" || reason != "direct_or_anchor_match" {
		t.Fatalf("catalog evidence changed: %s %s %v", coverage, reason, e)
	}
	// A fresh preview with the new, now-confirmed canonical coordinate can
	// be acknowledged; only the server-derived mapping is persisted.
	if err := ds.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(c, `UPDATE numbering_segment_rule SET state='active' WHERE id='changed_segment'`)
		return e
	}); err != nil {
		t.Fatal(err)
	}
	if err := ds.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(c, `UPDATE discovered_resource SET coverage_label='S02E01' WHERE id='res_ep1'`)
		return e
	}); err != nil {
		t.Fatal(err)
	}
	firstView.Items = nil
	if rr := reqDo(http.MethodGet, "/api/v1/resources/res_ep1/episode-resolution", nil); rr.Code != 200 || !strings.Contains(rr.Body.String(), `"episodeId":"tv:500:S02E01"`) || json.Unmarshal(rr.Body.Bytes(), &firstView) != nil || len(firstView.Items) != 1 {
		t.Fatalf("live remapped preview: %d %s", rr.Code, rr.Body)
	}
	putBody["statementId"] = firstView.Items[0].StatementID
	putBody["expectedRevision"] = 2
	putBody["expectedTargets"] = []map[string]any{{"declaredEpisode": 1, "episodeId": "tv:500:S02E01", "output": map[string]any{"tmdbId": 500, "season": 2, "episode": 1}}}
	if rr := reqDo(http.MethodPut, "/api/v1/resources/res_ep1/episode-resolution", putBody); rr.Code != 200 || !strings.Contains(rr.Body.String(), `"revision":3`) {
		t.Fatalf("fresh mapping rejected: %d %s", rr.Code, rr.Body)
	}
	// 2. GET & POST organize-plans/{key}/cancel (+ idempotency)
	if rr := reqDo(http.MethodGet, "/api/v1/organize-plans/plan_item_1", nil); rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), `"runId":"upg_1"`) {
		t.Fatalf("GET organize-plan = %d %s", rr.Code, rr.Body.String())
	}
	if rr := reqDo(http.MethodPost, "/api/v1/organize-plans/missing_plan/cancel", map[string]any{"operationId": "op-m", "version": 1}); rr.Code != http.StatusNotFound {
		t.Fatalf("missing organize-plan cancel = %d, want 404", rr.Code)
	}
	if rr := reqDo(http.MethodPost, "/api/v1/organize-plans/plan_item_1/cancel", map[string]any{"operationId": "op-c1", "version": 99}); rr.Code != http.StatusConflict {
		t.Fatalf("wrong version cancel = %d, want 409", rr.Code)
	}
	if rr := reqDo(http.MethodPost, "/api/v1/organize-plans/plan_item_1/cancel", map[string]any{"operationId": "op-c1", "version": 1}); rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), `"version":2`) {
		t.Fatalf("valid organize-plan cancel = %d %s", rr.Code, rr.Body.String())
	}
	if rr := reqDo(http.MethodPost, "/api/v1/organize-plans/plan_item_1/cancel", map[string]any{"operationId": "op-c1", "version": 1}); rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), `"version":2`) {
		t.Fatalf("idempotent organize-plan cancel = %d %s", rr.Code, rr.Body.String())
	}

	// 3. Non-shadow 115 folders, test, capabilities/check + drives reflection
	if rr := reqDo(http.MethodGet, "/api/v1/drives/115/folders?cid=0", nil); rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), `"Media"`) {
		t.Fatalf("folders = %d %s", rr.Code, rr.Body.String())
	}
	if rr := reqDo(http.MethodPost, "/api/v1/drives/d1/test", map[string]any{}); rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), `"credentialValid":true`) {
		t.Fatalf("drive test = %d %s", rr.Code, rr.Body.String())
	}
	if rr := reqDo(http.MethodPost, "/api/v1/drives/d1/capabilities/check", map[string]any{}); rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), `"folders":"ok"`) || !strings.Contains(rr.Body.String(), `"exists":true`) {
		t.Fatalf("capabilities check = %d %s", rr.Code, rr.Body.String())
	}
	if rr := reqDo(http.MethodGet, "/api/v1/drives", nil); rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), `"credentialValid":true`) {
		t.Fatalf("drives list after probe = %d %s", rr.Code, rr.Body.String())
	}
}

func TestBatch3SubscriptionAutoReconcileDashboardReadyzAndStrmSync(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer ds.Close(ctx)

	mediaRoot := t.TempDir()
	keyDir := t.TempDir()
	keyPath := filepath.Join(keyDir, "strm-sign.key")
	if err := os.WriteFile(keyPath, []byte("0123456789abcdef0123456789abcdef"), 0o600); err != nil {
		t.Fatal(err)
	}
	existingSTRM := filepath.Join(mediaRoot, "exist.strm")
	missingSTRM := filepath.Join(mediaRoot, "miss.strm")
	outsideSTRM := filepath.Join(keyDir, "outside.strm")
	if err := os.WriteFile(existingSTRM, []byte("old-content"), 0o644); err != nil {
		t.Fatal(err)
	}

	now := time.Now().UTC()
	recentTS := now.Add(-24 * time.Hour).Format(time.RFC3339)
	oldTS := now.Add(-30 * 24 * time.Hour).Format(time.RFC3339)
	if err := ds.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		if _, e := tx.ExecContext(c, `INSERT INTO media_work(id, media_type, primary_tmdb_id, title, updated_at) VALUES ('tv:800', 'tv', 800, '统计测试剧', ?)`, recentTS); e != nil {
			return e
		}
		if _, e := tx.ExecContext(c, `INSERT INTO media_episode(id, work_id, season_number, episode_number, air_date, title) VALUES ('tv:800:S01E01', 'tv:800', 1, 1, '2026-01-01', '第1集'), ('tv:800:S01E02', 'tv:800', 1, 2, '2026-01-02', '第2集'), ('tv:800:S01E03', 'tv:800', 1, 3, '2026-01-03', '第3集')`); e != nil {
			return e
		}
		_, e := tx.ExecContext(c, `INSERT INTO media_asset(id, work_id, episode_id, remote_id, remote_path, strm_path, provider_meta_json, status, created_at, updated_at) VALUES
			('a_exist', 'tv:800', 'tv:800:S01E01', 'r1', '/Media/exist.mkv', ?, '{"pickcode":"pc1"}', 'active', ?, ?),
			('a_miss', 'tv:800', 'tv:800:S01E02', 'r2', '/Media/miss.mkv', ?, '{"pickcode":"pc2"}', 'active', ?, ?),
			('a_out', 'tv:800', 'tv:800:S01E03', 'r3', '/Media/out.mkv', ?, '{"pickcode":"pc3"}', 'active', ?, ?)`,
			existingSTRM, recentTS, recentTS, missingSTRM, oldTS, oldTS, outsideSTRM, oldTS, oldTS)
		if e != nil {
			return e
		}
		_, e = tx.ExecContext(c, `INSERT INTO asset_delivery_receipt(asset_id,work_id,episode_id,order_id,transfer_id,provider,account_binding,remote_id,remote_path,strm_path,strm_digest,created_at)
VALUES('a_exist','tv:800','tv:800:S01E01','ord_ok','transfer_ok','pan115','test','r1','/Media/exist.mkv',?,printf('%064d',0),?)`, existingSTRM, recentTS)
		return e
	}); err != nil {
		t.Fatal(err)
	}
	if err := ds.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(c, `INSERT INTO acquisition_order(id, work_id, canonical_episode_id, trigger_type, stage, status, created_at, updated_at) VALUES
			('ord_ok', 'tv:800', 'tv:800:S01E01', 'subscription', 'deliver', 'succeeded', ?, ?),
			('ord_fail', 'tv:800', 'tv:800:S01E02', 'subscription', 'transfer', 'failed', ?, ?)`,
			recentTS, recentTS, recentTS, recentTS)
		return e
	}); err != nil {
		t.Fatal(err)
	}

	jc := jobcenter.New(jobcenter.DefaultConfig())
	jc.Start(2, 2)
	defer jc.Drain(ctx)
	orch := orchestrator.New(ds, jc, nil, nil, orchestrator.Config{ShadowMode: false})
	srv := NewServer(lifecycle.NewManager(), NewSSEHub(), pan115.NewCoordinator(0, nil), "", "7.4.3-test")
	cfgJSON, _ := json.Marshal(map[string]any{
		"localMediaRoot":  mediaRoot,
		"redirectBaseURL": "http://192.168.0.4:11580",
		"pan115DriveId":   "d1",
		"pan115Cookie":    "UID=1; CID=2; SEID=3",
	})
	seedLegacyHTTPSettings(t, ds, string(cfgJSON))
	attachTestConfig(t, srv, ds)
	srv.AttachStore(ds)
	srv.AttachOrchestrator(orch)
	srv.AttachAssetGrantRuntime("bound", "d1", keyPath, nil)
	h := srv.Handler()
	cookies, csrf := loginForFenceTest(t, h)
	reqDo := func(method, path string, body any) *httptest.ResponseRecorder {
		var rdr *bytes.Reader
		if body != nil {
			b, _ := json.Marshal(body)
			rdr = bytes.NewReader(b)
		} else {
			rdr = bytes.NewReader(nil)
		}
		req := httptest.NewRequest(method, path, rdr)
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("X-CSRF-Token", csrf)
		for _, c := range cookies {
			req.AddCookie(c)
		}
		rr := httptest.NewRecorder()
		h.ServeHTTP(rr, req)
		return rr
	}

	// 1. POST /api/v1/subscriptions auto-enqueues reconcile; /create-only does not.
	rAuto := reqDo(http.MethodPost, "/api/v1/subscriptions", map[string]any{"title": "自动对账剧", "tmdbId": 901, "kind": "tv"})
	var autoOut struct {
		JobID *string `json:"jobId"`
	}
	if rAuto.Code != http.StatusOK || json.Unmarshal(rAuto.Body.Bytes(), &autoOut) != nil || autoOut.JobID == nil || *autoOut.JobID == "" {
		t.Fatalf("expected non-empty jobId on create, got %d %s", rAuto.Code, rAuto.Body.String())
	}
	rOnly := reqDo(http.MethodPost, "/api/v1/subscriptions/create-only", map[string]any{"title": "仅创建剧", "tmdbId": 902, "kind": "tv"})
	var onlyOut struct {
		JobID *string `json:"jobId"`
	}
	if rOnly.Code != http.StatusOK || json.Unmarshal(rOnly.Body.Bytes(), &onlyOut) != nil || onlyOut.JobID != nil {
		t.Fatalf("expected nil jobId on create-only, got %d %s", rOnly.Code, rOnly.Body.String())
	}

	// 2. GET /readyz reports live jobWorker lane stats.
	rrReady := httptest.NewRecorder()
	h.ServeHTTP(rrReady, httptest.NewRequest(http.MethodGet, "/readyz", nil))
	if rrReady.Code != http.StatusOK || !strings.Contains(rrReady.Body.String(), `"slots":2`) || !strings.Contains(rrReady.Body.String(), `"queued":`) {
		t.Fatalf("readyz = %d %s", rrReady.Code, rrReady.Body.String())
	}

	// 3. GET /api/v1/dashboard returns real stats, nextRun, recentImported, recentFailed.
	rrDash := reqDo(http.MethodGet, "/api/v1/dashboard", nil)
	var dash struct {
		Stats struct {
			ImportedRecently   int `json:"importedRecently"`
			ImportedPreviously int `json:"importedPreviously"`
		} `json:"stats"`
		NextRun        *struct{ ID, At string } `json:"nextRun"`
		RecentImported []struct{ ID string }    `json:"recentImported"`
		RecentFailed   []struct{ ID string }    `json:"recentFailed"`
	}
	if rrDash.Code != http.StatusOK || json.Unmarshal(rrDash.Body.Bytes(), &dash) != nil {
		t.Fatalf("dashboard = %d %s", rrDash.Code, rrDash.Body.String())
	}
	if dash.Stats.ImportedRecently != 1 || dash.Stats.ImportedPreviously != 2 || dash.NextRun == nil || len(dash.RecentImported) != 1 || dash.RecentImported[0].ID != "ord_ok" || len(dash.RecentFailed) != 1 || dash.RecentFailed[0].ID != "ord_fail" {
		t.Fatalf("unexpected dashboard payload: %+v raw=%s", dash, rrDash.Body.String())
	}

	// No bulk write has per-asset evidence or an explicit safe scope. Neither
	// generate nor rebuild may change a file just because media_asset is active.
	for _, endpoint := range []string{"/api/v1/system/strm/generate", "/api/v1/system/strm/rebuild"} {
		rr := reqDo(http.MethodPost, endpoint, map[string]any{})
		if rr.Code != http.StatusConflict || !strings.Contains(rr.Body.String(), `"written":0`) {
			t.Fatalf("unsafe bulk STRM write was not held: %s %d %s", endpoint, rr.Code, rr.Body.String())
		}
		if b, e := os.ReadFile(existingSTRM); e != nil || string(b) != "old-content" {
			t.Fatalf("protected operation modified existing STRM: %q %v", b, e)
		}
		for _, name := range []string{missingSTRM, outsideSTRM} {
			if _, e := os.Lstat(name); !os.IsNotExist(e) {
				t.Fatalf("unexpected file write: %s %v", name, e)
			}
		}
	}

	// Shadow mode blocks STRM generate/rebuild.
	srv.AttachOrchestrator(orchestrator.New(ds, jc, nil, nil, orchestrator.Config{ShadowMode: true}))
	if rr := reqDo(http.MethodPost, "/api/v1/system/strm/generate", map[string]any{}); rr.Code != http.StatusConflict {
		t.Fatalf("shadow generate = %d, want 409", rr.Code)
	}
}
