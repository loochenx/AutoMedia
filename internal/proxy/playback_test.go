package proxy

import (
	"context"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/storage"
)

type stubProvider struct {
	calls atomic.Int32
}

func (s *stubProvider) Name() string { return "stub" }
func (s *stubProvider) EnsureDir(context.Context, string) (string, error) { return "", nil }
func (s *stubProvider) ListRecursive(context.Context, string) ([]storage.RemoteFile, error) {
	return nil, nil
}
func (s *stubProvider) MoveAndRename(context.Context, string, string, string) error { return nil }
func (s *stubProvider) DeleteDir(context.Context, string) error                     { return nil }
func (s *stubProvider) DirectLink(_ context.Context, fileID string) (string, error) {
	s.calls.Add(1)
	return "/stream/" + fileID, nil
}

func TestPlaybackProxyCachesDirectLinksWith302(t *testing.T) {
	sp := &stubProvider{}
	coord := pan115.NewCoordinator(0, nil)
	px := NewPlaybackProxy(sp, coord, 5*time.Minute)

	for i := 0; i < 3; i++ {
		req := httptest.NewRequest(http.MethodGet, "/proxy/play/file-123", nil)
		rec := httptest.NewRecorder()
		px.ServeHTTP(rec, req)
		if rec.Code != http.StatusFound {
			t.Fatalf("expected 302, got %d", rec.Code)
		}
		if loc := rec.Header().Get("Location"); loc != "/stream/file-123" {
			t.Fatalf("unexpected Location: %s", loc)
		}
	}
	if sp.calls.Load() != 1 {
		t.Fatalf("expected 1 upstream DirectLink call due to cache, got %d", sp.calls.Load())
	}
}
