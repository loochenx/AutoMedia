package api

import (
	"context"
	"database/sql"
	"net/http/httptest"
	"os"
	"os/exec"
	"testing"

	"automedia/internal/adapter/pan115"
	"automedia/internal/catalogrecovery"
	"automedia/internal/runtime/lifecycle"
	"automedia/internal/runtime/orchestrator"
)

// A historical catalog fact, a terminal transfer and an unresolved transfer
// represent three different things even when they exist at the same time.
func TestCatalogProjectionDoesNotManufactureInboxDecisions(t *testing.T) {
	ctx := context.Background()
	store := readModelServer(t).store
	s := NewServer(lifecycle.NewManager(), NewSSEHub(), pan115.NewCoordinator(0, nil), "../../WebFrontend/dist", "integration-test")
	s.AttachStore(store)
	s.AttachOrchestrator(orchestrator.New(store, nil, nil, nil, orchestrator.Config{ShadowMode: true}))
	if err := store.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.Exec(`INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:91','tv',91,'合成样本','x');
   INSERT INTO subscription(id,work_id,season_number,status,created_at,updated_at) VALUES('sub','tv:91',1,'active','2024-01-01T00:00:00Z','x')`)
		if err != nil {
			return err
		}
		_, err = catalogrecovery.Project(ctx, tx, []catalogrecovery.Episode{{Sub: "sub", Work: "tv:91", Season: 1, Number: 3, Air: "2020-01-01", Created: "2024-01-01T00:00:00Z"}}, false)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	if err := store.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.Exec(`INSERT INTO transfer_execution(id,transfer_mode,canonical_link_key,source_url,idempotency_key,isolated_dir_path,state,error_code,created_at,updated_at)
  VALUES('closed','share_receive','old','','old','/Temp/closed','failed','share_expired','1','1'),('unresolved','share_receive','other','','other','/Temp/unresolved','unknown_remote','unknown_remote','2','2')`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	var gaps struct{ Total, Searchable int }
	projectRead(t, s.handleV6SubscriptionGaps, "/api/v1/subscriptions/gaps", "", &gaps)
	if gaps.Total != 1 || gaps.Searchable != 0 {
		t.Fatalf("bad catalog: %+v", gaps)
	}
	var inbox struct {
		Total int
		Items []struct{ ID string }
	}
	projectRead(t, s.handleV6ReviewsInbox, "/api/v1/reviews/inbox", "", &inbox)
	if inbox.Total != 1 || len(inbox.Items) != 1 || inbox.Items[0].ID != "transfer:unresolved" {
		t.Fatalf("bad inbox: %+v", inbox)
	}
	if os.Getenv("AUTOMEDIA_TEST_INBOX_BROWSER") == "1" {
		app := httptest.NewServer(s.Handler())
		defer app.Close()
		out, err := exec.CommandContext(ctx, "node", "../../WebFrontend/e2e/support/catalog-inbox-real.mjs", app.URL).CombinedOutput()
		if err != nil {
			t.Fatalf("browser failed: %v\n%s", err, out)
		}
		t.Log(string(out))
	}
}
