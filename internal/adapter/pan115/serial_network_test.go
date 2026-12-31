package pan115

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestRealHTTPAccountGateStopsQueuedCallsOnRisk(t *testing.T) {
	tests := []struct {
		name                      string
		status                    int
		contentType, header, body string
		want                      error
	}{
		{"405", 405, "application/json", "", "", ErrRiskControl},
		{"429", 429, "application/json", "", "", ErrRiskControl},
		{"captcha-json", 200, "application/json", "", `{"state":false,"message":"CAPTCHA required"}`, ErrRiskControl},
		{"captcha-json-secondary", 200, "application/json", "", `{"state":false,"error":0,"message":"CAPTCHA required"}`, ErrRiskControl},
		{"captcha-html", 200, "text/html", "", "<html>captcha required</html>", ErrRiskControl},
		{"captcha-mislabeled-html", 200, "application/json", "", "<html>captcha required</html>", ErrRiskControl},
		{"challenge-header", 200, "text/html", "challenge", "<html>browser challenge</html>", ErrRiskControl},
		{"challenge-header-list", 200, "text/html", "none, challenge", "<html>browser challenge</html>", ErrRiskControl},
		{"challenge-redirect", 302, "text/html", "challenge", "", ErrRiskControl},
		{"challenge-unauthorized", 401, "text/html", "challenge", "", ErrRiskControl},
		{"login-redirect", 302, "text/html", "", "", ErrAuthExpired},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			first := make(chan struct{})
			release := make(chan struct{})
			var calls atomic.Int32
			var notifications atomic.Int32
			var peak atomic.Int32
			var active atomic.Int32
			coord := NewCoordinator(time.Millisecond, func(string) { notifications.Add(1) })
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				n := active.Add(1)
				defer active.Add(-1)
				if n > peak.Load() {
					peak.Store(n)
				}
				if calls.Add(1) == 1 {
					close(first)
					<-release
				}
				if tt.header != "" {
					w.Header().Set("CF-Mitigated", tt.header)
				}
				w.Header().Set("Content-Type", tt.contentType)
				if tt.status == 302 {
					w.Header().Set("Location", "/would-follow")
				}
				w.WriteHeader(tt.status)
				_, _ = w.Write([]byte(tt.body))
			}))
			defer srv.Close()
			client := NewClient(ClientConfig{WebAPIBase: srv.URL, ProAPIBase: srv.URL}, coord)
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			leader := make(chan error, 1)
			go func() { _, err := client.DirectLinkWithUA(ctx, "fixture", "UA/1"); leader <- err }()
			<-first
			var wg sync.WaitGroup
			for i := 0; i < 10; i++ {
				wg.Add(2)
				go func() {
					defer wg.Done()
					_, err := client.DirectLinkWithUA(ctx, "other", "UA/2")
					if !errors.Is(err, ErrCircuitOpen) {
						t.Errorf("queued playback error=%v", err)
					}
				}()
				go func() {
					defer wg.Done()
					_, err := client.EnsureDir(ctx, "/fixture")
					if !errors.Is(err, ErrCircuitOpen) {
						t.Errorf("queued non-playback error=%v", err)
					}
				}()
			}
			cctx, ccancel := context.WithCancel(ctx)
			ccancel()
			if _, err := client.DirectLinkWithUA(cctx, "ignored", "UA/3"); !errors.Is(err, context.Canceled) {
				t.Errorf("canceled request %v", err)
			}
			close(release)
			if err := <-leader; !errors.Is(err, tt.want) {
				t.Fatalf("leader error=%v", err)
			}
			wg.Wait()
			if calls.Load() != 1 || notifications.Load() != 1 || peak.Load() != 1 || !coord.State().Open {
				t.Fatalf("protection failed: %d calls, %d events, %d parallel", calls.Load(), notifications.Load(), peak.Load())
			}
		})
	}
}

func TestAccountNetworkSerialPacingAndCancellation(t *testing.T) {
	const spacing = 10 * time.Millisecond
	coord := NewCoordinator(spacing, nil)
	var mu sync.Mutex
	var times []time.Time
	var active atomic.Int32
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	var wg sync.WaitGroup
	for i := 0; i < 12; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if err := coord.DoNetwork(ctx, func(context.Context) error {
				if active.Add(1) != 1 {
					t.Error("account network concurrency > 1")
				}
				defer active.Add(-1)
				mu.Lock()
				times = append(times, time.Now())
				mu.Unlock()
				time.Sleep(time.Millisecond)
				return nil
			}); err != nil {
				t.Error(err)
			}
		}()
	}
	wg.Wait()
	if len(times) != 12 {
		t.Fatalf("missing calls=%d", len(times))
	}
	for i := 1; i < len(times); i++ {
		if times[i].Sub(times[i-1]) < spacing-time.Millisecond {
			t.Fatalf("pacing broken")
		}
	}
}

func TestEveryAuthenticatedJSONRedirectStopsBeforeFollowingLocation(t *testing.T) {
	tests := []struct {
		name      string
		status    int
		challenge bool
		location  string
		want      error
	}{
		{"301", 301, false, "/unexpected-location", ErrAuthExpired},
		{"302", 302, false, "/unexpected-location", ErrAuthExpired},
		{"307", 307, false, "/unexpected-location", ErrAuthExpired},
		{"308", 308, false, "/unexpected-location", ErrAuthExpired},
		{"302-challenge", 302, true, "/unexpected-location", ErrRiskControl},
		{"302-malformed", 302, false, "http://%broken.example/path", ErrAuthExpired},
		{"302-malformed-challenge", 302, true, "http://%broken.example/path", ErrRiskControl},
		{"302-missing-location", 302, false, "", ErrAuthExpired},
		{"302-missing-location-challenge", 302, true, "", ErrRiskControl},
		{"401-challenge", 401, true, "/unexpected-location", ErrRiskControl},
		{"429-challenge", 429, true, "/unexpected-location", ErrRiskControl},
	}
	for _, tt := range tests {
		for _, background := range []bool{false, true} {
			mode := "playback"
			if background {
				mode = "directory"
			}
			t.Run(tt.name+"/"+mode, func(t *testing.T) {
				var calls atomic.Int32
				var followed atomic.Int32
				server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if calls.Add(1) > 1 || r.URL.Path == "/unexpected-location" {
						followed.Add(1)
						// The old client silently interpreted this as a successful response.
						_, _ = w.Write([]byte(`{"state":true,"id":"unexpected"}`))
						return
					}
					if tt.challenge {
						w.Header().Set("CF-Mitigated", "challenge")
					}
					if tt.location != "" {
						w.Header().Set("Location", tt.location)
					}
					w.WriteHeader(tt.status)
				}))
				defer server.Close()
				coord := NewCoordinator(time.Millisecond, nil)
				client := NewClient(ClientConfig{WebAPIBase: server.URL, ProAPIBase: server.URL}, coord)
				ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
				defer cancel()
				var err error
				if background {
					_, err = client.EnsureDir(ctx, "/fixture")
				} else {
					_, err = client.DirectLinkWithUA(ctx, "fixture", "Fixture/1")
				}
				if !errors.Is(err, tt.want) || !coord.State().Open {
					t.Fatalf("unclassified response %v", err)
				}
				// A later request of either priority remains locally blocked.
				if _, err = client.EnsureDir(ctx, "/other"); !errors.Is(err, ErrCircuitOpen) {
					t.Fatal("directory not blocked", err)
				}
				if _, err = client.DirectLinkWithUA(ctx, "other", "Fixture/1"); !errors.Is(err, ErrCircuitOpen) {
					t.Fatal("playback not blocked", err)
				}
				if calls.Load() != 1 || followed.Load() != 0 {
					t.Fatalf("redirect followed: calls=%d followed=%d", calls.Load(), followed.Load())
				}
			})
		}
	}
}
