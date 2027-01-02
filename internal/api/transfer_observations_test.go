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
	"automedia/internal/runtime/lifecycle"
	"automedia/internal/runtime/orchestrator"
	"automedia/internal/storage/db"
)

func TestTransferObservationsGetAndPost(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer ds.Close(ctx)

	now := time.Now().UTC().Format(time.RFC3339)
	if err := ds.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		if _, e := tx.ExecContext(c, `INSERT INTO acquisition_order(id, work_id, canonical_episode_id, trigger_type, stage, status, created_at, updated_at) VALUES
				('ord_none', 'tv:1', 'tv:1:S01E01', 'subscription', 'search', 'waiting_resource', ?, ?),
				('ord_done', 'tv:1', 'tv:1:S01E02', 'subscription', 'deliver', 'succeeded', ?, ?),
				('ord_off', 'tv:1', 'tv:1:S01E03', 'subscription', 'transfer', 'waiting_user', ?, ?),
				('ord_share', 'tv:1', 'tv:1:S01E04', 'subscription', 'transfer', 'waiting_user', ?, ?),
				('ord_unbound', 'tv:1', 'tv:1:S01E05', 'subscription', 'transfer', 'waiting_user', ?, ?)`,
			now, now, now, now, now, now, now, now, now, now); e != nil {
			return e
		}
		if _, e := tx.ExecContext(c, `INSERT INTO transfer_execution(id, transfer_mode, canonical_link_key, source_url, idempotency_key, isolated_dir_path, isolated_dir_cid, provider_task_id, state, created_at, updated_at) VALUES
				('tr_done', 'share_receive', 'k1', '', 'ik1', '/MediaTemp/_am_job_1', '11', '', 'cleaned', ?, ?),
				('tr_off', 'offline_download', 'k2', '', 'ik2', '/MediaTemp/_am_job_2', '', 'hash123', 'polling', ?, ?),
				('tr_share', 'share_receive', 'k3', '', 'ik3', '/MediaTemp/_am_job_3', '33', '', 'unknown_remote', ?, ?),
				('tr_unbound', 'share_receive', 'k4', '', 'ik4', '/MediaTemp/_am_job_4', '', '', 'unknown_remote', ?, ?)`,
			now, now, now, now, now, now, now, now); e != nil {
			return e
		}
		_, e := tx.ExecContext(c, `INSERT INTO order_transfer_link(order_id, transfer_id) VALUES
				('ord_done', 'tr_done'),
				('ord_off', 'tr_off'),
				('ord_share', 'tr_share'),
				('ord_unbound', 'tr_unbound')`)
		return e
	}); err != nil {
		t.Fatal(err)
	}

	var offlineDone bool
	var shareHasFile bool
	mock115 := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/", "/web/lixian/":
			status := 1
			if offlineDone {
				status = 2
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"state": true,
				"tasks": []map[string]any{{"info_hash": "hash123", "percentDone": 50, "status": status}},
			})
		case "/files":
			rows := []map[string]any{}
			if shareHasFile {
				rows = append(rows, map[string]any{"fid": "99", "cid": "33", "n": "S01E04.mkv", "s": 100})
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"state": true, "data": rows})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer mock115.Close()

	coord := pan115.NewCoordinator(0, nil)
	pan := pan115.NewClient(pan115.ClientConfig{Cookie: "UID=1; CID=2; SEID=3", WebAPIBase: mock115.URL, OfflineBase: mock115.URL}, coord)
	srv := NewServer(lifecycle.NewManager(), NewSSEHub(), coord, "", "7.4.3-test")
	attachTestConfig(t, srv, ds)
	srv.AttachStore(ds)
	srv.AttachOrchestrator(orchestrator.New(ds, nil, nil, nil, orchestrator.Config{ShadowMode: false}))
	srv.AttachPan115Client(pan)
	h := srv.Handler()

	cookies, csrf := loginForFenceTest(t, h)
	do := func(method, path string, body any, withCSRF bool) *httptest.ResponseRecorder {
		var rdr *bytes.Reader
		if body != nil {
			b, _ := json.Marshal(body)
			rdr = bytes.NewReader(b)
		} else {
			rdr = bytes.NewReader(nil)
		}
		req := httptest.NewRequest(method, path, rdr)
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
	readView := func(rr *httptest.ResponseRecorder) transferObservationView {
		t.Helper()
		var v transferObservationView
		if err := json.Unmarshal(rr.Body.Bytes(), &v); err != nil {
			t.Fatalf("decode %s: %v", rr.Body.String(), err)
		}
		return v
	}

	if v := readView(do(http.MethodGet, "/api/v1/jobs/ord_none/transfer-observations", nil, false)); v.Availability != "no_request" {
		t.Fatalf("ord_none = %+v", v)
	}
	if v := readView(do(http.MethodGet, "/api/v1/jobs/ord_done/transfer-observations", nil, false)); v.Availability != "resolved" || v.Confirmed == nil || *v.Confirmed != "completed" {
		t.Fatalf("ord_done = %+v", v)
	}
	if v := readView(do(http.MethodGet, "/api/v1/jobs/ord_unbound/transfer-observations", nil, false)); v.Availability != "unbound" {
		t.Fatalf("ord_unbound = %+v", v)
	}

	offView := readView(do(http.MethodGet, "/api/v1/jobs/ord_off/transfer-observations", nil, false))
	if offView.Availability != "available" || offView.ScopeKey == nil {
		t.Fatalf("ord_off = %+v", offView)
	}
	if rr := do(http.MethodPost, "/api/v1/jobs/ord_off/transfer-observations", map[string]any{"scopeKey": *offView.ScopeKey, "operationId": "op-1"}, false); rr.Code != http.StatusForbidden {
		t.Fatalf("POST without CSRF = %d, want 403", rr.Code)
	}
	if rr := do(http.MethodPost, "/api/v1/jobs/ord_off/transfer-observations", map[string]any{"scopeKey": "", "operationId": "op-1"}, true); rr.Code != http.StatusBadRequest {
		t.Fatalf("POST empty scopeKey = %d, want 400", rr.Code)
	}
	if v := readView(do(http.MethodPost, "/api/v1/jobs/ord_off/transfer-observations", map[string]any{"scopeKey": "stale:1", "operationId": "op-1"}, true)); v.Latest == nil || *v.Latest != "changed" {
		t.Fatalf("stale scopeKey = %+v", v)
	}
	if v := readView(do(http.MethodPost, "/api/v1/jobs/ord_off/transfer-observations", map[string]any{"scopeKey": *offView.ScopeKey, "operationId": "op-2"}, true)); v.Latest == nil || *v.Latest != "processing" {
		t.Fatalf("offline processing = %+v", v)
	}
	offlineDone = true
	if v := readView(do(http.MethodPost, "/api/v1/jobs/ord_off/transfer-observations", map[string]any{"scopeKey": *offView.ScopeKey, "operationId": "op-3"}, true)); v.Latest == nil || *v.Latest != "completed" {
		t.Fatalf("offline completed = %+v", v)
	}

	shareView := readView(do(http.MethodGet, "/api/v1/jobs/ord_share/transfer-observations", nil, false))
	if v := readView(do(http.MethodPost, "/api/v1/jobs/ord_share/transfer-observations", map[string]any{"scopeKey": *shareView.ScopeKey, "operationId": "op-4"}, true)); v.Latest == nil || *v.Latest != "unconfirmed" {
		t.Fatalf("share empty = %+v", v)
	}
	shareHasFile = true
	if v := readView(do(http.MethodPost, "/api/v1/jobs/ord_share/transfer-observations", map[string]any{"scopeKey": *shareView.ScopeKey, "operationId": "op-5"}, true)); v.Latest == nil || *v.Latest != "completed" {
		t.Fatalf("share completed = %+v", v)
	}

	// Circuit open -> protected
	_ = coord.Do(ctx, pan115.PriorityP0Playback, func(context.Context) error { return pan115.ErrRiskControl })
	if v := readView(do(http.MethodGet, "/api/v1/jobs/ord_share/transfer-observations", nil, false)); v.Availability != "protected" || v.Latest == nil || *v.Latest != "protected" {
		t.Fatalf("protected = %+v", v)
	}
}
