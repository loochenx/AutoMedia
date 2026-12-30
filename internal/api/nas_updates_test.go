package api

import (
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

type tagTransport func(*http.Request) (*http.Response, error)

func (f tagTransport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestNASCheckVersionOrdering(t *testing.T) {
	for current, want := range map[string]string{"v7.0.9": "available", "v7.0.10-rc.1": "available", "v7.0.10": "current", "v7.1.0": "ahead", "dev": "unknown", "v7.0": "unknown"} {
		if got := nasVersionState(current, "v7.0.10"); got != want {
			t.Errorf("%s: got %s, want %s", current, got, want)
		}
	}
}

func TestNASCheckOnlyOnRequest(t *testing.T) {
	t.Setenv("AUTOMEDIA_AUTH_DISABLED", "true")
	s := NewServer(nil, nil, nil, "", "7.0.9")
	version := httptest.NewRecorder()
	s.Handler().ServeHTTP(version, httptest.NewRequest("GET", "/api/v1/system/version", nil))
	if version.Code != 200 || version.Header().Get("Cache-Control") != "no-store" {
		t.Fatal("running version must be served live")
	}
	const path = "/api/v1/system/updates"
	tag := func(name, hash string) string {
		return fmt.Sprintf(`{"name":"%s","digest":"sha256:%s","images":[{"os":"linux","architecture":"amd64"},{"os":"linux","architecture":"arm64"}]}`, name, strings.Repeat(hash, 64))
	}
	promoted := tag("v7", "a")
	match := tag("v7.0.10", "a")
	raw := `{"results":[` + strings.Join([]string{tag("v7.0.11", "b"), tag("v7.2.0-rc.1", "a"), promoted, match}, ",") + `]}`
	calls, code := 0, 200
	s.nas.transport = tagTransport(func(r *http.Request) (*http.Response, error) {
		calls++
		if r.URL.String() != nasTagsURL || r.Method != "GET" || r.Header.Get("Authorization") != "" || r.Header.Get("Cookie") != "" {
			t.Fatal("unexpected registry request")
		}
		return &http.Response{StatusCode: code, Header: http.Header{"Location": {"https://invalid.example/"}}, Body: io.NopCloser(strings.NewReader(raw))}, nil
	})
	probe := func(check bool, want int) string {
		t.Helper()
		req := httptest.NewRequest("GET", path, nil)
		if check {
			req = httptest.NewRequest("POST", path+"/check", nil)
		}
		req.Header.Set("Cookie", "private=session")
		req.Header.Set("Authorization", "Bearer private")
		rec := httptest.NewRecorder()
		s.Handler().ServeHTTP(rec, req)
		if rec.Code != want {
			t.Fatalf("status %d: %s", rec.Code, rec.Body.String())
		}
		return rec.Body.String()
	}
	if strings.Contains(probe(false, 200), "checkedAt") || calls != 0 {
		t.Fatal("listing triggered an external request")
	}
	s.nas.active.Lock()
	probe(true, 409)
	s.nas.active.Unlock()
	result := probe(true, 200)
	if calls != 1 || !strings.Contains(result, `"nasVersionState":"available"`) || !strings.Contains(result, `"targetVersion":"v7.0.10"`) || !strings.Contains(result, `"checkedAt"`) {
		t.Fatal(result)
	}
	if probe(false, 200) != result || calls != 1 {
		t.Fatal("GET lost the observation or rechecked")
	}
	for _, bad := range []string{"<html>", `{"results":[` + match + `]}`, `{"results":[` + promoted + "," + tag("v7.0.11", "b") + `]}`, strings.ReplaceAll(raw, "arm64", "unknown"), strings.Repeat("x", 2<<20+1)} {
		raw = bad
		probe(true, 502)
		if strings.Contains(probe(false, 200), "checkedAt") {
			t.Fatal("failed check retained stale success")
		}
	}
	before := calls
	code = 302
	probe(true, 502)
	if calls != before+1 {
		t.Fatal("followed registry redirect")
	}
	code = 429
	probe(true, 502)
}
