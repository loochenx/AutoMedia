package api

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"automedia/internal/adapter/pan115"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/runtime/lifecycle"
	"automedia/internal/runtime/logbuf"
	"automedia/internal/runtime/orchestrator"
	"automedia/internal/storage/db"
)

func TestV6AssetRootsRegisterScanLibraryAndPoster(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatalf("OpenDualStore: %v", err)
	}
	defer ds.Close(ctx)

	// Prepare a real temporary local media directory with 1 present STRM, 1 missing STRM, and 1 poster.jpg
	mediaRoot := t.TempDir()
	showDir := filepath.Join(mediaRoot, "凡人修仙传 {tmdb-106557}", "Season 01")
	if err := os.MkdirAll(showDir, 0o755); err != nil {
		t.Fatalf("mkdir showDir: %v", err)
	}
	presentSTRM := filepath.Join(showDir, "S01E01.strm")
	missingSTRM := filepath.Join(showDir, "S01E02.strm")
	if err := os.WriteFile(presentSTRM, []byte("/redirect?fid=1"), 0o644); err != nil {
		t.Fatalf("write strm: %v", err)
	}
	posterBytes := []byte{0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10}
	if err := os.WriteFile(filepath.Join(filepath.Dir(showDir), "poster.jpg"), posterBytes, 0o644); err != nil {
		t.Fatalf("write poster: %v", err)
	}

	now := time.Now().UTC().Format(time.RFC3339)
	if err := ds.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		if _, err := tx.ExecContext(wctx, `
			INSERT INTO app_config (section, key, value_json, updated_at)
			VALUES ('runtime_settings', 'v7', ?, ?)
		`, `{"localMediaRoot":`+mustJSONString(mediaRoot)+`}`, now); err != nil {
			return err
		}
		if _, err := tx.ExecContext(wctx, `
			INSERT INTO media_work (id, media_type, primary_tmdb_id, title, original_title, year, updated_at)
			VALUES ('tv:106557', 'tv', 106557, '凡人修仙传', 'Fanren', 2020, ?)
		`, now); err != nil {
			return err
		}
		if _, err := tx.ExecContext(wctx, `
			INSERT INTO media_episode (id, work_id, season_number, episode_number, air_date, title)
			VALUES ('tv:106557:S01E01', 'tv:106557', 1, 1, '2020-07-25', '第 1 集'),
			       ('tv:106557:S01E02', 'tv:106557', 1, 2, '2020-07-25', '第 2 集'),
			       ('tv:106557:S01E03', 'tv:106557', 1, 3, '2020-08-01', '第 3 集')
		`); err != nil {
			return err
		}
		if _, err := tx.ExecContext(wctx, `
			INSERT INTO subscription (id, work_id, season_number, status, quality_policy_json, source_pref_json, created_at, updated_at)
			VALUES ('sub_fanren', 'tv:106557', 1, 'active', '{}', '{}', ?, ?)
		`, now, now); err != nil {
			return err
		}
		_, err := tx.ExecContext(wctx, `
			INSERT INTO media_asset (
				id, work_id, episode_id, remote_id, remote_path, strm_path, file_size_bytes,
				resolution, hdr_format, bit_depth, status, created_at, updated_at
			) VALUES
				('ast_e1', 'tv:106557', 'tv:106557:S01E01', 'fid_e1', '/Media/凡人/S01E01.mkv', ?, 2147483648, '2160p', 'DV', 10, 'active', ?, ?),
				('ast_e2', 'tv:106557', 'tv:106557:S01E02', 'fid_e2', '/Media/凡人/S01E02.mkv', ?, 1073741824, '1080p', '', 8, 'active', ?, ?)
		`, presentSTRM, now, now, missingSTRM, now, now)
		return err
	}); err != nil {
		t.Fatalf("seed core: %v", err)
	}

	lm := lifecycle.NewManager()
	sse := NewSSEHub()
	logs := logbuf.New(100)
	coord := pan115.NewCoordinator(10*time.Millisecond, nil)
	jc := jobcenter.New(jobcenter.Config{})
	jc.Start(1, 1)
	defer jc.Drain(ctx)

	orch := orchestrator.New(ds, jc, nil, sse, orchestrator.Config{ShadowMode: false})
	srv := NewServer(lm, sse, coord, "", "7.0.0-test")
	attachTestConfig(t, srv, ds)
	srv.AttachStore(ds)
	srv.AttachOrchestrator(orch)
	srv.AttachLogBuffer(logs)
	h := srv.Handler()

	loginBody, _ := json.Marshal(map[string]any{"username": "automedia", "password": "automedia"})
	req := httptest.NewRequest(http.MethodPost, "/api/v1/auth/login", bytes.NewReader(loginBody))
	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	var loginResp struct {
		CSRFToken string `json:"csrfToken"`
	}
	_ = json.Unmarshal(rr.Body.Bytes(), &loginResp)
	cookie := rr.Result().Cookies()[0]

	doReq := func(method, path string, body any) *httptest.ResponseRecorder {
		var rdr *bytes.Reader
		if body != nil {
			b, _ := json.Marshal(body)
			rdr = bytes.NewReader(b)
		} else {
			rdr = bytes.NewReader(nil)
		}
		rq := httptest.NewRequest(method, path, rdr)
		rq.AddCookie(cookie)
		if method != http.MethodGet {
			rq.Header.Set("X-CSRF-Token", loginResp.CSRFToken)
		}
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, rq)
		return rec
	}

	// 1. Register validation: wrong path -> 409, mountConfirmed=false -> 400, valid -> 202
	if rec := doReq(http.MethodPost, "/api/v1/assets/register", map[string]any{
		"configuredPath": "/wrong/path",
		"mountConfirmed": true,
	}); rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 on mismatched configuredPath, got %d", rec.Code)
	}
	if rec := doReq(http.MethodPost, "/api/v1/assets/register", map[string]any{
		"configuredPath": mediaRoot,
		"mountConfirmed": false,
	}); rec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 on mountConfirmed=false, got %d", rec.Code)
	}

	rec := doReq(http.MethodPost, "/api/v1/assets/register", map[string]any{
		"configuredPath": mediaRoot,
		"mountConfirmed": true,
	})
	if rec.Code != http.StatusAccepted {
		t.Fatalf("register = %d, body = %s", rec.Code, rec.Body.String())
	}
	var regResp struct {
		JobID  string `json:"jobId"`
		RootID string `json:"rootId"`
		ScanID string `json:"scanId"`
	}
	_ = json.Unmarshal(rec.Body.Bytes(), &regResp)
	if regResp.RootID == "" || regResp.ScanID == "" {
		t.Fatalf("unexpected register response: %+v", regResp)
	}

	// 2. GET /api/v1/assets/roots & /roots/{root_id} & /scans & /scans/{scan_id}/issues
	rec = doReq(http.MethodGet, "/api/v1/assets/roots", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), regResp.RootID) {
		t.Fatalf("roots list = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/assets/roots/"+regResp.RootID, nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"issueCount":1`) {
		t.Fatalf("root detail should detect 1 missing STRM: %d body=%s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/assets/scans/"+regResp.ScanID+"/issues", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "missing_on_disk") || !strings.Contains(rec.Body.String(), "S01E02.strm") {
		t.Fatalf("scan issues = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 3. POST /api/v1/assets/roots/{id}/scan triggers a fresh scan
	rec = doReq(http.MethodPost, "/api/v1/assets/roots/"+regResp.RootID+"/scan", nil)
	if rec.Code != http.StatusAccepted || !strings.Contains(rec.Body.String(), `"scanId":"scan_`) {
		t.Fatalf("root scan = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 4. Library endpoints: /library, /library/stats, /library/preview, /library/tv/{tmdb}/episodes, /library/{kind}/{tmdb}/files
	rec = doReq(http.MethodGet, "/api/v1/assets/roots/"+regResp.RootID+"/library?kind=tv", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "凡人修仙传") {
		t.Fatalf("root library = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/assets/roots/"+regResp.RootID+"/library/stats", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"tv":1`) || !strings.Contains(rec.Body.String(), `"assets":2`) {
		t.Fatalf("library stats = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/assets/roots/"+regResp.RootID+"/library/preview?query=凡人", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "凡人修仙传") {
		t.Fatalf("library preview = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/assets/roots/"+regResp.RootID+"/library/tv/106557/episodes?season=1", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"total":3`) || !strings.Contains(rec.Body.String(), `"state":"missing"`) {
		t.Fatalf("library tv episodes = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/assets/roots/"+regResp.RootID+"/library/tv/106557/files", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"total":2`) || !strings.Contains(rec.Body.String(), `"resolution":"2160p"`) {
		t.Fatalf("library work files = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 5. Reconciliation preview detects 1 missing episode (S01E03)
	rec = doReq(http.MethodGet, "/api/v1/assets/roots/"+regResp.RootID+"/reconciliation-preview?subscriptionId=sub_fanren", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"missingCount":1`) || !strings.Contains(rec.Body.String(), "tv:106557:S01E03") {
		t.Fatalf("reconciliation-preview = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 6. Video sizes collection + report retrieval
	rec = doReq(http.MethodPost, "/api/v1/assets/roots/"+regResp.RootID+"/video-sizes", map[string]any{})
	if rec.Code != http.StatusAccepted {
		t.Fatalf("video-sizes start = %d, body = %s", rec.Code, rec.Body.String())
	}
	var vszResp struct {
		JobID      string `json:"jobId"`
		Total      int    `json:"total"`
		TotalBytes int64  `json:"totalBytes"`
	}
	_ = json.Unmarshal(rec.Body.Bytes(), &vszResp)
	if vszResp.JobID == "" || vszResp.Total != 2 || vszResp.TotalBytes != 3221225472 {
		t.Fatalf("unexpected video-sizes response: %+v", vszResp)
	}
	rec = doReq(http.MethodGet, "/api/v1/assets/roots/"+regResp.RootID+"/video-sizes/"+vszResp.JobID, nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"totalBytes":3221225472`) {
		t.Fatalf("video-sizes report = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 7. Local poster endpoint serves poster.jpg with Cache-Control
	rec = doReq(http.MethodGet, "/api/v1/assets/ast_e1/poster", nil)
	if rec.Code != http.StatusOK || rec.Header().Get("Content-Type") != "image/jpeg" || !bytes.Equal(rec.Body.Bytes(), posterBytes) {
		t.Fatalf("asset poster = %d ct=%s len=%d", rec.Code, rec.Header().Get("Content-Type"), rec.Body.Len())
	}
	if rec := doReq(http.MethodGet, "/api/v1/assets/nonexistent/poster", nil); rec.Code != http.StatusNotFound {
		t.Fatalf("expected 404 for missing poster, got %d", rec.Code)
	}
}

func mustJSONString(s string) string {
	b, _ := json.Marshal(s)
	return string(b)
}
