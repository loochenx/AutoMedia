package orchestrator

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"fmt"
	"os"
	"testing"

	"automedia/internal/pipeline"
)

func TestDeliveredReceiptRecordsOnlySuccessfulFileAndAsset(t *testing.T) {
	o, f := setupDelivery(t)
	if err := runReview(t, o, reviewShare); err != nil {
		t.Fatal(err)
	}
	var id, local, remote, order, transfer, digest string
	if err := o.store.Core.ReadDB().QueryRow(`SELECT d.asset_id, d.strm_path, d.remote_id, d.order_id, d.transfer_id, d.strm_digest FROM asset_delivery_receipt d
 JOIN media_asset a ON a.id=d.asset_id AND a.work_id=d.work_id AND a.episode_id=d.episode_id AND a.remote_id=d.remote_id AND a.remote_path=d.remote_path AND a.strm_path=d.strm_path`).Scan(&id, &local, &remote, &order, &transfer, &digest); err != nil {
		t.Fatal(err)
	}
	b, err := os.ReadFile(local)
	if err != nil || digest != fmt.Sprintf("%x", sha256.Sum256(b)) || remote != "one" || order == "" || transfer == "" || len(f.movedFiles) != 1 {
		t.Fatal("receipt did not describe actual simulated delivery", err, order, transfer, remote)
	}
	ctx := context.Background()
	// Normal application write paths must not amend or erase the historical event.
	for _, q := range []string{"UPDATE asset_delivery_receipt SET strm_path='other'", "DELETE FROM asset_delivery_receipt", "INSERT OR REPLACE INTO asset_delivery_receipt SELECT * FROM asset_delivery_receipt"} {
		if err := o.store.Core.Write(ctx, func(c context.Context, tx *sql.Tx) error { _, err := tx.ExecContext(c, q); return err }); err == nil {
			t.Fatal("mutable receipt", q)
		}
	}
	// A rejected receipt insert must roll back the asset insert in the same
	// transaction. Deliberately supply a failed/incomplete writer result locally.
	invalid := pipeline.DeliveredEpisode{CanonicalEpisodeID: "tv:1:S01E01", OrderID: "test", RemoteID: "other", FormalCloudPath: "/new", LocalSTRMPath: "/new.strm"}
	if err = o.persistDeliveredAsset(ctx, "tv:1", "fixture", "account", invalid); err == nil {
		t.Fatal("incomplete delivery confirmed")
	}
	var n int
	if err = o.store.Core.ReadDB().QueryRow(`SELECT (SELECT count(*) FROM media_asset)+(SELECT count(*) FROM asset_delivery_receipt)`).Scan(&n); err != nil || n != 2 {
		t.Fatal("partial commit", n, err)
	}
}

func TestReceiptFailureAfterSTRMWriteDoesNotReacquire(t *testing.T) {
	o, f := setupDelivery(t)
	ctx := context.Background()
	if err := o.store.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(ctx, `CREATE TRIGGER fixture_receipt_unavailable BEFORE INSERT ON asset_delivery_receipt
 BEGIN SELECT RAISE(ABORT,'simulated unavailable ledger'); END`)
		return e
	}); err != nil {
		t.Fatal(err)
	}
	if err := runReview(t, o, reviewShare); err == nil {
		t.Fatal("failed ledger reported success")
	}
	_ = runReview(t, o, "code115://alternate")
	var n, holds int
	if err := o.store.Core.ReadDB().QueryRow(`SELECT (SELECT count(*) FROM media_asset)+(SELECT count(*) FROM asset_delivery_receipt)`).Scan(&n); err != nil || n != 0 {
		t.Fatalf("partial asset/receipt %d %v", n, err)
	}
	if err := o.store.Runtime.ReadDB().QueryRow(`SELECT COUNT(*) FROM acquisition_order WHERE status='waiting_user' AND active_lock_key IS NOT NULL`).Scan(&holds); err != nil || holds != 1 {
		t.Fatalf("lost protection %d %v", holds, err)
	}
	if len(f.acquiredURLs) != 1 || len(f.deletedDirs) != 0 {
		t.Fatalf("unexpected resubmit or cleanup: %v %v", f.acquiredURLs, f.deletedDirs)
	}
}
