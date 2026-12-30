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

func TestUpdateDrainKeepsReadsAvailableAndRejectsNewWrites(t *testing.T) {
	t.Setenv("AUTOMEDIA_AUTH_DISABLED", "true")
	lm := lifecycle.NewManager()
	h := NewServer(lm, NewSSEHub(), nil, "", "7.0.1").Handler()
	lm.Register("waiting for jobs", func(context.Context) error {
		for _, test := range []struct {
			method, path string
			want         int
		}{
			{"GET", "/api/v1/system/updates", 200},
			{"GET", "/api/v7/health", 200},
			{"POST", "/api/v1/system/updates/run", 503},
			{"DELETE", "/api/v1/unknown", 503},
		} {
			rec := httptest.NewRecorder()
			h.ServeHTTP(rec, httptest.NewRequest(test.method, test.path, nil))
			if rec.Code != test.want {
				t.Errorf("%s %s: got %d, want %d", test.method, test.path, rec.Code, test.want)
			}
		}
		return nil
	})
	if err := lm.Drain(context.Background()); err != nil {
		t.Fatal(err)
	}
}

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

	// NAS manages the entire image. Never fabricate a registry check or receipt.
	const base = "/api/v1/system/updates"
	rec = doReq(http.MethodGet, base, nil)
	var status map[string]any
	if rec.Code != http.StatusOK || json.Unmarshal(rec.Body.Bytes(), &status) != nil ||
		status["updateMode"] != "nas" || status["suiteVersion"] != "v7.0.0-alpha.3" || status["available"] != true {
		t.Fatalf("unexpected update capabilities: %s", rec.Body.String())
	}
	for _, field := range []string{"checkedAt", "latestVersion", "targetVersion", "run", "automatic", "suiteAutomatic"} {
		if _, ok := status[field]; ok {
			t.Errorf("unexpected %s", field)
		}
	}
	for _, tc := range []struct{ method, path string }{
		{"PUT", "/policy"}, {"POST", "/run"}, {"POST", "/requests/old/cancel"}, {"GET", "/requests/old/diagnostics"},
	} {
		rec = doReq(tc.method, base+tc.path, nil)
		if rec.Code != http.StatusConflict || !strings.Contains(rec.Body.String(), nasUpdateReason) {
			t.Fatalf("%s returned %d: %s", tc.path, rec.Code, rec.Body.String())
		}
	}
	rec = doReq(http.MethodPost, base+"/requests/old/resolve", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"state":"unconfirmed"`) {
		t.Fatalf("unexpected legacy receipt: %s", rec.Body.String())
	}
}
