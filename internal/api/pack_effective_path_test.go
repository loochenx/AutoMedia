package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"net/http/httptest"
	"strings"
	"testing"

	"automedia/internal/runtime/orchestrator"
)

func TestPackCommitUsesEffectivePathAndNeverReportsUnwrittenTransfer(t *testing.T) {
	s, ds, cookie, csrf := settingsHTTP(t)
	ctx := context.Background()
	s.orch = orchestrator.New(ds, nil, nil, nil, orchestrator.Config{}) // never started; no provider client
	if err := ds.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:1','tv',1,'fixture','x'); INSERT INTO subscription(id,work_id,status,created_at,updated_at) VALUES('sub','tv:1','active','x','x')`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	set := func(root string) {
		t.Helper()
		now, err := s.configStore.Read(ctx)
		if err != nil {
			t.Fatal(err)
		}
		w := configReq(s, "PATCH", "/api/v1/settings", fmt.Sprintf(`{"expectedRevision":%d,"changes":{"tempDir":%q}}`, now.Revision, root), cookie, csrf)
		if w.Code != 200 {
			t.Fatalf("patch %d %s", w.Code, w.Body.String())
		}
	}
	recreate := func() {
		v, err := s.configStore.Read(ctx)
		if err != nil {
			t.Fatal(err)
		}
		s.AttachSettings(s.configStore, v)
	}
	set("/user-staging")
	recreate()
	set("/different-on-next-restart")
	commit := func(op string) *httptest.ResponseRecorder {
		t.Helper()
		return configReq(s, "POST", "/api/v1/subscriptions/sub/pack/commit", fmt.Sprintf(`{"url":"https://fixture.invalid/share","operationId":%q,"selections":[{"fileId":"test"}]}`, op), cookie, csrf)
	}
	verify := func(op, root string) {
		t.Helper()
		w := commit(op)
		if w.Code != 200 {
			t.Fatalf("commit %d %s", w.Code, w.Body.String())
		}
		var out struct{ TransferID, TargetDir string }
		if err := json.Unmarshal(w.Body.Bytes(), &out); err != nil {
			t.Fatal(err)
		}
		want := root + "/_am_job_" + out.TransferID
		var persisted string
		if err := ds.Runtime.ReadDB().QueryRowContext(ctx, "SELECT isolated_dir_path FROM transfer_execution WHERE id=?", out.TransferID).Scan(&persisted); err != nil {
			t.Fatal(err)
		}
		if out.TargetDir != want || persisted != want {
			t.Errorf("wrong staging: response %s, ledger %s, expected %s", out.TargetDir, persisted, want)
		}
	}
	verify("op-1", "/user-staging")
	duplicate := commit("op-1")
	if duplicate.Code != 409 || strings.Contains(duplicate.Body.String(), "transferId") {
		t.Errorf("repeat allocated phantom receipt: HTTP %d", duplicate.Code)
	}
	recreate()
	verify("op-2", "/different-on-next-restart")
	if err := ds.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(ctx, `CREATE TRIGGER fixture_write_failure BEFORE INSERT ON transfer_execution BEGIN SELECT RAISE(ABORT,'fixture-internal-dont-disclose'); END;`)
		return e
	}); err != nil {
		t.Fatal(err)
	}
	failed := commit("op-3")
	if failed.Code != 503 || strings.Contains(failed.Body.String(), "fixture-internal") || strings.Contains(failed.Body.String(), "transferId") {
		t.Errorf("false successful transfer or raw DB error after failed write: HTTP %d", failed.Code)
	}
	var n int
	if e := ds.Runtime.ReadDB().QueryRowContext(ctx, "SELECT COUNT(*) FROM transfer_execution").Scan(&n); e != nil || n != 2 {
		t.Fatalf("persisted transfers %d err=%v", n, e)
	}
}
