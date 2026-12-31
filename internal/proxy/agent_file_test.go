package proxy

import (
	"bytes"
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"testing"
	"time"

	"automedia/internal/adapter/pan115"
)

type uaMock struct {
	stubProvider
	agents []string
	link   string
}

func (s *uaMock) DirectLinkWithUA(_ context.Context, _ string, ua string) (string, error) {
	s.agents = append(s.agents, ua)
	if s.link != "" {
		return s.link, nil
	}
	return "https://fixture.invalid/payload", nil
}

func TestAgentFileEndToEnd(t *testing.T) {
	const authority = "nas.example.test:8097"
	const origin = "http://bridge.example.test:11580"
	const drive = "saved-drive"
	key := []byte("abcdefghijklmnopqrstuvwxyz123456")
	k := filepath.Join(t.TempDir(), "key")
	if err := os.WriteFile(k, key, 0600); err != nil {
		t.Fatal(err)
	}
	p := &uaMock{}
	px := NewPlaybackProxy(p, pan115.NewCoordinator(0, nil), time.Minute)
	px.SetSigningKeyPath(k)
	signed, e := BuildSTRMURL(origin, "/library/season/sample.mkv", "fixture", drive, key)
	if e != nil {
		t.Fatal(e)
	}
	location := signed
	status := 302
	calls := 0
	const path = "/f/1900000000/fixture/S01E06.%E6%B5%8B%E8%AF%95%20100%25.strm"
	agent := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		if r.URL.EscapedPath() != path || r.Host != authority || r.URL.RawQuery != "a=1" {
			t.Error("signed file path, query or host not preserved")
		}
		if r.Header.Get("Authorization") != "" || r.Header.Get("Cookie") != "" {
			t.Error("unrelated credential was forwarded")
		}
		w.Header().Set("Location", location)
		w.WriteHeader(status)
	}))
	defer agent.Close()
	var last string
	files, err := NewAgentFiles(agent.URL, authority, origin, drive, px, func(s string) { last = s })
	if err != nil {
		t.Fatal(err)
	}
	call := func(method, uri, host, ua string) int {
		r := httptest.NewRequest(method, uri, nil)
		r.Host = host
		r.Header.Set("User-Agent", ua)
		r.Header.Set("Cookie", "test=opaque")
		r.Header.Set("Authorization", "test")
		w := httptest.NewRecorder()
		files.ServeHTTP(w, r)
		return w.Code
	}
	for _, ua := range []string{"Rex/fixture", "Rex/fixture", "LocalPlayer/fixture"} {
		if got := call("GET", path+"?a=1", authority, ua); got != 302 {
			t.Fatalf("redirect = %d", got)
		}
	}
	if got := call("HEAD", path+"?a=1", authority, "Rex/fixture"); got != 302 {
		t.Fatalf("HEAD = %d", got)
	}
	if calls != 4 || len(p.agents) != 2 || p.agents[0] != "Rex/fixture" || p.agents[1] != "LocalPlayer/fixture" || last != "agent_ingress route=file ua=present stage=verified_redirect_http_302" {
		t.Fatalf("did not revalidate each token / isolate direct links by UA")
	}
	status = 403
	if got := call("GET", path+"?a=1", authority, "ignored"); got != 403 || len(p.agents) != 2 {
		t.Fatal("invalid file token did not stop")
	}
	status = 302
	location, e = BuildSTRMURL(origin, "/library/sample.mkv", "fixture", "other-drive", key)
	if e != nil {
		t.Fatal(e)
	}
	if got := call("GET", path+"?a=1", authority, "ignored"); got != 403 || len(p.agents) != 2 {
		t.Fatal("other account was not blocked")
	}
	location = "https://foreign.invalid/redirect"
	if got := call("GET", path+"?a=1", authority, "ignored"); got != 502 || len(p.agents) != 2 {
		t.Fatal("unexpected redirect accepted")
	}
	location = signed + "x"
	if got := call("GET", path+"?a=1", authority, "ignored"); got != 403 || len(p.agents) != 2 {
		t.Fatal("signature not verified")
	}
	prev := calls
	if call("POST", path, authority, "") != 405 || call("GET", "/ui", authority, "") != 404 || call("GET", path, "elsewhere.test", "") != 421 || calls != prev {
		t.Fatal("unexpected route reached agent")
	}
}

// A real LAN-like HTTP client follows the signed URL to a synthetic, local
// byte-range origin. No external media, credentials or provider involved.
func TestRexLikeRangeAcrossAgentAndRedirect(t *testing.T) {
	const ua = "RexFixture/1.3"
	const drive = "fixture"
	const origin = "http://registered.invalid:11580"
	media := []byte("0123456789")
	cdn := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.UserAgent() != ua {
			w.WriteHeader(403)
			return
		}
		http.ServeContent(w, r, "demo.bin", time.Time{}, bytes.NewReader(media))
	}))
	defer cdn.Close()
	key := []byte("abcdefghijklmnopqrstuvwxyz123456")
	k := filepath.Join(t.TempDir(), "key")
	if e := os.WriteFile(k, key, 0600); e != nil {
		t.Fatal(e)
	}
	signed, e := BuildSTRMURL(origin, "/library/demo.mkv", "unit", drive, key)
	if e != nil {
		t.Fatal(e)
	}
	privateAgent := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/f/fixture/demo.strm" {
			w.WriteHeader(404)
			return
		}
		w.Header().Set("Location", signed)
		w.WriteHeader(302)
	}))
	defer privateAgent.Close()
	p := &uaMock{link: cdn.URL + "/demo"}
	px := NewPlaybackProxy(p, pan115.NewCoordinator(0, nil), time.Minute)
	px.SetSigningKeyPath(k)
	entry := httptest.NewUnstartedServer(nil)
	defer entry.Close()
	h, e := NewAgentFiles(privateAgent.URL, entry.Listener.Addr().String(), origin, drive, px, nil)
	if e != nil {
		t.Fatal(e)
	}
	entry.Config.Handler = h
	entry.Start()
	client := entry.Client()
	client.CheckRedirect = func(r *http.Request, v []*http.Request) error {
		a, _ := url.Parse(cdn.URL)
		if r.URL.Host != a.Host || len(v) != 1 {
			return http.ErrUseLastResponse
		}
		return nil
	}
	r, e := http.NewRequest("GET", entry.URL+"/f/fixture/demo.strm", nil)
	if e != nil {
		t.Fatal(e)
	}
	r.Header.Set("User-Agent", ua)
	r.Header.Set("Range", "bytes=2-4")
	resp, e := client.Do(r)
	if e != nil {
		t.Fatal(e)
	}
	defer resp.Body.Close()
	raw, e := io.ReadAll(resp.Body)
	if e != nil || resp.StatusCode != 206 || string(raw) != "234" || resp.Header.Get("Content-Range") != "bytes 2-4/10" || len(p.agents) != 1 || p.agents[0] != ua {
		t.Fatalf("range/UA contract failed (%d)", resp.StatusCode)
	}
}
