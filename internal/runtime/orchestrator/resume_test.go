package orchestrator

import (
	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/storage"
	"automedia/internal/pipeline"
	"automedia/internal/storage/pathmap"
	"context"
	"testing"
	"time"
)

type uncertainReceive struct{ *fakeStorageAcquirer }

func (u uncertainReceive) Acquire(c context.Context, r storage.AcquireRequest) (storage.AcquireResult, error) {
	if err := r.BeforeReceive(c); err != nil {
		return storage.AcquireResult{}, err
	}
	return u.fakeStorageAcquirer.Acquire(c, r)
}

func TestRecheckAndConfirmUseOnlyOriginalBoundFile(t *testing.T) {
	o, f := setupDelivery(t)
	f.filesToList = []storage.RemoteFile{{RemoteID: "99", Path: "/测试剧.S01E01.mkv", Name: "测试剧.S01E01.mkv", Provider: "pan115", SizeBytes: 500, ProviderMeta: map[string]string{"pickcode": "pc1"}}}
	f.failURLs[reviewShare] = pan115.ErrReceiveUnknown
	deps := o.getDelivery()
	paths, err := pathmap.NewResolver(pathmap.Config{CloudTempRoot: "/Temp", CloudLibraryRoot: "/Media", LocalSTRMRoot: t.TempDir()})
	if err != nil {
		t.Fatal(err)
	}
	deps.Executor = pipeline.NewExecutor(f, uncertainReceive{f}, pan115.NewCoordinator(0, nil), paths, NewSQLiteIntentStore(o.store), nil, nil, nil)
	deps.AccountBinding = "account"
	o.SetDelivery(deps)
	if runReview(t, o, reviewShare) == nil {
		t.Fatal("unknown receive reported success")
	}
	ctx := context.Background()
	var tr, ord, version, task string
	if err := o.store.Runtime.ReadDB().QueryRow(`SELECT t.id,a.id,t.updated_at,a.updated_at FROM transfer_execution t JOIN order_transfer_link l ON t.id=l.transfer_id JOIN acquisition_order a ON a.id=l.order_id WHERE t.state='unknown_remote'`).Scan(&tr, &ord, &version, &task); err != nil {
		t.Fatal(err)
	}
	deps.AccountBinding = "other"
	o.SetDelivery(deps)
	if _, err := o.RecheckTransfer(ctx, ord, tr, version); err == nil || len(f.listedDirs) != 0 {
		t.Fatal("account mismatch read")
	}
	deps.AccountBinding = "account"
	o.SetDelivery(deps)
	if _, err := o.RecheckTransfer(ctx, ord, tr, version); err != nil {
		t.Fatal(err)
	}
	if err := o.ConfirmFile(ctx, ord, tr, version, task, "99"); err == nil {
		t.Fatal("stale version accepted")
	}
	if err := o.store.Runtime.ReadDB().QueryRow("SELECT updated_at FROM transfer_execution WHERE id=?", tr).Scan(&version); err != nil {
		t.Fatal(err)
	}
	if err := o.ConfirmFile(ctx, ord, tr, version, task, "fake"); err == nil {
		t.Fatal("invented file accepted")
	}
	if err := o.ConfirmFile(ctx, ord, tr, version, task, "99"); err != nil {
		t.Fatal(err)
	}
	if err := o.ConfirmFile(ctx, ord, tr, version, task, "99"); err == nil {
		t.Fatal("duplicate accepted")
	}
	for n := 0; n < 200; n++ {
		var state, msg string
		if err := o.store.Runtime.ReadDB().QueryRow("SELECT status,last_error FROM job_run WHERE job_kind='confirm_file'").Scan(&state, &msg); err != nil {
			t.Fatal(err)
		}
		if state == "failed" {
			t.Fatal(msg)
		}
		if state == "succeeded" {
			f.mu.Lock()
			defer f.mu.Unlock()
			if len(f.acquiredURLs) != 1 || len(f.movedFiles) != 1 || len(f.deletedDirs) != 0 {
				t.Fatal("unexpected effects")
			}
			var count int
			if err := o.store.Runtime.ReadDB().QueryRow("SELECT count(*) FROM acquisition_order WHERE status='succeeded' AND active_lock_key IS NULL").Scan(&count); err != nil || count != 1 {
				t.Fatal(count, err)
			}
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatal("confirmation unfinished")
}
