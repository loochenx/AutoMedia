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
		{"captcha-html", 200, "text/html", "", "<html>captcha required</html>", ErrRiskControl},
		{"challenge-header", 200, "text/html", "challenge", "<html>browser challenge</html>", ErrRiskControl},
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
