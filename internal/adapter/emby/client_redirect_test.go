package emby

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
)

func TestRefreshRejectsEveryRedirectWithoutDispatchOrCredentialLeak(t *testing.T) {
	var initial, followed atomic.Int32
	other := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		followed.Add(1)
		if r.Header.Get("X-Emby-Token") != "" {
			t.Error("redirect leaked Emby token")
		}
		w.WriteHeader(http.StatusNoContent)
	}))
	defer other.Close()
	source := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		initial.Add(1)
		parts := strings.Split(r.URL.Path, "/")
		if len(parts) != 5 || strings.Join(parts[2:], "/") != "Library/Media/Updated" || r.Method != "POST" || r.Header.Get("X-Emby-Token") != "fixture-token" {
			t.Errorf("unexpected initial refresh: %s %s", r.Method, r.URL.Path)
			w.WriteHeader(400)
			return
		}
		code, e := strconv.Atoi(parts[1])
		if e != nil {
			w.WriteHeader(400)
			return
		}
		// Include a distinct origin and a path that must not enter errors/logs.
		w.Header().Set("Location", other.URL+"/secret-redirect-location")
		w.WriteHeader(code)
	}))
	defer source.Close()
	client := source.Client()
	var redirectPolicyCalls atomic.Int32
	client.CheckRedirect = func(*http.Request, []*http.Request) error { redirectPolicyCalls.Add(1); return nil }
	for code := 300; code < 400; code++ {
		c := NewClient(source.URL+fmt.Sprintf("/%d", code), "fixture-token", client)
		err := c.RefreshPath(context.Background(), "/fixture/file.strm")
		if err == nil || err.Error() != fmt.Sprintf("emby refresh path returned http %d", code) {
			t.Fatalf("status %d: %v", code, err)
		}
	}
	if initial.Load() != 100 || followed.Load() != 0 || redirectPolicyCalls.Load() != 0 {
		t.Fatalf("original=%d redirected=%d shared policy=%d", initial.Load(), followed.Load(), redirectPolicyCalls.Load())
	}
}

func TestRefreshPreservesSharedTLSClientAndPingPolicy(t *testing.T) {
	var pings, refreshes, redirects atomic.Int32
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/System/Ping":
			http.Redirect(w, r, "/pong", http.StatusFound)
		case "/pong":
			pings.Add(1)
			w.WriteHeader(http.StatusOK)
		case "/Library/Media/Updated":
			if r.Method != "POST" || r.Header.Get("X-Emby-Token") != "fixture-token" {
				t.Error("invalid refresh")
			}
			refreshes.Add(1)
			w.WriteHeader(http.StatusNoContent)
		default:
			t.Error("unexpected route")
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer server.Close()
	shared := server.Client() // trusts this local TLS server, not system defaults
	shared.CheckRedirect = func(*http.Request, []*http.Request) error { redirects.Add(1); return nil }
	c := NewClient(server.URL, "fixture-token", shared)
	if e := c.RefreshPath(context.Background(), "/fixture/file.strm"); e != nil {
		t.Fatal(e)
	}
	if e := c.Ping(context.Background()); e != nil {
		t.Fatal(e)
	}
	if pings.Load() != 1 || refreshes.Load() != 1 || redirects.Load() != 1 {
		t.Fatal(pings.Load(), refreshes.Load(), redirects.Load())
	}
}
