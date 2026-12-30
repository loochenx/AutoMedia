package api

import (
	"context"
	"database/sql"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"automedia/internal/adapter/pan115"
	"automedia/internal/pipeline"
	"automedia/internal/runtime/lifecycle"
	"automedia/internal/runtime/orchestrator"
	"automedia/internal/storage/db"
	"automedia/internal/storage/pathmap"
)

func TestV6RecheckHTTPBlocksLegacyDirectoryWithoutOriginalAccountProof(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer ds.Close(ctx)
	var providerRequests atomic.Int32
	// This fake server is the only possible remote destination. No real
	// credential, provider, scan, or network outside the test is used.
	fake := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		providerRequests.Add(1)
		w.WriteHeader(500)
	}))
	defer fake.Close()
	coord := pan115.NewCoordinator(0, nil)
	client := pan115.NewClient(pan115.ClientConfig{
		Cookie:     "UID=synthetic-current-account",
		WebAPIBase: fake.URL, ProAPIBase: fake.URL, OfflineBase: fake.URL,
		HTTPClient: fake.Client(),
	}, coord)
	paths, err := pathmap.NewResolver(pathmap.Config{CloudLibraryRoot: "/Media", CloudTempRoot: "/Temp", CloudRecycleRoot: "/Recycle", LocalSTRMRoot: t.TempDir()})
	if err != nil {
		t.Fatal(err)
	}
	orch := orchestrator.New(ds, nil, nil, nil, orchestrator.Config{ShadowMode: false})
	orch.SetDelivery(orchestrator.DeliveryDeps{Executor: pipeline.NewExecutor(client, client, coord, paths, orchestrator.NewSQLiteIntentStore(ds), nil, nil, nil)})
	srv := NewServer(lifecycle.NewManager(), NewSSEHub(), coord, "", "7.0.7-fixture")
	srv.AttachStore(ds)
	srv.AttachOrchestrator(orch)
	if err := ds.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `
			INSERT INTO acquisition_order(id,work_id,canonical_episode_id,trigger_type,stage,status,failure_code,created_at,updated_at)
			 VALUES('old_order','w','ep','manual_import','transfer','waiting_user','unknown_remote','1','1');
			INSERT INTO transfer_execution(id,transfer_mode,canonical_link_key,source_url,idempotency_key,isolated_dir_path,isolated_dir_cid,state,created_at,updated_at)
			 VALUES('old_transfer','share_receive','old_key','','old_key','/Temp/_am_job_old_transfer','12345','unknown_remote','1','1');
			INSERT INTO order_transfer_link(order_id,transfer_id) VALUES('old_order','old_transfer')`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	if paths.IsolatedTempDir("old_transfer") != "/Temp/_am_job_old_transfer" {
		t.Fatal("fixture must satisfy original path validation")
	}
	detail := httptest.NewRequest("GET", "/api/v1/transfers/old_transfer", nil)
	detail.SetPathValue("id", "old_transfer")
	rec := httptest.NewRecorder()
	srv.handleV6TransferDetail(rec, detail)
	if rec.Code != 200 || !strings.Contains(rec.Body.String(), `"canRecheck":false`) ||
		!strings.Contains(rec.Body.String(), `"recheckBlockReason":"original_account_unproven"`) {
		t.Fatalf("read capability was not closed: %d %s", rec.Code, rec.Body)
	}
	post := httptest.NewRequest("POST", "/api/v1/tasks/old_order/recheck-transfer-files", strings.NewReader(`{"taskVersion":"1","transferId":"old_transfer","transferVersion":"1"}`))
	post.SetPathValue("taskId", "old_order")
	rec = httptest.NewRecorder()
	srv.handleV6RecheckOriginal(rec, post)
	if rec.Code != 409 || !strings.Contains(rec.Body.String(), "原转存账号未核实") {
		t.Fatalf("actual command must refuse unknown account: %d %s", rec.Code, rec.Body)
	}
	if providerRequests.Load() != 0 {
		t.Fatalf("wrong-account provider reads: %d", providerRequests.Load())
	}
	var state, manifest string
	if err := ds.Runtime.ReadDB().QueryRow("SELECT state,received_files_json FROM transfer_execution WHERE id='old_transfer'").Scan(&state, &manifest); err != nil || state != "unknown_remote" || manifest != "[]" {
		t.Fatalf("ledger hold changed after rejected command: %q %q %v", state, manifest, err)
	}
}
