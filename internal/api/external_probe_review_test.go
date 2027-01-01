package api

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"automedia/internal/runtime/jobcenter"
	"automedia/internal/runtime/orchestrator"
)

func reviewExternalServer(t *testing.T) (*Server, func(string, string, any) *httptest.ResponseRecorder) {
	t.Helper()
	ctx := context.Background()
	s, d := newAuthFixture(t, t.TempDir())
	t.Cleanup(func() { d.Close(ctx) })
	jc := jobcenter.New(jobcenter.DefaultConfig())
	t.Cleanup(func() { jc.Drain(ctx) })
	o := orchestrator.New(d, jc, nil, nil, orchestrator.Config{ShadowMode: true})
	s.AttachOrchestrator(o)
	cookie, csrf := authLoginFixture(t, s, "automedia", "automedia", false)
	return s, func(method, path string, body any) *httptest.ResponseRecorder {
		raw, _ := json.Marshal(body)
		req := httptest.NewRequest(method, "/api/v1/external-sources"+path, bytes.NewReader(raw))
		req.AddCookie(cookie)
		req.Header.Set("X-CSRF-Token", csrf)
		w := httptest.NewRecorder()
		s.Handler().ServeHTTP(w, req)
		return w
	}
}
func reviewCreateSource(t *testing.T, request func(string, string, any) *httptest.ResponseRecorder, address string) string {
	t.Helper()
	w := request("POST", "", map[string]any{"name": "fixture", "kind": "rss", "url": address, "token": "old-fixture-secret", "enabled": true})
	var v struct{ ID string }
	if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &v) != nil || v.ID == "" || strings.Contains(w.Body.String(), "old-fixture-secret") {
		t.Fatal(w.Code, w.Body.String())
	}
	return v.ID
}
func TestSavedExternalProbeLateReceiptCannotRevertConfig(t *testing.T) {
	for _, mode := range []string{"disable", "credentials", "address", "delete", "ABA"} {
		t.Run(mode, func(t *testing.T) {
			s, req := reviewExternalServer(t)
			entered := make(chan struct{})
			release := make(chan struct{})
			endpoint := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Header.Get("Authorization") != "Bearer old-fixture-secret" {
					t.Error("wrong admitted token")
				}
				close(entered)
				select {
				case <-release:
				case <-r.Context().Done():
				}
				fmt.Fprint(w, "<rss><channel/></rss>")
			}))
			defer endpoint.Close()
			id := reviewCreateSource(t, req, endpoint.URL)
			done := make(chan *httptest.ResponseRecorder, 1)
			go func() { done <- req("POST", "/"+id+"/test", nil) }()
			select {
			case <-entered:
			case <-time.After(3 * time.Second):
				close(release)
				t.Fatal("probe never started")
			}
			alter := func(body any) {
				if w := req("PATCH", "/"+id, body); w.Code != 200 {
					t.Error(w.Code, w.Body.String())
				}
			}
			switch mode {
			case "disable":
				alter(map[string]any{"enabled": false})
			case "credentials":
				alter(map[string]any{"token": "new-fixture-secret"})
			case "address":
				alter(map[string]any{"url": endpoint.URL + "/different", "token": "new-fixture-secret"})
			case "delete":
				if w := req("DELETE", "/"+id, nil); w.Code != 200 {
					t.Error(w.Code, w.Body.String())
				}
			case "ABA":
				alter(map[string]any{"enabled": false})
				alter(map[string]any{"enabled": true})
			}
			expected, readErr := s.externalSourceSnapshot(context.Background(), id)
			close(release)
			select {
			case w := <-done:
				if w.Code != 409 || strings.Contains(w.Body.String(), "fixture-secret") {
					t.Fatal("stale probe overwrote config", w.Code, w.Body.String())
				}
			case <-time.After(5 * time.Second):
				t.Fatal("probe did not finish")
			}
			after, afterErr := s.externalSourceSnapshot(context.Background(), id)
			if mode == "delete" {
				if readErr == nil || afterErr == nil {
					t.Fatal("deleted source reinserted")
				}
				return
			}
			if readErr != nil || afterErr != nil || after.Raw != expected.Raw || after.Version != expected.Version || after.Source.LastCheckedAt != "" {
				t.Fatal("probe changed newer config", mode, readErr, afterErr)
			}
		})
	}
}
func TestSavedProbeOnlyWritesObservationFields(t *testing.T) {
	s, req := reviewExternalServer(t)
	ep := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { fmt.Fprint(w, "<rss><channel/></rss>") }))
	defer ep.Close()
	id := reviewCreateSource(t, req, ep.URL)
	before, e := s.externalSourceSnapshot(context.Background(), id)
	if e != nil {
		t.Fatal(e)
	}
	if w := req("POST", "/"+id+"/test", nil); w.Code != 200 {
		t.Fatal(w.Code, w.Body.String())
	}
	after, e := s.externalSourceSnapshot(context.Background(), id)
	if e != nil || after.Version != before.Version || after.Source.UpdatedAt != before.Source.UpdatedAt || after.Source.LastCheckedAt == "" || after.Source.LastSuccessAt == "" || after.Source.Token != before.Source.Token || after.Source.Address != before.Source.Address || after.Source.Enabled != before.Source.Enabled {
		t.Fatal("observation changed business configuration", e)
	}
}
func TestManualSourceProbeRedirectProtectionAndSanitization(t *testing.T) {
	s, req := reviewExternalServer(t)
	var safe, unapproved, challenge atomic.Int32
	destination := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { unapproved.Add(1) }))
	defer destination.Close()
	source := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/redirect":
			http.Redirect(w, r, destination.URL, 302)
		case "/forbidden":
			w.WriteHeader(403)
			fmt.Fprint(w, "ordinary forbidden")
		case "/challenge":
			challenge.Add(1)
			w.Header().Set("Retry-After", "14400")
			w.WriteHeader(503)
			fmt.Fprint(w, "<html>CAPTCHA verification required</html>")
		default:
			safe.Add(1)
			fmt.Fprint(w, "<rss><channel/></rss>")
		}
	}))
	defer source.Close()
	probe := func(url string) *httptest.ResponseRecorder {
		return req("POST", "/test", map[string]any{"kind": "rss", "url": url, "token": "synthetic-secret"})
	}
	for _, path := range []string{"/redirect?secret=hidden-url-token", "/forbidden?secret=hidden-url-token"} {
		w := probe(source.URL + path)
		if w.Code != 502 || strings.Contains(w.Body.String(), "hidden-url-token") || strings.Contains(w.Body.String(), "synthetic-secret") {
			t.Fatal(w.Code, w.Body.String())
		}
	}
	if unapproved.Load() != 0 {
		t.Fatal("redirect contacted second destination")
	}
	// Generic 403 must not poison other sources.
	if w := probe(source.URL + "/safe"); w.Code != 200 || safe.Load() != 1 {
		t.Fatal(w.Code, w.Body.String())
	}
	if w := probe(source.URL + "/challenge"); w.Code != 502 || !strings.Contains(w.Body.String(), "source_protected") {
		t.Fatal(w.Code, w.Body.String())
	}
	var until int64
	if e := s.store.Runtime.ReadDB().QueryRow("SELECT retry_after FROM source_poll_state WHERE source_key='global'").Scan(&until); e != nil || until-time.Now().Unix() < 14395 {
		t.Fatal("manual protection not persisted", until, e)
	}
	// Reconstruct orchestrator to verify manual and automatic paths share protection.
	jc := jobcenter.New(jobcenter.DefaultConfig())
	defer jc.Drain(context.Background())
	s.AttachOrchestrator(orchestrator.New(s.store, jc, nil, nil, orchestrator.Config{ShadowMode: true}))
	if w := probe(source.URL + "/safe"); w.Code != 502 || safe.Load() != 1 || challenge.Load() != 1 {
		t.Fatal("manual guard bypassed", w.Code, w.Body.String())
	}
}
