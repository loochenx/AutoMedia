package api

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"automedia/internal/adapter/pan115"
	"automedia/internal/runtime/lifecycle"
	"automedia/internal/runtime/logbuf"
	"automedia/internal/storage/db"
)

func TestV6JobPrefixLibraryOptionsAndSystemUpdates(t *testing.T) {
	t.Setenv("AUTOMEDIA_AUTH_DISABLED", "true")
	ctx := context.Background()
	store, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatalf("OpenDualStore: %v", err)
	}
	defer store.Close(ctx)

	now := time.Now().UTC().Format(time.RFC3339)
	if err := store.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(wctx, `
			INSERT INTO media_work (id, media_type, primary_tmdb_id, title, original_title, year, poster_path, updated_at)
			VALUES ('tv:124003', 'tv', 124003, '完美世界', '完美世界', 2021, '', ?),
			       ('movie:999', 'movie', 999, '测试电影', 'Test Movie', 2024, '', ?)
		`, now, now)
		return err
	}); err != nil {
		t.Fatalf("seed media_work: %v", err)
	}
	if err := store.Runtime.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(wctx, `
			INSERT INTO job_run (id, lane, job_kind, status, payload_json, created_at, updated_at)
			VALUES ('op_test_preview_1', 'express', 'strm_generate_preview', 'succeeded', '{"summary":"ok"}', ?, ?)
		`, now, now)
		return err
	}); err != nil {
		t.Fatalf("seed job_run: %v", err)
	}

	lm := lifecycle.NewManager()
	sse := NewSSEHub()
	coord := pan115.NewCoordinator(10*time.Millisecond, nil)
	srv := NewServer(lm, sse, coord, "", "7.0.0-alpha.3")
	srv.AttachStore(store)
	srv.AttachLogBuffer(logbuf.New(100))
	h := srv.Handler()

	doReq := func(method, target string, body any) *httptest.ResponseRecorder {
		var buf bytes.Buffer
		if body != nil {
			_ = json.NewEncoder(&buf).Encode(body)
		}
		req := httptest.NewRequest(method, target, &buf)
		if body != nil {
			req.Header.Set("Content-Type", "application/json")
		}
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		return rec
	}

	// 1. GET /api/v1/jobs/job:op_test_preview_1 (with job: prefix)
	rec := doReq(http.MethodGet, "/api/v1/jobs/job:op_test_preview_1", nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("GET /api/v1/jobs/job:op_test_preview_1 status=%d body=%s", rec.Code, rec.Body.String())
	}
	if !strings.Contains(rec.Body.String(), `"id":"op_test_preview_1"`) {
		t.Fatalf("unexpected job detail body: %s", rec.Body.String())
	}

	// 2. GET /api/v1/library/options + libraryId filter
	rec = doReq(http.MethodGet, "/api/v1/library/options", nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("GET /api/v1/library/options status=%d body=%s", rec.Code, rec.Body.String())
	}
	var opts []struct {
		LibraryID   string `json:"libraryId"`
		LibraryName string `json:"libraryName"`
		ItemCount   int    `json:"itemCount"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &opts); err != nil || len(opts) != 2 {
		t.Fatalf("expected 2 library options, got len=%d err=%v body=%s", len(opts), err, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/library?libraryId=movie", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"movie:999"`) || strings.Contains(rec.Body.String(), `"tv:124003"`) {
		t.Fatalf("libraryId filter failed: status=%d body=%s", rec.Code, rec.Body.String())
	}

	// 3. System updates GET / check / policy / resolve / diagnostics
	rec = doReq(http.MethodGet, "/api/v1/system/updates", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"available":true`) || !strings.Contains(rec.Body.String(), `"components":[`) {
		t.Fatalf("GET /api/v1/system/updates failed: status=%d body=%s", rec.Code, rec.Body.String())
	}

	rec = doReq(http.MethodPost, "/api/v1/system/updates/check", nil)
	if rec.Code != http.StatusAccepted {
		t.Fatalf("POST /api/v1/system/updates/check status=%d body=%s", rec.Code, rec.Body.String())
	}
	var accepted struct {
		RequestID string `json:"requestId"`
	}
	_ = json.Unmarshal(rec.Body.Bytes(), &accepted)
	if accepted.RequestID == "" {
		t.Fatalf("missing requestId in check response: %s", rec.Body.String())
	}

	rec = doReq(http.MethodPost, "/api/v1/system/updates/requests/"+accepted.RequestID+"/resolve", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"state":"confirmed"`) {
		t.Fatalf("resolve failed: status=%d body=%s", rec.Code, rec.Body.String())
	}

	rec = doReq(http.MethodPut, "/api/v1/system/updates/policy", map[string]any{"target": "suite", "automatic": true})
	if rec.Code != http.StatusAccepted {
		t.Fatalf("PUT policy status=%d body=%s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/system/updates", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"suiteAutomatic":true`) {
		t.Fatalf("policy did not persist: status=%d body=%s", rec.Code, rec.Body.String())
	}
}
