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

func TestV6WashWorkspaceEndToEnd(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatalf("OpenDualStore: %v", err)
	}
	defer ds.Close(ctx)

	now := time.Now().UTC().Format(time.RFC3339)
	if err := ds.Core.Write(ctx, func(wctx context.Context, tx *sql.Tx) error {
		if _, err := tx.ExecContext(wctx, `
			INSERT INTO media_work (id, media_type, primary_tmdb_id, title, original_title, updated_at)
			VALUES ('tv:7007', 'tv', 7007, '凡人修仙传', 'A Record of a Mortal''s Journey to Immortality', ?)
		`, now); err != nil {
			return err
		}
		if _, err := tx.ExecContext(wctx, `
			INSERT INTO media_episode (id, work_id, season_number, episode_number, air_date, title)
			VALUES
				('tv:7007:S01E01', 'tv:7007', 1, 1, '2020-07-25', '第 1 集'),
				('tv:7007:S01E02', 'tv:7007', 1, 2, '2020-07-25', '第 2 集'),
				('tv:7007:S01E03', 'tv:7007', 1, 3, '2020-08-01', '第 3 集')
		`); err != nil {
			return err
		}
		_, err := tx.ExecContext(wctx, `
			INSERT INTO media_asset (
				id, work_id, episode_id, remote_id, remote_path, strm_path, file_size_bytes,
				resolution, hdr_format, bit_depth, status, created_at, updated_at
			) VALUES
				('ast_7007_e1', 'tv:7007', 'tv:7007:S01E01', 'fid_7007_e1', '/Media/凡人/S01E01.1080p.mkv', '/strm/凡人/S01E01.strm', 1500000000, '1080p', '', 8, 'active', ?, ?),
				('ast_7007_e2', 'tv:7007', 'tv:7007:S01E02', 'fid_7007_e2', '/Media/凡人/S01E02.1080p.mkv', '/strm/凡人/S01E02.strm', 1600000000, '1080p', '', 8, 'active', ?, ?)
		`, now, now, now, now)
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
			) VALUES
				('res_7007_e1', 'tv:7007', '凡人修仙传', '', '凡人修仙传 S01E01 2160p HDR10 HEVC', 'code115://sw_7007_e1', '1234', 'pan115_share', 'pansou', 'tg:fanren', 1, 0, 'matched', 'S01E01', 'available', ?, ?, ?, ?),
				('res_7007_e2', 'tv:7007', '凡人修仙传', '', '凡人修仙传 S01E02 4K HDR10 HEVC', 'code115://sw_7007_e2', '5678', 'pan115_share', 'pansou', 'tg:fanren', 1, 0, 'matched', 'S01E02', 'available', ?, ?, ?, ?)
		`, now, now, now, now, now, now, now, now)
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
	defer jc.Drain(ctx)

	// Non-shadow mode to test full write lifecycle
	orch := orchestrator.New(ds, jc, nil, sse, orchestrator.Config{ShadowMode: false})
	srv := NewServer(lm, sse, coord, "", "7.0.0-test")
	srv.AttachStore(ds)
	srv.AttachOrchestrator(orch)
	srv.AttachLogBuffer(logs)
	h := srv.Handler()

	// Login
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

	wsReq := map[string]any{
		"kind":   "tv",
		"tmdbId": 7007,
		"scope":  "season",
		"season": 1,
		"goal":   "4k_hdr10_hevc",
		"mode":   "recommended",
	}

	// 1. POST /api/v1/wash/catalog-sources
	rec := doReq(http.MethodPost, "/api/v1/wash/catalog-sources", wsReq)
	if rec.Code != http.StatusOK {
		t.Fatalf("catalog-sources = %d, body = %s", rec.Code, rec.Body.String())
	}
	var catResp struct {
		Items   []washCatalogSource `json:"items"`
		Limited bool                `json:"limited"`
	}
	_ = json.Unmarshal(rec.Body.Bytes(), &catResp)
	if len(catResp.Items) != 2 || catResp.Items[0].CanCheck || catResp.Items[0].DisabledReason == nil || *catResp.Items[0].DisabledReason != "execution_disabled" || len(catResp.Items[0].ID) != 64 {
		t.Fatalf("unexpected catalog-sources: %+v", catResp)
	}

	// 2. POST /api/v1/wash/source-manifest (verify only source 0 -> S01E01 becomes verified; S01E02 stays declared)
	var e1SourceID string
	for _, it := range catResp.Items {
		if strings.Contains(it.Name, "S01E01") {
			e1SourceID = it.ID
		}
	}
	if e1SourceID == "" {
		t.Fatalf("missing S01E01 catalog source")
	}
	// P0-08: real 115 manifest listing and replacement are not yet wired, so
	// source-manifest, batch create, and decision submit must return 409 Conflict
	// even outside shadow mode rather than fabricating verified/completed records.
	rec = doReq(http.MethodPost, "/api/v1/wash/source-manifest", map[string]any{
		"workspace":   wsReq,
		"sourceId":    e1SourceID,
		"operationId": "op_manifest_001",
		"confirm":     true,
	})
	if rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 on paused source-manifest (P0-08), got %d body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodPost, "/api/v1/wash/batches", map[string]any{
		"previewId":   strings.Repeat("p", 32),
		"intentHash":  strings.Repeat("0", 64),
		"operationId": "op_submit_batch_01",
		"confirm":     true,
	})
	if rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 on paused wash batch create (P0-08), got %d body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodPost, "/api/v1/wash/batches/wbat_any/decisions/wm_any", map[string]any{
		"operationId":  "op_decide_accept_01",
		"decisionHash": strings.Repeat("0", 64),
		"choice":       "accept",
		"confirm":      true,
	})
	if rec.Code != http.StatusConflict {
		t.Fatalf("expected 409 on paused wash decision submit (P0-08), got %d body = %s", rec.Code, rec.Body.String())
	}
	if !washExecutionEnabled {
		rec = doReq(http.MethodPost, "/api/v1/wash/workspace", wsReq)
		var paused washWorkspace
		if rec.Code != 200 || json.Unmarshal(rec.Body.Bytes(), &paused) != nil || paused.WritesEnabled || paused.CanExecute {
			t.Fatal("paused workspace advertises writes")
		}
		rec = doReq(http.MethodPost, "/api/v1/wash/preview", map[string]any{"workspace": wsReq, "expectedPlanHash": paused.PlanHash, "maxAdditionalBytes": 1000000000000, "deadlineHours": 24})
		var preview washPreview
		if rec.Code != 200 || json.Unmarshal(rec.Body.Bytes(), &preview) != nil || preview.CanConfirm {
			t.Fatalf("paused preview: %s", rec.Body.String())
		}
		return
	}

	// 3. POST /api/v1/wash/workspace
	rec = doReq(http.MethodPost, "/api/v1/wash/workspace", wsReq)
	if rec.Code != http.StatusOK {
		t.Fatalf("workspace = %d, body = %s", rec.Code, rec.Body.String())
	}
	var ws washWorkspace
	_ = json.Unmarshal(rec.Body.Bytes(), &ws)
	if ws.Inventory.Present != 2 || len(ws.Plan.EpisodeKeys) != 2 || len(ws.PlanHash) != 64 || ws.Plan.UnavailableReason != nil {
		t.Fatalf("unexpected workspace: %+v", ws)
	}

	// 4. POST /api/v1/wash/preview (stale hash -> 409; valid -> 200)
	staleRec := doReq(http.MethodPost, "/api/v1/wash/preview", map[string]any{
		"workspace":          wsReq,
		"expectedPlanHash":   strings.Repeat("0", 64),
		"maxAdditionalBytes": ws.Plan.AdditionalBytes,
		"deadlineHours":      24,
	})
	if staleRec.Code != http.StatusConflict {
		t.Fatalf("expected 409 on stale planHash, got %d", staleRec.Code)
	}
	rec = doReq(http.MethodPost, "/api/v1/wash/preview", map[string]any{
		"workspace":          wsReq,
		"expectedPlanHash":   ws.PlanHash,
		"maxAdditionalBytes": ws.Plan.AdditionalBytes,
		"deadlineHours":      24,
	})
	if rec.Code != http.StatusOK {
		t.Fatalf("preview = %d, body = %s", rec.Code, rec.Body.String())
	}
	var prev washPreview
	_ = json.Unmarshal(rec.Body.Bytes(), &prev)
	if !prev.CanConfirm || len(prev.PreviewID) < 32 || len(prev.IntentHash) != 64 {
		t.Fatalf("unexpected preview: %+v", prev)
	}

	// 5. POST /api/v1/wash/batches (submit + idempotent replay + operation lookup + detail + list)
	submitBody := map[string]any{
		"previewId":   prev.PreviewID,
		"intentHash":  prev.IntentHash,
		"operationId": "op_submit_batch_01",
		"confirm":     true,
	}
	rec = doReq(http.MethodPost, "/api/v1/wash/batches", submitBody)
	if rec.Code != http.StatusOK {
		t.Fatalf("submit batch = %d, body = %s", rec.Code, rec.Body.String())
	}
	var batch washBatchReceipt
	_ = json.Unmarshal(rec.Body.Bytes(), &batch)
	// S01E01 was verified -> completed; S01E02 was declared -> review with decisionId
	if batch.Counts.Total != 2 || batch.Counts.Completed != 1 || batch.Counts.Review != 1 || !batch.CanCancel {
		t.Fatalf("unexpected batch counts/state: %+v", batch)
	}

	// Idempotent replay returns exact same batch ID
	replayRec := doReq(http.MethodPost, "/api/v1/wash/batches", submitBody)
	if replayRec.Code != http.StatusOK || !strings.Contains(replayRec.Body.String(), batch.ID) {
		t.Fatalf("idempotent replay failed: %d %s", replayRec.Code, replayRec.Body.String())
	}

	// GET /api/v1/wash/batches/operations/{operation_id}
	rec = doReq(http.MethodGet, "/api/v1/wash/batches/operations/op_submit_batch_01", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), batch.ID) {
		t.Fatalf("batch operation lookup = %d, body = %s", rec.Code, rec.Body.String())
	}

	// GET /api/v1/wash/batches & GET /api/v1/wash/batches/{key}
	rec = doReq(http.MethodGet, "/api/v1/wash/batches?kind=tv&tmdbId=7007", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), batch.ID) {
		t.Fatalf("batches list = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/wash/batches/"+batch.ID, nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), batch.ID) {
		t.Fatalf("batch detail = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 6. Decisions: GET /decisions/{member}, POST /decisions/{member}, GET /decisions/{member}/operations/{op}
	var reviewMemberID string
	for _, m := range batch.Members {
		if m.State == "review" && m.DecisionID != nil {
			reviewMemberID = strings.TrimPrefix(*m.DecisionID, "wash:")
		}
	}
	if reviewMemberID == "" {
		t.Fatalf("expected review member with decisionId")
	}
	rec = doReq(http.MethodGet, "/api/v1/wash/batches/"+batch.ID+"/decisions/"+reviewMemberID, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("get decision = %d, body = %s", rec.Code, rec.Body.String())
	}
	var dec washDecision
	_ = json.Unmarshal(rec.Body.Bytes(), &dec)
	if dec.State != "review" || !dec.CanAccept || !dec.CanKeep || len(dec.DecisionHash) != 64 {
		t.Fatalf("unexpected decision: %+v", dec)
	}

	rec = doReq(http.MethodPost, "/api/v1/wash/batches/"+batch.ID+"/decisions/"+reviewMemberID, map[string]any{
		"operationId":  "op_decide_accept_01",
		"decisionHash": dec.DecisionHash,
		"choice":       "accept",
		"confirm":      true,
	})
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"choice":"accept"`) || !strings.Contains(rec.Body.String(), `"completed":2`) {
		t.Fatalf("submit decision = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/wash/batches/"+batch.ID+"/decisions/"+reviewMemberID+"/operations/op_decide_accept_01", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"operationId":"op_decide_accept_01"`) {
		t.Fatalf("decision op receipt = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 7. Cancel on completed batch -> nothing_to_stop receipt
	rec = doReq(http.MethodPost, "/api/v1/wash/batches/"+batch.ID+"/cancel", map[string]any{
		"operationId": "op_cancel_batch_01",
		"confirm":     true,
	})
	if rec.Code != http.StatusOK {
		t.Fatalf("cancel batch = %d, body = %s", rec.Code, rec.Body.String())
	}
	rec = doReq(http.MethodGet, "/api/v1/wash/batches/"+batch.ID+"/cancel-operations/op_cancel_batch_01", nil)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"outcome":"nothing_to_stop"`) {
		t.Fatalf("cancel op receipt = %d, body = %s", rec.Code, rec.Body.String())
	}

	// 8. Undo Preview & Undo Execution
	rec = doReq(http.MethodPost, "/api/v1/wash/batches/"+batch.ID+"/undo-preview", nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("undo-preview = %d, body = %s", rec.Code, rec.Body.String())
	}
	var undoPrev washUndoPreview
	_ = json.Unmarshal(rec.Body.Bytes(), &undoPrev)
	if !undoPrev.CanConfirm || undoPrev.Eligible != 2 || undoPrev.Total != 2 || len(undoPrev.IntentHash) != 64 {
		t.Fatalf("unexpected undo preview: %+v", undoPrev)
	}

	rec = doReq(http.MethodPost, "/api/v1/wash/batches/"+batch.ID+"/undo", map[string]any{
		"previewId":   undoPrev.PreviewID,
		"intentHash":  undoPrev.IntentHash,
		"operationId": "op_undo_batch_01",
		"confirm":     true,
	})
	if rec.Code != http.StatusOK {
		t.Fatalf("undo batch = %d, body = %s", rec.Code, rec.Body.String())
	}
	var undoBatch washBatchReceipt
	_ = json.Unmarshal(rec.Body.Bytes(), &undoBatch)
	if undoBatch.BatchType != "undo" || undoBatch.OriginBatchID == nil || *undoBatch.OriginBatchID != batch.ID || undoBatch.Counts.Completed != 2 {
		t.Fatalf("unexpected undo batch: %+v", undoBatch)
	}

	// Verify old asset ast_7007_e1 was restored to active in core.db
	var restoredStatus string
	if err := ds.Core.ReadDB().QueryRowContext(ctx, `SELECT status FROM media_asset WHERE id = 'ast_7007_e1'`).Scan(&restoredStatus); err != nil || restoredStatus != "active" {
		t.Fatalf("expected ast_7007_e1 restored to active, got %q (err=%v)", restoredStatus, err)
	}
}

func TestV6WashShadowModeGuards(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatalf("OpenDualStore: %v", err)
	}
	defer ds.Close(ctx)

	lm := lifecycle.NewManager()
	sse := NewSSEHub()
	coord := pan115.NewCoordinator(10*time.Millisecond, nil)
	jc := jobcenter.New(jobcenter.Config{})
	jc.Start(1, 1)
	defer jc.Drain(ctx)

	orch := orchestrator.New(ds, jc, nil, sse, orchestrator.Config{ShadowMode: true})
	srv := NewServer(lm, sse, coord, "", "7.0.0-test")
	srv.AttachStore(ds)
	srv.AttachOrchestrator(orch)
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

	for _, path := range []string{
		"/api/v1/wash/source-manifest",
		"/api/v1/wash/batches",
		"/api/v1/wash/batches/wbat_any/cancel",
		"/api/v1/wash/batches/wbat_any/decisions/wm_any",
		"/api/v1/wash/batches/wbat_any/undo",
	} {
		rq := httptest.NewRequest(http.MethodPost, path, bytes.NewReader([]byte(`{}`)))
		rq.AddCookie(cookie)
		rq.Header.Set("X-CSRF-Token", loginResp.CSRFToken)
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, rq)
		if rec.Code != http.StatusConflict {
			t.Fatalf("POST %s in shadow mode = %d, want 409", path, rec.Code)
		}
	}
}
