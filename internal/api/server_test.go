package api

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"automedia/internal/adapter/pan115"
	"automedia/internal/identity"
	"automedia/internal/runtime/lifecycle"
)

func TestHealthAndDryRunAPI(t *testing.T) {
	t.Setenv("AUTOMEDIA_AUTH_DISABLED", "true") // exercise payload semantics in a fixture; normal-mode route guards are tested separately
	lm := lifecycle.NewManager()
	sse := NewSSEHub()
	coord := pan115.NewCoordinator(0, nil)
	srv := NewServer(lm, sse, coord, "", "7.0.0-alpha.1")

	// Public probe provides only status and version.
	req := httptest.NewRequest(http.MethodGet, "/api/v7/health", nil)
	rec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("health status=%d", rec.Code)
	}
	var h HealthResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &h); err != nil || h.Status != "ok" || h.Version != "7.0.0-alpha.1" {
		t.Fatalf("unexpected health body: %s", rec.Body.String())
	}

	// Dry-Run preview endpoint
	payload, _ := json.Marshal(DryRunRequest{
		Work:           identity.WorkContext{WorkID: "tv:1", PrimaryTMDBID: 1, Title: "繁花"},
		SourceOrigin:   "pansou",
		Filenames:      []string{"繁花 S01E01 4K.mkv", "繁花 S01E02 4K.mkv"},
		WantedEpisodes: []string{"tv:1:S01E01"},
	})
	dryReq := httptest.NewRequest(http.MethodPost, "/api/v7/diagnostics/dry-run", bytes.NewReader(payload))
	dryRec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(dryRec, dryReq)
	if dryRec.Code != http.StatusOK {
		t.Fatalf("dry-run status=%d body=%s", dryRec.Code, dryRec.Body.String())
	}
	var out DryRunResponse
	if err := json.Unmarshal(dryRec.Body.Bytes(), &out); err != nil || len(out.Actions) != 2 {
		t.Fatalf("unexpected dry-run response: %s", dryRec.Body.String())
	}
	if !out.Actions[0].WillMove || out.Actions[1].WillMove {
		t.Fatalf("expected selective move on E01 only: %+v", out.Actions)
	}
}
