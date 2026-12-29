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
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/runtime/lifecycle"
	"automedia/internal/runtime/logbuf"
	"automedia/internal/runtime/orchestrator"
	"automedia/internal/storage/db"
)

func setupUpgradeRunsTestServer(t *testing.T, shadowMode bool) (*db.DualStore, func(method, path string, body any) *httptest.ResponseRecorder, func()) {
	t.Helper()
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatalf("OpenDualStore: %v", err)
	}

	now := time.Now().UTC().Format(time.RFC3339)
	if err := ds.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		if _, err := tx.ExecContext(wctx, `
			INSERT INTO media_work (id, media_type, primary_tmdb_id, title, original_title, updated_at)
			VALUES ('tv:7007', 'tv', 7007, '凡人修仙传', 'A Record of a Mortal''s Journey', ?)
		`, now); err != nil {
			return err
		}
		if _, err := tx.ExecContext(wctx, `
			INSERT INTO media_episode (id, work_id, season_number, episode_number, air_date, title)
			VALUES ('tv:7007:S01E01', 'tv:7007', 1, 1, '2020-07-25', '第 1 集'),
			       ('tv:7007:S01E02', 'tv:7007', 1, 2, '2020-07-25', '第 2 集')
		`); err != nil {
			return err
		}
		_, err := tx.ExecContext(wctx, `
			INSERT INTO media_asset (
				id, work_id, episode_id, remote_id, remote_path, strm_path, file_size_bytes,
				resolution, hdr_format, bit_depth, provider_meta_json, status, created_at, updated_at
			) VALUES
				('ast_7007_e1', 'tv:7007', 'tv:7007:S01E01', 'fid_e1', '/Media/凡人/S01E01.1080p.mkv', '/strm/凡人/S01E01.strm', 1073741824, '1080p', '', 8, '{"ownership":"system"}', 'active', ?, ?),
				('ast_7007_e2', 'tv:7007', 'tv:7007:S01E02', 'fid_e2', '/Media/凡人/S01E02.1080p.mkv', '/strm/凡人/S01E02.strm', 1073741824, '1080p', '', 8, '{"ownership":"user"}', 'active', ?, ?),
				('cand_7007_e1_4k', 'tv:7007', 'tv:7007:S01E01', 'fid_e1_4k', '/MediaTemp/凡人.S01E01.2160p.DV.HEVC.10bit.Atmos.mkv', '', 4294967296, '2160p', 'DV', 10, '{}', 'unverified', ?, ?),
				('cand_7007_e2_4k', 'tv:7007', 'tv:7007:S01E02', 'fid_e2_4k', '/MediaTemp/凡人.S01E02.2160p.HDR10.HEVC.mkv', '', 4294967296, '2160p', 'HDR10', 10, '{}', 'unverified', ?, ?)
		`, now, now, now, now, now, now, now, now)
		return err
	}); err != nil {
		t.Fatalf("seed core: %v", err)
	}

	if err := ds.Runtime.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(wctx, `
			INSERT INTO discovered_resource (
				id, work_id, work_title, subscription_id, title, share_url, access_code,
				link_type, provider, source_name, matched, blocked, resolve_reason,
				coverage_label, link_state, published_at, checked_at, created_at, updated_at
			) VALUES (
				'res_7007_4k', 'tv:7007', '凡人修仙传', '', '凡人修仙传 S01 全集 2160p DV 10bit HEVC Atmos',
				'code115://sw_fanren_4k', 'a1b2', 'pan115_share', 'pansou', 'tg:fanren4k',
				1, 0, 'matched', 'S01', 'available', ?, ?, ?, ?
			)
		`, now, now, now, now)
		return err
	}); err != nil {
		t.Fatalf("seed runtime: %v", err)
	}

	lm := lifecycle.NewManager()
	sse := NewSSEHub()
	logs := logbuf.New(100)
	coord := pan115.NewCoordinator(10*time.Millisecond, nil)
	jc := jobcenter.New(jobcenter.Config{})
	jc.Start(1, 1)

	orch := orchestrator.New(ds, jc, nil, sse, orchestrator.Config{ShadowMode: shadowMode})
	srv := NewServer(lm, sse, coord, "", "7.0.0-test")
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

	cleanup := func() {
		_ = jc.Drain(ctx)
		_ = ds.Close(ctx)
	}
	return ds, doReq, cleanup
}

func TestV6UpgradeRunsFullExecutionFlow(t *testing.T) {
	ds, doReq, cleanup := setupUpgradeRunsTestServer(t, false)
	defer cleanup()

	// Create manual preview run -> both items should be in "review" with unverified 4K options
	rec := doReq(http.MethodPost, "/api/v1/upgrade-runs", map[string]any{
		"policy":    map[string]any{"kind": "tv", "tmdbId": 7007, "season": 1, "minResolution": 2160},
		"scopeMode": "season",
	})
	if rec.Code != http.StatusOK {
		t.Fatalf("create run = %d, body = %s", rec.Code, rec.Body.String())
	}
	var created struct {
		ID    string `json:"id"`
		State string `json:"state"`
	}
	_ = json.Unmarshal(rec.Body.Bytes(), &created)
	if created.ID == "" || created.State != "preview" {
		t.Fatalf("unexpected created run: %+v", created)
	}

	// Detail should report trackInspectionEnabled=true & acquisitionEnabled=true
	rec = doReq(http.MethodGet, "/api/v1/upgrade-runs/"+created.ID, nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"trackInspectionEnabled":true`) || !strings.Contains(rec.Body.String(), `"cand_7007_e1_4k"`) {
		t.Fatalf("run detail = %d, body = %s", rec.Code, rec.Body.String())
	}

	item1 := "item_ast_7007_e1"
	item2 := "item_ast_7007_e2"

	// 1. GET catalog-candidates
	rec = doReq(http.MethodGet, "/api/v1/upgrade-runs/"+created.ID+"/items/"+item1+"/catalog-candidates", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"resourceId":"res_7007_4k"`) || !strings.Contains(rec.Body.String(), `"dynamic":"DV"`) {
		t.Fatalf("catalog-candidates = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 2. POST acquisition-preview -> 36-char UUID previewId
	rec = doReq(http.MethodPost, "/api/v1/upgrade-runs/"+created.ID+"/items/"+item1+"/acquisition-preview", map[string]any{
		"resourceId": "res_7007_4k",
	})
	if rec.Code != http.StatusOK {
		t.Fatalf("acquisition-preview = %d, body = %s", rec.Code, rec.Body.String())
	}
	var ticket struct {
		PreviewID string `json:"previewId"`
		ExpiresAt string `json:"expiresAt"`
		Name      string `json:"name"`
	}
	_ = json.Unmarshal(rec.Body.Bytes(), &ticket)
	if len(ticket.PreviewID) != 36 || ticket.ExpiresAt == "" || !strings.Contains(ticket.Name, "凡人修仙传") {
		t.Fatalf("unexpected acquisition ticket: %+v", ticket)
	}

	// 3. POST acquisition-confirm (202) + idempotent replay + version conflict
	op1 := newUUIDv4()
	if rec := doReq(http.MethodPost, "/api/v1/upgrade-runs/"+created.ID+"/items/"+item1+"/acquisition-confirm", map[string]any{
		"operationId": op1,
		"version":     99,
		"previewId":   ticket.PreviewID,
		"confirm":     true,
	}); rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 on stale version, got %d", rec.Code)
	}

	rec = doReq(http.MethodPost, "/api/v1/upgrade-runs/"+created.ID+"/items/"+item1+"/acquisition-confirm", map[string]any{
		"operationId": op1,
		"version":     1,
		"previewId":   ticket.PreviewID,
		"confirm":     true,
	})
	if rec.Code != http.StatusAccepted || !strings.Contains(rec.Body.String(), `"state":"authorized"`) {
		t.Fatalf("acquisition-confirm = %d, body = %s", rec.Code, rec.Body.String())
	}
	var acq1 struct {
		ID    string `json:"id"`
		State string `json:"state"`
	}
	_ = json.Unmarshal(rec.Body.Bytes(), &acq1)

	// Idempotent replay with same operationId returns same id
	rec = doReq(http.MethodPost, "/api/v1/upgrade-runs/"+created.ID+"/items/"+item1+"/acquisition-confirm", map[string]any{
		"operationId": op1,
		"version":     1,
		"previewId":   ticket.PreviewID,
		"confirm":     true,
	})
	if rec.Code != http.StatusAccepted || !strings.Contains(rec.Body.String(), acq1.ID) {
		t.Fatalf("idempotent acquisition-confirm = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 4. GET acquisition-operations/{operation_id}
	rec = doReq(http.MethodGet, "/api/v1/upgrade-runs/"+created.ID+"/acquisition-operations/"+op1+"?previewId="+ticket.PreviewID+"&version=1&itemId="+item1, nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), acq1.ID) {
		t.Fatalf("acquisition receipt = %d, body = %s", rec.Code, rec.Body.String())
	}
	if rec := doReq(http.MethodGet, "/api/v1/upgrade-runs/"+created.ID+"/acquisition-operations/"+op1+"?version=99", nil); rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 on mismatched receipt query, got %d", rec.Code)
	}

	// 5. GET acquisition-groups -> 64-hex groupId with count=2
	rec = doReq(http.MethodGet, "/api/v1/upgrade-runs/"+created.ID+"/acquisition-groups", nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("acquisition-groups = %d, body = %s", rec.Code, rec.Body.String())
	}
	var groups []struct {
		ID    string `json:"id"`
		Title string `json:"title"`
		Count int    `json:"count"`
	}
	_ = json.Unmarshal(rec.Body.Bytes(), &groups)
	if len(groups) != 1 || len(groups[0].ID) != 64 || groups[0].Count != 2 {
		t.Fatalf("unexpected groups: %+v", groups)
	}

	// 6. POST acquisition-group-preview
	rec = doReq(http.MethodPost, "/api/v1/upgrade-runs/"+created.ID+"/acquisition-group-preview", map[string]any{
		"groupId": groups[0].ID,
	})
	if rec.Code != http.StatusOK {
		t.Fatalf("acquisition-group-preview = %d, body = %s", rec.Code, rec.Body.String())
	}
	var groupTicket struct {
		PreviewID string `json:"previewId"`
		Items     []struct {
			ItemID string `json:"itemId"`
		} `json:"items"`
	}
	_ = json.Unmarshal(rec.Body.Bytes(), &groupTicket)
	if len(groupTicket.PreviewID) != 36 || len(groupTicket.Items) != 2 {
		t.Fatalf("unexpected group ticket: %+v", groupTicket)
	}

	// 7. POST acquisition-group-confirm (run version is now 2)
	opGroup := newUUIDv4()
	rec = doReq(http.MethodPost, "/api/v1/upgrade-runs/"+created.ID+"/acquisition-group-confirm", map[string]any{
		"operationId": opGroup,
		"version":     2,
		"previewId":   groupTicket.PreviewID,
		"confirm":     true,
	})
	if rec.Code != http.StatusAccepted || !strings.Contains(rec.Body.String(), `"state":"authorized"`) {
		t.Fatalf("acquisition-group-confirm = %d, body = %s", rec.Code, rec.Body.String())
	}

	// Verify acquisition_order rows were created in runtime.db (1 single + 2 group = 3)
	var orderCount int
	if err := ds.Runtime.ReadDB().QueryRow(`SELECT COUNT(*) FROM acquisition_order WHERE trigger_ref_id = ?`, created.ID).Scan(&orderCount); err != nil || orderCount != 3 {
		t.Fatalf("expected 3 acquisition_order rows, got %d (err=%v)", orderCount, err)
	}

	// 8. POST inspect-tracks (run version is now 3) + dedupe + job status check
	rec = doReq(http.MethodPost, "/api/v1/upgrade-runs/"+created.ID+"/items/"+item1+"/inspect-tracks", map[string]any{
		"operationId":     newUUIDv4(),
		"version":         3,
		"candidateFileId": "cand_7007_e1_4k",
	})
	if rec.Code != http.StatusAccepted {
		t.Fatalf("inspect-tracks = %d, body = %s", rec.Code, rec.Body.String())
	}
	var insp1 struct {
		JobID        string `json:"jobId"`
		Deduplicated bool   `json:"deduplicated"`
	}
	_ = json.Unmarshal(rec.Body.Bytes(), &insp1)
	if insp1.JobID == "" || insp1.Deduplicated {
		t.Fatalf("unexpected first inspect-tracks: %+v", insp1)
	}

	// Second call deduplicates
	rec = doReq(http.MethodPost, "/api/v1/upgrade-runs/"+created.ID+"/items/"+item1+"/inspect-tracks", map[string]any{
		"operationId":     newUUIDv4(),
		"version":         3,
		"candidateFileId": "cand_7007_e1_4k",
	})
	if rec.Code != http.StatusAccepted || !strings.Contains(rec.Body.String(), `"deduplicated":true`) {
		t.Fatalf("expected deduplicated=true, got %d body=%s", rec.Code, rec.Body.String())
	}

	// GET /api/v1/jobs/{jobId} returns succeeded
	rec = doReq(http.MethodGet, "/api/v1/jobs/"+insp1.JobID, nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"state":"succeeded"`) {
		t.Fatalf("inspect job detail = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 10. POST confirm: user-owned item2 without confirmOwned=true -> 409
	if rec := doReq(http.MethodPost, "/api/v1/upgrade-runs/"+created.ID+"/confirm", map[string]any{
		"operationId": newUUIDv4(),
		"version":     3,
		"items": []map[string]any{
			{"id": item2, "versionId": "ast_7007_e2", "fileId": "cand_7007_e2_4k", "confirmOwned": false},
		},
	}); rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 when user-owned asset lacks confirmOwned, got %d", rec.Code)
	}

	// Valid confirm for both system item1 and user item2 (with confirmOwned=true)
	confirmOp := newUUIDv4()
	rec = doReq(http.MethodPost, "/api/v1/upgrade-runs/"+created.ID+"/confirm", map[string]any{
		"operationId": confirmOp,
		"version":     3,
		"items": []map[string]any{
			{"id": item1, "versionId": "ast_7007_e1", "fileId": "cand_7007_e1_4k", "confirmOwned": false},
			{"id": item2, "versionId": "ast_7007_e2", "fileId": "cand_7007_e2_4k", "confirmOwned": true},
		},
	})
	if rec.Code != http.StatusAccepted || !strings.Contains(rec.Body.String(), `"version":4`) {
		t.Fatalf("confirm run = %d, body = %s", rec.Code, rec.Body.String())
	}

	// Verify old system asset entered replaced (Recycle Bin) while user asset stayed active, and candidates promoted to active
	var stE1, stE2, stCand1 string
	_ = ds.Core.ReadDB().QueryRow(`SELECT status FROM media_asset WHERE id = 'ast_7007_e1'`).Scan(&stE1)
	_ = ds.Core.ReadDB().QueryRow(`SELECT status FROM media_asset WHERE id = 'ast_7007_e2'`).Scan(&stE2)
	_ = ds.Core.ReadDB().QueryRow(`SELECT status FROM media_asset WHERE id = 'cand_7007_e1_4k'`).Scan(&stCand1)
	if stE1 != "replaced" || stE2 != "active" || stCand1 != "active" {
		t.Fatalf("unexpected asset statuses after confirm: e1=%s e2=%s cand1=%s", stE1, stE2, stCand1)
	}

	// 9. POST cancel on a fresh preview run
	rec = doReq(http.MethodPost, "/api/v1/upgrade-runs", map[string]any{
		"policy":    map[string]any{"kind": "tv", "tmdbId": 7007, "season": 1},
		"scopeMode": "season",
	})
	var run2 struct {
		ID string `json:"id"`
	}
	_ = json.Unmarshal(rec.Body.Bytes(), &run2)

	cancelOp := newUUIDv4()
	rec = doReq(http.MethodPost, "/api/v1/upgrade-runs/"+run2.ID+"/cancel", map[string]any{
		"operationId": cancelOp,
		"version":     1,
	})
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"version":2`) {
		t.Fatalf("cancel run = %d, body = %s", rec.Code, rec.Body.String())
	}
	// Cancel again with different operationId -> 409 (no longer preview)
	if rec := doReq(http.MethodPost, "/api/v1/upgrade-runs/"+run2.ID+"/cancel", map[string]any{
		"operationId": newUUIDv4(),
		"version":     2,
	}); rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 cancelling already-cancelled run, got %d", rec.Code)
	}
}

func TestV6UpgradeRunsShadowModeGuard(t *testing.T) {
	_, doReq, cleanup := setupUpgradeRunsTestServer(t, true)
	defer cleanup()

	rec := doReq(http.MethodPost, "/api/v1/upgrade-runs", map[string]any{
		"policy":    map[string]any{"kind": "tv", "tmdbId": 7007, "season": 1},
		"scopeMode": "season",
	})
	var created struct {
		ID string `json:"id"`
	}
	_ = json.Unmarshal(rec.Body.Bytes(), &created)

	// Preview works, confirm & acquisition-confirm blocked with 409 in shadow mode
	if rec := doReq(http.MethodPost, "/api/v1/upgrade-runs/"+created.ID+"/items/item_ast_7007_e1/acquisition-confirm", map[string]any{
		"operationId": newUUIDv4(),
		"version":     1,
		"previewId":   newUUIDv4(),
		"confirm":     true,
	}); rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 shadow guard for acquisition-confirm, got %d", rec.Code)
	}
	if rec := doReq(http.MethodPost, "/api/v1/upgrade-runs/"+created.ID+"/confirm", map[string]any{
		"operationId": newUUIDv4(),
		"version":     1,
		"items": []map[string]any{
			{"id": "item_ast_7007_e1", "versionId": "ast_7007_e1", "fileId": "cand_7007_e1_4k", "confirmOwned": false},
		},
	}); rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 shadow guard for upgrade confirm, got %d", rec.Code)
	}
}
