package api

import (
	"bufio"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestConsoleEventsFollowCurrentLogin(t *testing.T) {
	t.Setenv("AUTOMEDIA_ADMIN_USERNAME", "test-member")
	t.Setenv("AUTOMEDIA_ADMIN_PASSWORD", "fixture-password")
	t.Setenv("AUTOMEDIA_AUTH_DISABLED", "false")
	s, store := newAuthFixture(t, t.TempDir())
	defer store.Close(context.Background())
	h := httptest.NewServer(s.Handler())
	defer h.Close()
	defer s.sse.Stop()
	client := h.Client()
	client.Timeout = 4 * time.Second
	noLogin, err := client.Get(h.URL + "/api/v7/events")
	if err != nil {
		t.Fatal(err)
	}
	noLogin.Body.Close()
	if noLogin.StatusCode != http.StatusUnauthorized {
		t.Fatalf("expected sign-in required, got %d", noLogin.StatusCode)
	}
	cookie, csrf := authLoginFixture(t, s, "test-member", "fixture-password", true)
	req, _ := http.NewRequest(http.MethodGet, h.URL+"/api/v7/events", nil)
	req.AddCookie(cookie)
	res, err := client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	if res.StatusCode != 200 || res.Header.Get("Content-Type") != "text/event-stream" {
		t.Fatalf("valid session stream: %d", res.StatusCode)
	}
	scanner := bufio.NewScanner(res.Body)
	if !scanner.Scan() || scanner.Text() != ": connected" || !scanner.Scan() {
		t.Fatal("missing initial event stream")
	}
	s.sse.Publish("fixture.before", "allowed")
	if !scanner.Scan() || scanner.Text() != "event: fixture.before" || !scanner.Scan() || !strings.Contains(scanner.Text(), "allowed") || !scanner.Scan() {
		t.Fatal("did not receive expected event")
	}
	logout := authRequest(t, s, "POST", "logout", nil, cookie, csrf)
	if logout.Code != 200 {
		t.Fatalf("logout: %d", logout.Code)
	}
	s.sse.Publish("fixture.after", "after logout")
	if scanner.Scan() {
		t.Error("stream remained open after logout")
	}
	if scanner.Err() != nil {
		t.Fatalf("expected orderly stream end after logout, got %v", scanner.Err())
	}
}

func TestConsoleManagementRoutesAndPublicHealth(t *testing.T) {
	t.Setenv("AUTOMEDIA_ADMIN_USERNAME", "fixture")
	t.Setenv("AUTOMEDIA_ADMIN_PASSWORD", "fixture-only")
	t.Setenv("AUTOMEDIA_AUTH_DISABLED", "false")
	s, store := newAuthFixture(t, t.TempDir())
	defer store.Close(context.Background())
	c, csrf := authLoginFixture(t, s, "fixture", "fixture-only", false)
	call := func(method, path string, cookie *http.Cookie, token string) *httptest.ResponseRecorder {
		r := httptest.NewRequest(method, path, strings.NewReader("{}"))
		if cookie != nil {
			r.AddCookie(cookie)
		}
		r.Header.Set("X-CSRF-Token", token)
		w := httptest.NewRecorder()
		s.Handler().ServeHTTP(w, r)
		return w
	}
	h := call("GET", "/api/v7/health", nil, "")
	var fields map[string]any
	if h.Code != 200 || json.Unmarshal(h.Body.Bytes(), &fields) != nil || len(fields) != 2 || fields["status"] != "ok" || fields["version"] != "test" {
		t.Fatalf("unexpected public fields: %s", h.Body)
	}
	for _, tc := range []struct{ method, path string }{{"POST", "/api/v7/diagnostics/dry-run"}, {"POST", "/api/v7/diagnostics/export"}, {"GET", "/api/v7/pan115/circuit"}, {"POST", "/api/v7/pan115/circuit/reset"}} {
		if w := call(tc.method, tc.path, nil, ""); w.Code != 401 {
			t.Errorf("%s requires login: %d", tc.path, w.Code)
		}
		if tc.method == "POST" {
			if w := call("POST", tc.path, c, ""); w.Code != 403 {
				t.Errorf("%s requires CSRF: %d", tc.path, w.Code)
			}
		}
	}
	if w := call("GET", "/api/v7/pan115/circuit", c, ""); w.Code != 200 {
		t.Errorf("authenticated state: %d", w.Code)
	}
	if w := call("POST", "/api/v7/diagnostics/export", c, csrf); w.Code != 200 {
		t.Errorf("fixture diagnostics: %d", w.Code)
	}
}
