package proxy

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"automedia/internal/adapter/pan115"
)

type blockingLink struct {
	stubProvider
	started      chan struct{}
	release      chan struct{}
	ignoreCancel bool
	fail         error
}

func (p *blockingLink) DirectLinkWithUA(ctx context.Context, _, _ string) (string, error) {
	if p.calls.Add(1) == 1 {
		close(p.started)
	}
	if p.ignoreCancel {
		<-p.release
	} else {
		select {
		case <-ctx.Done():
			return "", ctx.Err()
		case <-p.release:
		}
	}
	return "http://fixture.invalid/local-only", p.fail
}

func reqToProxy(h http.Handler, ctx context.Context, method, path, ua string) int {
	r := httptest.NewRequest(method, path, nil).WithContext(ctx)
	if ua != "" {
		r.Header.Set("User-Agent", ua)
	}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	return w.Code
}

func TestPlaybackBurstSharesSingleAccountCall(t *testing.T) {
	p := &blockingLink{started: make(chan struct{}), release: make(chan struct{})}
	px := NewPlaybackProxy(p, pan115.NewCoordinator(0, nil), time.Minute)
	const path = "/proxy/play/fixture"
	const ua = "Player/fixture"
	results := make(chan int, 24)
	go func() { results <- reqToProxy(px, context.Background(), "HEAD", path, ua) }()
	<-p.started
	var wg sync.WaitGroup
	for i := 0; i < 20; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			results <- reqToProxy(px, context.Background(), "GET", path, ua)
		}()
	}
	var wrong atomic.Int32
	var distinct sync.WaitGroup
	for i := 0; i < 10; i++ {
		distinct.Add(1)
		go func() {
			defer distinct.Done()
			if reqToProxy(px, context.Background(), "GET", "/proxy/play/different", ua) != 503 {
				wrong.Add(1)
			}
			if reqToProxy(px, context.Background(), "GET", path, "Other/fixture") != 503 {
				wrong.Add(1)
			}
		}()
	}
	distinct.Wait()
	if wrong.Load() != 0 || p.calls.Load() != 1 {
		t.Fatal("distinct keys bypassed account gate")
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := px.resolveDirectLink(ctx, "fixture", ua); !errors.Is(err, context.Canceled) {
		t.Fatal("canceled follower did not detach")
	}
	close(p.release)
	wg.Wait()
	for i := 0; i < 21; i++ {
		if <-results != 302 {
			t.Fatal("concurrent request failed")
		}
	}
	if p.calls.Load() != 1 {
		t.Fatalf("upstream burst: %d calls", p.calls.Load())
	}
}

func TestPlaybackCanceledOwnerDoesNotStartReplacementOrCacheLateResult(t *testing.T) {
	p := &blockingLink{started: make(chan struct{}), release: make(chan struct{}), ignoreCancel: true}
	px := NewPlaybackProxy(p, pan115.NewCoordinator(0, nil), time.Minute)
	ctx, cancel := context.WithCancel(context.Background())
	result := make(chan error, 1)
	go func() { _, err := px.resolveDirectLink(ctx, "fixture", "FixtureUA/1"); result <- err }()
	<-p.started
	cancel()
	// This dummy client disregards cancellation and emits a late success.
	close(p.release)
	if err := <-result; !errors.Is(err, context.Canceled) {
		t.Fatalf("late completion was accepted: %v", err)
	}
	for _, f := range []string{"fixture", "different"} {
		if _, err := px.resolveDirectLink(context.Background(), f, "FixtureUA/1"); !errors.Is(err, errPlaybackBusy) {
			t.Fatalf("no account cooldown: %v", err)
		}
	}
	px.mu.Lock()
	n := len(px.cache)
	px.mu.Unlock()
	if p.calls.Load() != 1 || n != 0 {
		t.Fatal("late response cached or replacement submitted")
	}
}

func TestRiskStopsPlaybackEvenWithCachedLink(t *testing.T) {
	c := pan115.NewCoordinator(0, nil)
	p := &stubProvider{}
	px := NewPlaybackProxy(p, c, time.Minute)
	if _, err := px.resolveDirectLink(context.Background(), "fixture", "FixtureUA/1"); err != nil {
		t.Fatal(err)
	}
	_ = c.Do(context.Background(), pan115.PriorityP1Background, func(context.Context) error { return pan115.ErrRiskControl })
	for _, f := range []string{"fixture", "different"} {
		if _, err := px.resolveDirectLink(context.Background(), f, "FixtureUA/1"); !errors.Is(err, pan115.ErrCircuitOpen) {
			t.Fatal("risk ignored", err)
		}
	}
	if p.calls.Load() != 1 {
		t.Fatal("provider was hit after risk")
	}
}

func TestManagedIngressObservesAndRejectsWithoutProvider(t *testing.T) {
	var reached int
	agent := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { reached++ }))
	defer agent.Close()
	routes := []struct{ path, ua string }{
		{"/f/private-mark/sample.strm?secret=mark", ""},
		{"/emby/private-mark?secret=mark", "PrivateUserAgent/1"},
		{"/ui/private-mark", ""},
	}
	var got []string
	record := func(s string) { got = append(got, s) }
	const a = "nas.test:8097"
	manage, err := NewAgentFiles(agent.URL, a, "http://origin.test", "drive", http.HandlerFunc(func(http.ResponseWriter, *http.Request) { t.Fatal("playback reached") }), record)
	if err != nil {
		t.Fatal(err)
	}
	observe, err := NewAgentIngressObserver(a, record)
	if err != nil {
		t.Fatal(err)
	}
	for _, route := range routes {
		for _, handler := range []http.Handler{manage, observe} {
			for i := 0; i < 20; i++ {
				r := httptest.NewRequest("GET", route.path, nil)
				r.Host = a
				if route.ua != "" {
					r.Header.Set("User-Agent", route.ua)
				}
				w := httptest.NewRecorder()
				handler.ServeHTTP(w, r)
				if w.Code < 400 {
					t.Fatal("unsafe acceptance")
				}
			}
		}
	}
	if reached != 0 || len(got) != 6 {
		t.Fatalf("agent calls=%d, bounded event count=%d", reached, len(got))
	}
	joined := strings.Join(got, "\n")
	for _, s := range []string{"route=file ua=absent stage=blocked_ua", "route=emby ua=present stage=blocked_route", "route=other ua=absent stage=observe_blocked_route", "route=file ua=absent stage=observe_blocked_ua"} {
		if !strings.Contains(joined, s) {
			t.Fatal("classification missing")
		}
	}
	if strings.Contains(joined, "private-mark") || strings.Contains(joined, "PrivateUserAgent") || strings.Contains(joined, "secret=") {
		t.Fatal("log leaked request details")
	}
	r0 := httptest.NewRequest("GET", "/f/private/sample.strm", nil)
	r0.Host = a
	r0.Header.Set("User-Agent", "PrivateUserAgent/1")
	w0 := httptest.NewRecorder()
	observe.ServeHTTP(w0, r0)
	if w0.Code != 503 || reached != 0 || got[len(got)-1] != "agent_ingress route=file ua=present stage=observe_eligible" {
		t.Fatal("observe mode did not establish eligible route without calls")
	}
	// Duplicate UA headers are equally ambiguous; neither Agent nor cloud receives them.
	r := httptest.NewRequest("GET", "/f/fixture/sample.strm", nil)
	r.Host = a
	r.Header["User-Agent"] = []string{"Fixture/1", "Other/1"}
	w := httptest.NewRecorder()
	manage.ServeHTTP(w, r)
	if w.Code != 400 || reached != 0 {
		t.Fatal("duplicate UA allowed")
	}
}

func TestMissingUAOnDirectPlayback(t *testing.T) {
	p := &stubProvider{}
	px := NewPlaybackProxy(p, pan115.NewCoordinator(0, nil), time.Minute)
	if got := reqToProxy(px, context.Background(), "GET", "/proxy/play/fixture", ""); got != 400 || p.calls.Load() != 0 {
		t.Fatal("missing UA passed to configured default")
	}
}

type observedWaitContext struct {
	context.Context
	entered chan struct{}
	once    sync.Once
}

func (c *observedWaitContext) Done() <-chan struct{} {
	c.once.Do(func() { close(c.entered) })
	return c.Context.Done()
}

func TestActualWaitingFollowerCanCancelIndependently(t *testing.T) {
	p := &blockingLink{started: make(chan struct{}), release: make(chan struct{})}
	px := NewPlaybackProxy(p, pan115.NewCoordinator(0, nil), time.Minute)
	result := make(chan error, 1)
	go func() { _, err := px.resolveDirectLink(context.Background(), "fixture", "Fixture/1"); result <- err }()
	<-p.started
	follower, cancel := context.WithCancel(context.Background())
	ctx := &observedWaitContext{Context: follower, entered: make(chan struct{})}
	waiting := make(chan error, 1)
	go func() { _, err := px.resolveDirectLink(ctx, "fixture", "Fixture/1"); waiting <- err }()
	<-ctx.entered
	cancel()
	if err := <-waiting; !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	close(p.release)
	if err := <-result; err != nil || p.calls.Load() != 1 {
		t.Fatal("follower cancellation interrupted leader or duplicated call")
	}
}

func TestRedirectRateHostTableIsBoundedWithoutEvictingActiveBudget(t *testing.T) {
	px := NewPlaybackProxy(&stubProvider{}, pan115.NewCoordinator(0, nil), time.Minute)
	address := func(i int) string { return fmt.Sprintf("192.0.%d.%d:40000", i/256, i%256) }
	for i := 0; i < redirectRateLimitMax; i++ {
		if !px.allowRedirectRate(address(0)) {
			t.Fatal("initial host unexpectedly constrained")
		}
	}
	if px.allowRedirectRate(address(0)) {
		t.Fatal("host rate not enforced")
	}
	for i := 1; i < redirectRateHosts; i++ {
		if !px.allowRedirectRate(address(i)) {
			t.Fatal("host map prematurely full")
		}
	}
	for i := redirectRateHosts; i < redirectRateHosts+20; i++ {
		if px.allowRedirectRate(address(i)) {
			t.Fatal("new host bypassed bounded table")
		}
	}
	if len(px.rateHits) != redirectRateHosts || px.allowRedirectRate(address(0)) {
		t.Fatal("active budget evicted")
	}
	px.rateMu.Lock()
	px.rateHits["192.0.0.1"] = []time.Time{time.Now().Add(-2 * redirectRateLimitWindow)}
	px.rateMu.Unlock()
	if !px.allowRedirectRate(address(redirectRateHosts)) || len(px.rateHits) != redirectRateHosts {
		t.Fatal("expired host was not reclaimed")
	}
}
