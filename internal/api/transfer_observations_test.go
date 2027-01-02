package api

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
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
	if err = ds.Runtime.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		for i, rec := range []struct{ id, mode, state, cid, code string }{
			{"none", "", "", "", ""},
			{"done", "share_receive", "cleaned", "11", ""},
			{"off", "offline_download", "polling", "", ""},
			{"share", "share_receive", "unknown_remote", "33", "unknown_remote"},
			{"unbound", "share_receive", "unknown_remote", "", "unknown_remote"},
			{"false_done", "share_receive", "cleaned", "44", ""},
			{"failed", "share_receive", "failed", "55", "unknown_remote"},
			{"other_account", "share_receive", "cleaned", "66", ""},
		} {
			episode := []string{"e0", "e1", "e2", "e3", "e4", "e5", "e6", "e7"}[i]
			_, e := tx.ExecContext(c, `INSERT INTO acquisition_order(id,work_id,canonical_episode_id,trigger_type,stage,status,created_at,updated_at) VALUES (?,'w',?,'subscription','transfer','waiting_user',?,?)`, rec.id, episode, now, now)
			if e != nil {
				return e
			}
			if rec.mode == "" {
				continue
			}
			_, e = tx.ExecContext(c, `INSERT INTO transfer_execution(id,transfer_mode,canonical_link_key,source_url,idempotency_key,isolated_dir_path,isolated_dir_cid,provider_task_id,permit_json,state,error_code,created_at,updated_at)
                VALUES (?,?,?,'',?,'/MediaTemp/_am_job_test',?,'hash123','{"account":"original-account"}',?,?,?,?)`, rec.id, rec.mode, rec.id, rec.id, rec.cid, rec.state, rec.code, now, now)
			if e != nil {
				return e
			}
			if _, e = tx.ExecContext(c, `INSERT INTO order_transfer_link(order_id,transfer_id) VALUES (?,?)`, rec.id, rec.id); e != nil {
				return e
			}
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	if err = ds.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(c, `INSERT INTO asset_delivery_receipt VALUES
          ('a','w','e1','done','done','pan115','original-account','111','/remote/f.mkv','/local/f.strm',?,?),
          ('a_other','w','e0','false_done','false_done','pan115','original-account','222','/remote/g.mkv','/local/g.strm',?,?),
          ('a_account','w','e7','other_account','other_account','pan115','different-account','333','/remote/j.mkv','/local/j.strm',?,?)`, digestString("a"), now, digestString("b"), now, digestString("c"), now)
		return e
	}); err != nil {
		t.Fatal(err)
	}

	// Even if the currently attached account would return files/task status,
	// none of these legacy records authorizes probing it.
	var calls atomic.Int32
	mock := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		w.Write([]byte(`{"state":true,"data":[{"fid":"999","cid":"33","n":"foreign.mkv"}],"tasks":[{"info_hash":"hash123","status":2}]}`))
	}))
	defer mock.Close()
	coord := pan115.NewCoordinator(0, nil)
	pan := pan115.NewClient(pan115.ClientConfig{Cookie: "UID=1; CID=2; SEID=3", WebAPIBase: mock.URL, OfflineBase: mock.URL}, coord)
	srv := NewServer(lifecycle.NewManager(), NewSSEHub(), coord, "", "7.4.3-test")
	attachTestConfig(t, srv, ds)
	srv.AttachStore(ds)
	srv.AttachOrchestrator(orchestrator.New(ds, nil, nil, nil, orchestrator.Config{ShadowMode: false}))
	srv.AttachPan115Client(pan)
	h := srv.Handler()
	cookies, csrf := loginForFenceTest(t, h)
	do := func(method, id string, body any, withCSRF bool) *httptest.ResponseRecorder {
		b, _ := json.Marshal(body)
		req := httptest.NewRequest(method, "/api/v1/jobs/"+id+"/transfer-observations", bytes.NewReader(b))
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
	view := func(rr *httptest.ResponseRecorder) transferObservationView {
		t.Helper()
		var v transferObservationView
		if rr.Code != 200 || json.Unmarshal(rr.Body.Bytes(), &v) != nil {
			t.Fatalf("response %d %s", rr.Code, rr.Body.String())
		}
		return v
	}
	if v := view(do(http.MethodGet, "none", nil, false)); v.Availability != "no_request" {
		t.Fatalf("%+v", v)
	}
	if v := view(do(http.MethodGet, "done", nil, false)); v.Availability != "resolved" || v.Confirmed == nil || *v.Confirmed != "completed" {
		t.Fatalf("%+v", v)
	}
	// Both public views must agree. A mutable "cleaned" state and a
	// receipt that belongs to another episode/account are not completion.
	for _, id := range []string{"done", "false_done", "other_account", "off"} {
		req := httptest.NewRequest(http.MethodGet, "/api/v1/jobs/"+id+"/transfer-facts", nil)
		for _, c := range cookies {
			req.AddCookie(c)
		}
		rr := httptest.NewRecorder()
		h.ServeHTTP(rr, req)
		var facts map[string]any
		if rr.Code != http.StatusOK || json.Unmarshal(rr.Body.Bytes(), &facts) != nil {
			t.Fatalf("facts %s: %d %s", id, rr.Code, rr.Body)
		}
		if id == "done" {
			if facts["cloud"] != "completed" || facts["fileIdentity"] != "matched" || facts["cloudObservedAt"] == nil {
				t.Fatalf("missing receipt proof %v", facts)
			}
		} else if facts["cloud"] != "unknown" || facts["fileIdentity"] != "unknown" || facts["cloudObservedAt"] != nil {
			t.Fatalf("false proof %s: %v", id, facts)
		}
		if facts["inventory"] != "unverified" {
			t.Fatalf("unscanned inventory shown as verified %v", facts)
		}
	}
	op := map[string]any{"scopeKey": "stale-scope", "operationId": "one"}
	for _, id := range []string{"off", "share", "unbound", "false_done", "failed", "other_account"} {
		for _, method := range []string{http.MethodGet, http.MethodPost, http.MethodPost} {
			v := view(do(method, id, op, true))
			if v.Availability != "unbound" || v.Confirmed != nil || v.ScopeKey != nil {
				t.Fatalf("%s %s false fact: %+v", method, id, v)
			}
		}
	}
	if rr := do(http.MethodPost, "share", op, false); rr.Code != http.StatusForbidden {
		t.Fatalf("CSRF bypass %d", rr.Code)
	}
	if rr := do(http.MethodPost, "share", map[string]any{"scopeKey": "", "operationId": "x"}, true); rr.Code != http.StatusBadRequest {
		t.Fatalf("empty scope %d", rr.Code)
	}
	_ = coord.Do(ctx, pan115.PriorityP0Playback, func(context.Context) error { return pan115.ErrRiskControl })
	if v := view(do(http.MethodGet, "share", nil, false)); v.Availability != "protected" || v.Confirmed != nil {
		t.Fatalf("%+v", v)
	}
	if n := calls.Load(); n != 0 {
		t.Fatalf("historical observations made %d provider requests", n)
	}
}
