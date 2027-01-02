package api

import (
	"bytes"
	"context"
	"database/sql"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"automedia/internal/adapter/pan115"
	"automedia/internal/runtime/lifecycle"
	"automedia/internal/runtime/orchestrator"
	"automedia/internal/storage/db"
)

func TestDriveProbeExactAccountAndOneRequest(t *testing.T) {
	ctx := context.Background()
	ds, e := db.OpenDualStore(ctx, t.TempDir())
	if e != nil {
		t.Fatal(e)
	}
	defer ds.Close(ctx)
	if e = ds.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(c, `INSERT INTO app_config(section,key,value_json,updated_at) VALUES ('cloud_drive','v6_imported','[{"id":"foreign","name":"Old","isDefault":true}]','now')`)
		return e
	}); e != nil {
		t.Fatal(e)
	}
	seedLegacyHTTPSettings(t, ds, `{"pan115DriveId":"bound","pan115Cookie":"UID=1; CID=2; SEID=3","tempDir":"/MediaTemp/sub","targetDir":"/Media","recycleDir":"/Recycle/sub"}`)
	var calls atomic.Int32
	var risk atomic.Bool
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if risk.Load() {
			w.WriteHeader(http.StatusTooManyRequests)
			return
		}
		if r.URL.Path != "/files" || r.URL.Query().Get("cid") != "0" || r.URL.Query().Get("offset") != "0" {
			t.Errorf("unexpected provider call: %s", r.URL.Path)
			w.WriteHeader(400)
			return
		}
		w.Write([]byte(`{"state":true,"path":[{"cid":"0","name":"root"}],"data":[{"cid":"9","n":"Media","file_type":"0"}]}`))
	}))
	defer server.Close()
	coord := pan115.NewCoordinator(0, nil)
	srv := NewServer(lifecycle.NewManager(), NewSSEHub(), coord, "", "7.4.3-test")
	attachTestConfig(t, srv, ds)
	srv.AttachStore(ds)
	srv.AttachOrchestrator(orchestrator.New(ds, nil, nil, nil, orchestrator.Config{ShadowMode: false}))
	srv.AttachPan115Client(pan115.NewClient(pan115.ClientConfig{Cookie: "UID=1; CID=2; SEID=3", WebAPIBase: server.URL}, coord))
	h := srv.Handler()
	cookies, csrf := loginForFenceTest(t, h)
	do := func(method, path string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method, path, bytes.NewBufferString("{}"))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("X-CSRF-Token", csrf)
		for _, c := range cookies {
			req.AddCookie(c)
		}
		rr := httptest.NewRecorder()
		h.ServeHTTP(rr, req)
		return rr
	}
	for _, id := range []string{"foreign", "default"} {
		for _, action := range []string{"test", "capabilities/check"} {
			if rr := do(http.MethodPost, "/api/v1/drives/"+id+"/"+action); rr.Code == http.StatusOK {
				t.Fatalf("unbound drive accepted: %s", rr.Body.String())
			}
		}
	}
	for _, query := range []string{"driveId=foreign", "drive_id=foreign", "driveId=bound&drive_id=foreign", "driveId=bound&driveId=foreign"} {
		if rr := do(http.MethodGet, "/api/v1/drives/115/folders?cid=0&"+query); rr.Code != http.StatusConflict {
			t.Fatalf("unbound directory read %s: %d %s", query, rr.Code, rr.Body)
		}
	}
	if n := calls.Load(); n != 0 {
		t.Fatalf("unbound drives made %d calls", n)
	}
	capPath := "/api/v1/drives/bound/capabilities/check"
	rr := do(http.MethodPost, capPath)
	if rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), `"folders":"ok"`) || !strings.Contains(rr.Body.String(), `"tempDir":{"exists":null`) || !strings.Contains(rr.Body.String(), `"targetDir":{"exists":true`) || calls.Load() != 1 {
		t.Fatalf("root capability not limited to observed evidence: %d %s calls=%d", rr.Code, rr.Body.String(), calls.Load())
	}
	risk.Store(true)
	rr = do(http.MethodPost, capPath)
	if !strings.Contains(rr.Body.String(), `"ok":false`) || !strings.Contains(rr.Body.String(), `"lastErrorCode":"risk_control"`) || calls.Load() != 2 || !coord.State().Open {
		t.Fatalf("risk not stopped %s calls=%d", rr.Body.String(), calls.Load())
	}
	_ = do(http.MethodPost, "/api/v1/drives/bound/test")
	_ = do(http.MethodPost, capPath)
	if calls.Load() != 2 {
		t.Fatal("risk circuit permitted additional calls")
	}
	// A changed attached credential is not the configured credential.
	srv.AttachPan115Client(pan115.NewClient(pan115.ClientConfig{Cookie: "UID=9; CID=2; SEID=3", WebAPIBase: server.URL}, pan115.NewCoordinator(0, nil)))
	rr = do(http.MethodPost, capPath)
	if rr.Code == http.StatusOK || calls.Load() != 2 {
		t.Fatalf("changed credential was probed %d %s", rr.Code, rr.Body.String())
	}
}
