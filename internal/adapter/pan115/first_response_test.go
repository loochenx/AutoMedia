package pan115

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

type fixtureTransport func(*http.Request) (*http.Response, error)

func (f fixtureTransport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

type fixtureBody struct{ closed, reads atomic.Int32 }

func (b *fixtureBody) Read([]byte) (int, error) { b.reads.Add(1); return 0, io.EOF }
func (b *fixtureBody) Close() error             { b.closed.Add(1); return nil }

func TestFirstResponsePreservesOriginalTransportHeadersAndClosesBody(t *testing.T) {
	const location = "http://%malformed.example/private-mark"
	body := &fixtureBody{}
	response := &http.Response{
		StatusCode: 302, Header: http.Header{"Location": {location}, "Cf-Mitigated": {"challenge"}},
		ContentLength: -1, Body: body,
	}
	var calls atomic.Int32
	original := &http.Client{
		Timeout: time.Second,
		Transport: fixtureTransport(func(r *http.Request) (*http.Response, error) {
			calls.Add(1)
			if _, ok := r.Context().Deadline(); !ok {
				t.Error("client timeout deadline was lost")
			}
			return response, nil
		}),
	}
	coord := NewCoordinator(0, nil)
	c := NewClient(ClientConfig{WebAPIBase: "https://fixture.invalid", HTTPClient: original}, coord)
	_, err := c.EnsureDir(context.Background(), "/fixture")
	if !errors.Is(err, ErrRiskControl) || !coord.State().Open {
		t.Fatal("challenge was hidden", err)
	}
	if calls.Load() != 1 || body.closed.Load() != 1 || body.reads.Load() != 0 {
		t.Fatal("response handling retried, leaked, or eagerly read")
	}
	if response.Header.Get("Location") != location || response.Header.Get("CF-Mitigated") != "challenge" || original.CheckRedirect != nil {
		t.Fatal("original response or configured HTTP client mutated")
	}
	if strings.Contains(err.Error(), "private-mark") || strings.Contains(coord.State().Reason, "private-mark") {
		t.Fatal("private Location leaked")
	}
}

func TestFirstResponsePreservesTLSAndCancellation(t *testing.T) {
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"state":true,"id":"synthetic"}`))
	}))
	defer srv.Close()
	hc := srv.Client()
	hc.Timeout = time.Second
	c := NewClient(ClientConfig{WebAPIBase: srv.URL, HTTPClient: hc}, NewCoordinator(0, nil))
	id, err := c.EnsureDir(context.Background(), "/fixture")
	if err != nil || id != "synthetic" {
		t.Fatal("configured TLS no longer accepted", err)
	}

	var canceledCalls atomic.Int32
	original := &http.Client{Timeout: 25 * time.Millisecond, Transport: fixtureTransport(func(r *http.Request) (*http.Response, error) {
		canceledCalls.Add(1)
		<-r.Context().Done()
		return nil, r.Context().Err()
	})}
	c = NewClient(ClientConfig{ProAPIBase: "http://fixture.invalid", HTTPClient: original}, NewCoordinator(0, nil))
	_, err = c.DirectLinkWithUA(context.Background(), "fixture", "Fixture/1")
	if !errors.Is(err, context.DeadlineExceeded) || canceledCalls.Load() != 1 || strings.Contains(err.Error(), "fixture.invalid") {
		t.Fatal("configured timeout lost or disclosed URL", err)
	}
}
