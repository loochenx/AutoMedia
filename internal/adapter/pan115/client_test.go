package pan115

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"automedia/internal/adapter/storage"
)

func TestM115EncodeProducesValidBase64(t *testing.T) {
	key, err := GenerateM115Key()
	if err != nil {
		t.Fatalf("GenerateM115Key failed: %v", err)
	}
	encoded, err := EncodeM115([]byte(`{"pickcode":"abc123"}`), key)
	if err != nil {
		t.Fatalf("EncodeM115 failed: %v", err)
	}
	if len(encoded) < 100 {
		t.Fatalf("unexpectedly short encoded payload: %d", len(encoded))
	}
}

func TestClientShareAcquireAndCircuitBreakerOn429(t *testing.T) {
	tripped := false
	coord := NewCoordinator(1*time.Millisecond, func(reason string) {
		tripped = true
	})

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/share/snap":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"state": true,
				"data": map[string]any{
					"list": []map[string]any{{"fid": "998877", "n": "EP01.mkv"}},
				},
			})
		case "/share/receive":
			_ = json.NewEncoder(w).Encode(map[string]any{"state": true})
		case "/files/getid":
			w.WriteHeader(http.StatusTooManyRequests)
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	client := NewClient(ClientConfig{
		Cookie:     "UID=1; CID=2; SEID=3",
		WebAPIBase: srv.URL,
		ProAPIBase: srv.URL,
	}, coord)

	res, err := client.Acquire(context.Background(), storage.AcquireRequest{
		Mode:        storage.AcquireShareReceive,
		SourceURL:   "code115://sw3abc123?password=9999",
		TargetDirID: "cid-temp-1",
	})
	if err != nil {
		t.Fatalf("Acquire share failed: %v", err)
	}
	if !res.Completed || res.ProviderTaskID != "sw3abc123" {
		t.Fatalf("unexpected share acquire result: %+v", res)
	}

	// Trigger HTTP 429 on EnsureDir -> must trip global circuit breaker.
	_, err = client.EnsureDir(context.Background(), "/MediaTemp/_am_job_1")
	if !errors.Is(err, ErrRiskControl) {
		t.Fatalf("expected ErrRiskControl on 429, got %v", err)
	}
	if !tripped || !coord.State().Open {
		t.Fatalf("expected global risk circuit breaker to be open")
	}
}

func TestAmbiguousShareReceivePreservesIntent(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/share/snap":
			w.Write([]byte(`{"state":true,"data":{"list":[{"fid":"123"}]}}`))
		case "/share/receive":
			w.Write([]byte(`{"state":`))
		default:
			w.WriteHeader(404)
		}
	}))
	defer srv.Close()
	client := NewClient(ClientConfig{WebAPIBase: srv.URL}, NewCoordinator(0, nil))
	_, err := client.Acquire(context.Background(), storage.AcquireRequest{Mode: storage.AcquireShareReceive, SourceURL: "code115://sample", TargetDirID: "test"})
	if !errors.Is(err, ErrReceiveUnknown) {
		t.Fatalf("unconfirmed receive was retryable: %v", err)
	}
}
