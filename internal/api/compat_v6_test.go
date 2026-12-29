package api

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"automedia/internal/adapter/pan115"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/runtime/lifecycle"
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
