package pan115

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"

	"automedia/internal/adapter/storage"
)

func TestOfflineSubmissionRequiresPermitAndUnknownReceiptIsHeld(t *testing.T) {
	var calls atomic.Int32
	mock := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.Method == "POST" {
			w.Write([]byte(`{"state":true}`)) // ambiguous: no task ID
			return
		}
		w.Write([]byte(`{"state":true,"tasks":[{"info_hash":"different","status":1}]}`))
	}))
	defer mock.Close()
	c := NewClient(ClientConfig{OfflineBase: mock.URL}, NewCoordinator(0, nil))
	req := storage.AcquireRequest{Mode: storage.AcquireOfflineDownload, SourceURL: "fixture://offline", TargetDirID: "12"}
	if _, e := c.Acquire(context.Background(), req); !errors.Is(e, ErrSharePreflight) || calls.Load() != 0 {
		t.Fatalf("missing permit request: %v calls=%d", e, calls.Load())
	}
	req.BeforeReceive = func(context.Context) error { return errors.New("revoked") }
	if _, e := c.Acquire(context.Background(), req); !errors.Is(e, ErrSharePreflight) || calls.Load() != 0 {
		t.Fatalf("revoked permit request: %v calls=%d", e, calls.Load())
	}
	req.BeforeReceive = func(context.Context) error { return nil }
	if _, e := c.Acquire(context.Background(), req); !errors.Is(e, ErrReceiveUnknown) || calls.Load() != 1 {
		t.Fatalf("missing receipt incorrectly accepted: %v calls=%d", e, calls.Load())
	}
	if _, done, e := c.PollOffline(context.Background(), "expected"); e == nil || done || calls.Load() != 2 {
		t.Fatalf("absent task reported as processing: %v %v", done, e)
	}
}
