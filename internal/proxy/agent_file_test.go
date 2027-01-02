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
	"strconv"
	"strings"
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

func TestAgentPublicHostAuthorityValidation(t *testing.T) {
	const lan = "nas.local.test:8097"
	const pub = "drivemby.example.test"
	const origin = "http://bridge.example.test:11580"
	const drive = "saved-drive"

	for _, bad := range []string{
		"https://drivemby.example.test",
		"drivemby.example.test/emby",
		"drivemby.example.test,other.test",
		"drivemby.example.test ",
		" drivemby.example.test",
		"   ",
		"drivemby.example.test:0",
		"drivemby.example.test:99999",
		"drivemby.example.test:",
		"user@drivemby.example.test",
		"drivemby.example.test?a=1",
		"drivemby.example.test#frag",
	} {
		if _, err := NewAgentIngressObserverWithHosts(lan, bad, nil); err == nil {
			t.Fatalf("observer accepted invalid public host %q", bad)
		}
		if _, err := NewAgentFilesWithHosts("http://agent.invalid:18097", lan, bad, origin, drive, http.NotFoundHandler(), nil); err == nil {
			t.Fatalf("managed handler accepted invalid public host %q", bad)
		}
	}

	var agentCalls int
	agent := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		agentCalls++
		if r.Host != lan {
			t.Errorf("upstream Host = %q, want canonical LAN %q", r.Host, lan)
		}
		w.WriteHeader(403)
	}))
	defer agent.Close()

	var logs []string
	record := func(s string) { logs = append(logs, s) }

	observeNoPub, err := NewAgentIngressObserverWithHosts(lan, "", record)
	if err != nil {
		t.Fatal(err)
	}
	manageNoPub, err := NewAgentFilesWithHosts(agent.URL, lan, "", origin, drive, http.NotFoundHandler(), record)
	if err != nil {
		t.Fatal(err)
	}
	for _, h := range []http.Handler{observeNoPub, manageNoPub} {
		r := httptest.NewRequest(http.MethodGet, "/f/tok/sample.strm", nil)
		r.Host = pub
		r.Header.Set("User-Agent", "Rex/1.3")
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		if w.Code != 421 {
			t.Fatalf("unconfigured public host got %d, want 421", w.Code)
		}
	}

	observePub, err := NewAgentIngressObserverWithHosts(lan, pub, record)
	if err != nil {
		t.Fatal(err)
	}
	managePub, err := NewAgentFilesWithHosts(agent.URL, lan, pub, origin, drive, http.NotFoundHandler(), record)
	if err != nil {
		t.Fatal(err)
	}

	for _, host := range []string{lan, strings.ToUpper(lan), pub, strings.ToUpper(pub), pub + ":443"} {
		r := httptest.NewRequest(http.MethodGet, "/f/tok/sample.strm", nil)
		r.Host = host
		r.Header.Set("User-Agent", "Rex/1.3")
		w := httptest.NewRecorder()
		observePub.ServeHTTP(w, r)
		if w.Code != 503 {
			t.Fatalf("observe host %q got %d, want 503", host, w.Code)
		}
		r2 := httptest.NewRequest(http.MethodGet, "/f/tok/sample.strm", nil)
		r2.Host = host
		r2.Header.Set("User-Agent", "Rex/1.3")
		w2 := httptest.NewRecorder()
		managePub.ServeHTTP(w2, r2)
		if w2.Code != 403 {
			t.Fatalf("managed host %q got %d, want 403 from upstream", host, w2.Code)
		}
	}
	if agentCalls != 5 {
		t.Fatalf("agentCalls = %d, want 5", agentCalls)
	}

	for _, badHost := range []string{"evil.example.test", pub + ":8443", ""} {
		r := httptest.NewRequest(http.MethodGet, "/f/tok/sample.strm", nil)
		r.Host = badHost
		r.Header.Set("User-Agent", "Rex/1.3")
		w := httptest.NewRecorder()
		observePub.ServeHTTP(w, r)
		if w.Code != 421 {
			t.Fatalf("observe bad host %q got %d, want 421", badHost, w.Code)
		}
		r2 := httptest.NewRequest(http.MethodGet, "/f/tok/sample.strm", nil)
		r2.Host = badHost
		r2.Header.Set("User-Agent", "Rex/1.3")
		w2 := httptest.NewRecorder()
		managePub.ServeHTTP(w2, r2)
		if w2.Code != 421 {
			t.Fatalf("managed bad host %q got %d, want 421", badHost, w2.Code)
		}
	}
	if agentCalls != 5 {
		t.Fatalf("rejected hosts reached upstream: agentCalls = %d", agentCalls)
	}
}

func TestAgentManagedAttachments(t *testing.T) {
	const lan = "nas.local.test:8097"
	const pub = "drivemby.example.test"
	const origin = "http://bridge.example.test:11580"
	const drive = "saved-drive"

	var upstreamCalls int
	var lastRange, lastIfNoneMatch, lastCookie, lastAuth string
	agent := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		upstreamCalls++
		lastRange = r.Header.Get("Range")
		lastIfNoneMatch = r.Header.Get("If-None-Match")
		lastCookie = r.Header.Get("Cookie")
		lastAuth = r.Header.Get("Authorization")

		switch {
		case strings.HasSuffix(r.URL.Path, "redirect.ass"):
			w.Header().Set("Location", "https://evil.invalid/sub.ass")
			w.WriteHeader(http.StatusFound)
		case strings.HasSuffix(r.URL.Path, "huge.sup"):
			w.Header().Set("Content-Length", strconv.FormatInt(maxAgentAttachmentBytes+1, 10))
			w.WriteHeader(http.StatusOK)
		case strings.HasSuffix(r.URL.Path, "denied.srt"):
			w.WriteHeader(http.StatusForbidden)
		case strings.HasSuffix(r.URL.Path, "missing.png"):
			w.WriteHeader(http.StatusNotFound)
		case r.Header.Get("If-None-Match") == `"v1"`:
			w.Header().Set("ETag", `"v1"`)
			w.Header().Set("Last-Modified", "Sat, 02 Jan 2027 00:00:00 GMT")
			w.WriteHeader(http.StatusNotModified)
		case strings.HasSuffix(r.URL.Path, "poster.jpg"):
			body := []byte("0123456789")
			w.Header().Set("Content-Type", "image/jpeg")
			w.Header().Set("ETag", `"img1"`)
			http.ServeContent(w, r, "poster.jpg", time.Date(2027, 1, 2, 0, 0, 0, 0, time.UTC), bytes.NewReader(body))
		case strings.HasSuffix(r.URL.Path, "sub.ass"):
			w.Header().Set("Content-Type", "text/plain; charset=utf-8")
			w.Header().Set("Set-Cookie", "agent=leak")
			w.WriteHeader(http.StatusOK)
			if r.Method != http.MethodHead {
				_, _ = w.Write([]byte("[Script Info]"))
			}
		case strings.HasSuffix(r.URL.Path, "cover.png"):
			w.Header().Set("Content-Type", "image/png")
			w.WriteHeader(http.StatusOK)
			if r.Method != http.MethodHead {
				_, _ = w.Write([]byte("PNGDATA"))
			}
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer agent.Close()

	playbackCalled := 0
	playback := http.HandlerFunc(func(http.ResponseWriter, *http.Request) { playbackCalled++ })
	var logs []string
	record := func(s string) { logs = append(logs, s) }

	h, err := NewAgentFilesWithHosts(agent.URL, lan, pub, origin, drive, playback, record)
	if err != nil {
		t.Fatal(err)
	}
	obs, err := NewAgentIngressObserverWithHosts(lan, pub, record)
	if err != nil {
		t.Fatal(err)
	}

	doReq := func(handler http.Handler, method, host, target string, hdrs map[string]string) *httptest.ResponseRecorder {
		r := httptest.NewRequest(method, target, nil)
		r.Host = host
		r.Header.Set("Cookie", "secret=1")
		r.Header.Set("Authorization", "Bearer secret")
		for k, v := range hdrs {
			r.Header.Set(k, v)
		}
		w := httptest.NewRecorder()
		handler.ServeHTTP(w, r)
		return w
	}

	// 200 streaming .ass with credential stripping and security headers
	w := doReq(h, http.MethodGet, pub, "/f/tok/sub.ass", nil)
	if w.Code != 200 || w.Body.String() != "[Script Info]" {
		t.Fatalf(".ass GET = %d body=%q", w.Code, w.Body.String())
	}
	if w.Header().Get("X-Content-Type-Options") != "nosniff" || w.Header().Get("Cache-Control") != "private, no-store" || w.Header().Get("Set-Cookie") != "" {
		t.Fatalf("unexpected attachment headers: %v", w.Header())
	}
	if lastCookie != "" || lastAuth != "" {
		t.Fatalf("credentials forwarded to agent: cookie=%q auth=%q", lastCookie, lastAuth)
	}

	// 200 .png via LAN
	w = doReq(h, http.MethodGet, lan, "/f/tok/cover.png", nil)
	if w.Code != 200 || w.Body.String() != "PNGDATA" || w.Header().Get("Content-Type") != "image/png" {
		t.Fatalf(".png GET = %d body=%q ct=%q", w.Code, w.Body.String(), w.Header().Get("Content-Type"))
	}

	// HEAD .ass returns no body
	w = doReq(h, http.MethodHead, pub, "/f/tok/sub.ass", nil)
	if w.Code != 200 || w.Body.Len() != 0 {
		t.Fatalf(".ass HEAD = %d len=%d", w.Code, w.Body.Len())
	}

	// 206 partial content with Range forwarding
	w = doReq(h, http.MethodGet, pub, "/f/tok/poster.jpg", map[string]string{"Range": "bytes=2-5"})
	if w.Code != 206 || w.Body.String() != "2345" || lastRange != "bytes=2-5" || w.Header().Get("Content-Range") != "bytes 2-5/10" {
		t.Fatalf("poster.jpg Range = %d body=%q rangeSent=%q cr=%q", w.Code, w.Body.String(), lastRange, w.Header().Get("Content-Range"))
	}

	// 304 Not Modified with If-None-Match forwarding
	w = doReq(h, http.MethodGet, pub, "/f/tok/poster.jpg", map[string]string{"If-None-Match": `"v1"`})
	if w.Code != 304 || lastIfNoneMatch != `"v1"` || w.Header().Get("ETag") != `"v1"` || w.Header().Get("Cache-Control") != "private, no-store" {
		t.Fatalf("poster.jpg 304 = %d inm=%q etag=%q cc=%q", w.Code, lastIfNoneMatch, w.Header().Get("ETag"), w.Header().Get("Cache-Control"))
	}

	// Upstream 403 / 404 passed through
	if w := doReq(h, http.MethodGet, pub, "/f/tok/denied.srt", nil); w.Code != 403 {
		t.Fatalf("denied.srt = %d, want 403", w.Code)
	}
	if w := doReq(h, http.MethodGet, pub, "/f/tok/missing.png", nil); w.Code != 404 {
		t.Fatalf("missing.png = %d, want 404", w.Code)
	}

	// Upstream redirect blocked as 502
	if w := doReq(h, http.MethodGet, pub, "/f/tok/redirect.ass", nil); w.Code != 502 {
		t.Fatalf("redirect.ass = %d, want 502", w.Code)
	}

	// Oversized attachment blocked as 502
	if w := doReq(h, http.MethodGet, pub, "/f/tok/huge.sup", nil); w.Code != 502 {
		t.Fatalf("huge.sup = %d, want 502", w.Code)
	}

	// Non-allowlisted routes never reach Agent or playback
	before := upstreamCalls
	for _, target := range []string{"/f/tok/movie.nfo", "/f/tok/movie.mkv", "/f/tok/data.json", "/ui/app.js", "/emby/Items"} {
		if w := doReq(h, http.MethodGet, pub, target, nil); w.Code != 404 {
			t.Fatalf("%s = %d, want 404", target, w.Code)
		}
	}
	for _, target := range []string{"/f/../secret.ass", "/f/%2e%2e/secret.ass"} {
		if w := doReq(h, http.MethodGet, pub, target, nil); w.Code != 400 {
			t.Fatalf("%s = %d, want 400", target, w.Code)
		}
	}
	if upstreamCalls != before {
		t.Fatalf("disallowed routes reached agent: %d -> %d", before, upstreamCalls)
	}
	if playbackCalled != 0 {
		t.Fatalf("attachment requests invoked 115 playback handler %d times", playbackCalled)
	}

	// Observe mode classifies attachment as eligible without calling Agent, and .nfo as blocked_route
	logs = nil
	if w := doReq(obs, http.MethodGet, pub, "/f/tok/sub.ass", nil); w.Code != 503 {
		t.Fatalf("observe .ass = %d, want 503", w.Code)
	}
	if w := doReq(obs, http.MethodGet, pub, "/f/tok/movie.nfo", nil); w.Code != 503 {
		t.Fatalf("observe .nfo = %d, want 503", w.Code)
	}
	if upstreamCalls != before {
		t.Fatalf("observe mode contacted upstream")
	}
	joined := strings.Join(logs, "\n")
	if !strings.Contains(joined, "agent_ingress route=attachment ua=absent stage=observe_eligible") {
		t.Fatalf("missing attachment observe_eligible log: %s", joined)
	}
	if !strings.Contains(joined, "agent_ingress route=other ua=absent stage=observe_blocked_route") {
		t.Fatalf("missing .nfo observe_blocked_route log: %s", joined)
	}
}
