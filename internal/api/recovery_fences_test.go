package api

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"automedia/internal/adapter/pan115"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/runtime/lifecycle"
	"automedia/internal/runtime/orchestrator"
	"automedia/internal/storage/db"
)

func loginForFenceTest(t *testing.T, h http.Handler) ([]*http.Cookie, string) {
	t.Helper()
	body, _ := json.Marshal(map[string]any{"username": "automedia", "password": "automedia"})
	req := httptest.NewRequest(http.MethodPost, "/api/v1/auth/login", bytes.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	if rr.Code != http.StatusOK {
		t.Fatalf("login failed: %d %s", rr.Code, rr.Body.String())
	}
	var out struct {
		CSRFToken string `json:"csrfToken"`
	}
	if err := json.Unmarshal(rr.Body.Bytes(), &out); err != nil {
		t.Fatal(err)
	}
	return rr.Result().Cookies(), out.CSRFToken
}

func TestRecoveryFencesCannotBeReleasedWithoutScopedEvidence(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer ds.Close(ctx)

	now := time.Now().UTC().Format(time.RFC3339)
	if err := ds.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(c, `
			INSERT INTO media_work(id, media_type, primary_tmdb_id, title, updated_at) VALUES('tv:700', 'tv', 700, '测试剧', ?);
			INSERT INTO app_config(section, key, value_json, updated_at) VALUES
				('airing_pacing', 'challenge_stop', 'true', ?),
				('airing_pacing', 'paused_until', '9999999999', ?);
			INSERT INTO airing_observation(work_id, season, tmdb_id, outcome, due) VALUES('tv:700', 1, 700, 'challenge', 9999999999);
		`, now, now, now)
		return e
	}); err != nil {
		t.Fatal(err)
	}
	if err := ds.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(c, `
			INSERT INTO source_poll_state(source_key, binding, retry_after, reason) VALUES
				('global', 'b1', 9999999999, 'provider_protection'),
				('feed:1', 'b2', 9999999999, 'provider_protection');
			INSERT INTO acquisition_order(id, work_id, canonical_episode_id, trigger_type, stage, status, active_lock_key, failure_code, created_at, updated_at) VALUES
				('ord_unk', 'tv:700', 'tv:700:S01E01', 'subscription', 'transfer', 'waiting_user', 'tv:700:S01E01', 'unknown_remote', ?, ?),
				('ord_other_unk', 'tv:700', 'tv:700:S01E02', 'subscription', 'transfer', 'waiting_user', 'tv:700:S01E02', 'unknown_remote', ?, ?),
				('ord_wrong', 'tv:700', 'tv:700:S01E03', 'subscription', 'search', 'waiting_resource', 'tv:700:S01E03', 'no_deliverable_file', ?, ?);
			INSERT INTO transfer_execution(id, transfer_mode, canonical_link_key, source_url, idempotency_key, isolated_dir_path, state, error_code, created_at, updated_at) VALUES
				('tr_sole', 'share_receive', 'k1', '', 'ik1', '/MediaTemp/_am_job_1', 'unknown_remote', 'unknown_remote', ?, ?),
				('tr_shared', 'share_receive', 'k2', '', 'ik2', '/MediaTemp/_am_job_2', 'unknown_remote', 'unknown_remote', ?, ?);
			INSERT INTO order_transfer_link(order_id, transfer_id) VALUES
				('ord_unk', 'tr_sole'),
				('ord_unk', 'tr_shared'),
				('ord_other_unk', 'tr_shared');
		`, now, now, now, now, now, now, now, now, now, now)
		return e
	}); err != nil {
		t.Fatal(err)
	}

	jc := jobcenter.New(jobcenter.DefaultConfig())
	orch := orchestrator.New(ds, jc, nil, nil, orchestrator.Config{ShadowMode: false})
	srv := NewServer(lifecycle.NewManager(), NewSSEHub(), pan115.NewCoordinator(time.Millisecond, nil), "", "7.4.3-test")
	attachTestConfig(t, srv, ds)
	srv.AttachStore(ds)
	srv.AttachOrchestrator(orch)
	h := srv.Handler()

	cookies, csrf := loginForFenceTest(t, h)
	post := func(path string, body any, withCSRF bool) *httptest.ResponseRecorder {
		raw, _ := json.Marshal(body)
		req := httptest.NewRequest(http.MethodPost, path, bytes.NewReader(raw))
		req.Header.Set("Content-Type", "application/json")
		for _, c := range cookies {
			req.AddCookie(c)
		}
		if withCSRF {
			req.Header.Set("X-CSRF-Token", csrf)
		}
		rr := httptest.NewRecorder()
		h.ServeHTTP(rr, req)
		return rr
	}

	// CSRF enforced on all 3 routes
	for _, p := range []string{
		"/api/v1/subscriptions/airing/reset",
		"/api/v1/external-sources/protection/reset",
		"/api/v1/tasks/ord_unk/release-unknown-remote",
	} {
		if rr := post(p, map[string]any{"confirm": true, "reason": "ok"}, false); rr.Code != http.StatusForbidden {
			t.Fatalf("%s without CSRF = %d, want 403", p, rr.Code)
		}
	}

	// 1. Bulk reset cannot shorten provider cooldown or discard a challenge.
	if rr := post("/api/v1/subscriptions/airing/reset", map[string]any{}, true); rr.Code != http.StatusConflict {
		t.Fatalf("airing reset = %d %s", rr.Code, rr.Body.String())
	}
	var count int
	if err := ds.Core.ReadDB().QueryRow(`SELECT COUNT(*) FROM app_config WHERE section='airing_pacing'`).Scan(&count); err != nil || count != 2 {
		t.Fatalf("airing_pacing remaining = %d err=%v", count, err)
	}
	var outcome string
	var due int64
	if err := ds.Core.ReadDB().QueryRow(`SELECT outcome, due FROM airing_observation WHERE work_id='tv:700' AND season=1`).Scan(&outcome, &due); err != nil || outcome != "challenge" || due != 9999999999 {
		t.Fatalf("airing_observation = %q due=%d err=%v", outcome, due, err)
	}

	// 2. Bulk source reset cannot discard global or source-specific cooldowns.
	if rr := post("/api/v1/external-sources/protection/reset", map[string]any{}, true); rr.Code != http.StatusConflict {
		t.Fatalf("source protection reset = %d %s", rr.Code, rr.Body.String())
	}
	if err := ds.Runtime.ReadDB().QueryRow(`SELECT COUNT(*) FROM source_poll_state WHERE retry_after = 9999999999 AND reason = 'provider_protection'`).Scan(&count); err != nil || count != 2 {
		t.Fatalf("source_poll_state still fenced = %d err=%v", count, err)
	}

	// 3. Release unknown remote validation
	if rr := post("/api/v1/tasks/ord_unk/release-unknown-remote", map[string]any{"confirm": false, "reason": "checked"}, true); rr.Code != http.StatusBadRequest {
		t.Fatalf("unconfirmed release = %d, want 400", rr.Code)
	}
	if rr := post("/api/v1/tasks/ord_unk/release-unknown-remote", map[string]any{"confirm": true, "reason": "  "}, true); rr.Code != http.StatusBadRequest {
		t.Fatalf("empty reason release = %d, want 400", rr.Code)
	}
	if rr := post("/api/v1/tasks/ord_wrong/release-unknown-remote", map[string]any{"confirm": true, "reason": "not unknown"}, true); rr.Code != http.StatusConflict {
		t.Fatalf("wrong state release = %d, want 409", rr.Code)
	}
	if rr := post("/api/v1/tasks/ord_unk/release-unknown-remote", map[string]any{"confirm": true, "reason": "已核对115无该文件"}, true); rr.Code != http.StatusConflict {
		t.Fatalf("valid release = %d %s", rr.Code, rr.Body.String())
	}

	var status, failCode string
	var lock sql.NullString
	if err := ds.Runtime.ReadDB().QueryRow(`SELECT status, failure_code, active_lock_key FROM acquisition_order WHERE id='ord_unk'`).Scan(&status, &failCode, &lock); err != nil {
		t.Fatal(err)
	}
	if status != "waiting_user" || failCode != "unknown_remote" || !lock.Valid || lock.String != "tv:700:S01E01" {
		t.Fatalf("ord_unk after release: status=%q code=%q lock=%v", status, failCode, lock)
	}
	var soleState, soleCode, sharedState string
	_ = ds.Runtime.ReadDB().QueryRow(`SELECT state, error_code FROM transfer_execution WHERE id='tr_sole'`).Scan(&soleState, &soleCode)
	_ = ds.Runtime.ReadDB().QueryRow(`SELECT state FROM transfer_execution WHERE id='tr_shared'`).Scan(&sharedState)
	if soleState != "unknown_remote" || soleCode != "unknown_remote" {
		t.Fatalf("tr_sole = %q/%q, want preserved unknown_remote", soleState, soleCode)
	}
	if sharedState != "unknown_remote" {
		t.Fatalf("tr_shared must remain unknown_remote while referenced by ord_other_unk, got %q", sharedState)
	}
	if err := ds.Runtime.ReadDB().QueryRow(`SELECT COUNT(*) FROM order_event WHERE order_id='ord_unk' AND event_type='unknown_remote_released'`).Scan(&count); err != nil || count != 0 {
		t.Fatalf("no release audit without release, got %d err=%v", count, err)
	}

	// Shadow mode blocks release-unknown-remote
	orchShadow := orchestrator.New(ds, jc, nil, nil, orchestrator.Config{ShadowMode: true})
	srv.AttachOrchestrator(orchShadow)
	if rr := post("/api/v1/tasks/ord_other_unk/release-unknown-remote", map[string]any{"confirm": true, "reason": "shadow"}, true); rr.Code != http.StatusConflict {
		t.Fatalf("shadow release = %d, want 409", rr.Code)
	}
}
