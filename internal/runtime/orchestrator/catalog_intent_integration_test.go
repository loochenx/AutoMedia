package orchestrator

import (
	"context"
	"database/sql"
	"fmt"
	"sync/atomic"
	"testing"

	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/storage"
	"automedia/internal/pipeline"
	"automedia/internal/storage/pathmap"
)

// This client supports selective acquisition; any call means the persisted
// uncertain request was ignored. No fake success is returned.
type forbiddenSelectiveAcquirer struct {
	*fakeStorageAcquirer
	calls atomic.Int32
}

func (f *forbiddenSelectiveAcquirer) AcquireSelectedShare(context.Context, storage.AcquireRequest, storage.SelectShareFiles) (storage.AcquireResult, error) {
	f.calls.Add(1)
	return storage.AcquireResult{}, fmt.Errorf("unexpected provider request")
}

func TestMixedShareCannotReopenUnsettledOriginalWithDifferentEpisodeScope(t *testing.T) {
	o, f := setupDelivery(t)
	ctx := context.Background()
	addEpisode(t, o)
	// The recovered E02 is only a local catalog fact. E01 would ordinarily
	// be eligible for a selective transfer from the same mixed share.
	if err := o.store.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `INSERT INTO migration_episode_evidence(subscription_id,subscription_created,work_id,season_number,episode_number,air_date,hold) VALUES('sub','2024-01-01T00:00:00Z','tv:1',1,2,'2020-01-01',1)`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	key := "sub:sub:" + resourceIDFor("tv:1", reviewShare)
	if err := o.store.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `INSERT INTO transfer_execution(id,transfer_mode,canonical_link_key,source_url,idempotency_key,isolated_dir_path,state,error_code,created_at,updated_at) VALUES('original','share_receive',?,'',?,'/Temp/original','failed','unknown_remote','1','1')`, key, key+"/episodes/old-scope")
		return err
	}); err != nil {
		t.Fatal(err)
	}
	acq := &forbiddenSelectiveAcquirer{fakeStorageAcquirer: f}
	paths, err := pathmap.NewResolver(pathmap.Config{CloudLibraryRoot: "/Media", CloudTempRoot: "/Temp", CloudRecycleRoot: "/Recycle", LocalSTRMRoot: t.TempDir()})
	if err != nil {
		t.Fatal(err)
	}
	o.SetDelivery(DeliveryDeps{Executor: pipeline.NewExecutor(f, acq, pan115.NewCoordinator(0, nil), paths, NewSQLiteIntentStore(o.store), nil, nil, nil), PlayBaseURL: "http://localhost/play"})
	for range 2 {
		_ = runReview(t, o, reviewShare)
	}
	if acq.calls.Load() != 0 || len(f.ensuredDirs)+len(f.acquiredURLs)+len(f.movedFiles)+len(f.listedDirs)+len(f.deletedDirs) != 0 {
		t.Fatalf("provider touched while original unresolved: selective=%d fake=%+v", acq.calls.Load(), f)
	}
	var all, original, orderCount, held int
	if err = o.store.Runtime.ReadDB().QueryRow(`SELECT count(*),count(*) FILTER(WHERE id='original' AND idempotency_key=? AND state='failed' AND error_code='unknown_remote') FROM transfer_execution`, key+"/episodes/old-scope").Scan(&all, &original); err != nil || all != 1 || original != 1 {
		t.Fatalf("original receipt changed: %d/%d err=%v", all, original, err)
	}
	if err = o.store.Runtime.ReadDB().QueryRow(`SELECT count(*),count(*) FILTER(WHERE canonical_episode_id='tv:1:S01E01' AND status='waiting_user' AND failure_code='unknown_remote') FROM acquisition_order`).Scan(&orderCount, &held); err != nil || orderCount != 1 || held != 1 {
		t.Fatalf("ordinary sibling must remain held; no order for historical gap: %d/%d err=%v", orderCount, held, err)
	}
}
