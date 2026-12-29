package api

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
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
			_, _ = w.Write([]byte(`{"images":{}}`))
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
	if rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), `"airedCount":124`) {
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
	if rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), `"status":"resolved"`) || !strings.Contains(rr.Body.String(), `"declaredEpisode":1`) {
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
