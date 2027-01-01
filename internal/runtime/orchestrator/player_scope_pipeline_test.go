package orchestrator

import (
	"context"
	"database/sql"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/pansou"
	"automedia/internal/adapter/storage"
	"automedia/internal/pipeline"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/storage/pathmap"
)

func enableFixturePlayer(t *testing.T, o *Orchestrator) {
	t.Helper()
	if e := o.store.Core.Write(context.Background(), func(ctx context.Context, tx *sql.Tx) error {
		_, e := tx.ExecContext(ctx, `UPDATE subscription SET season_number=1,updated_at='fixture' WHERE id='sub';
 INSERT INTO player_principal(id,username,salt,verifier,created_at) VALUES('fake-player','fake-player',zeroblob(16),zeroblob(32),'fixture');
 INSERT INTO player_subscription_origin(subscription_id,principal_id) VALUES('sub','fake-player');
 INSERT INTO app_config(section,key,value_json,updated_at) VALUES('player_subscriptions','protocol_v1','{"enabled":true,"autoFollow":true}','fixture');`)
		return e
	}); e != nil {
		t.Fatal(e)
	}
}

type playerCancellationProvider struct {
	*fakeStorageAcquirer
	cancelOnce sync.Once
	cancel     func()
	boundary   string
}

func (p *playerCancellationProvider) EnsureDir(ctx context.Context, path string) (string, error) {
	id, e := p.fakeStorageAcquirer.EnsureDir(ctx, path)
	if e == nil && ((p.boundary == "formal" && strings.HasPrefix(path, "/Media/")) || (p.boundary == "temp" && strings.HasPrefix(path, "/Temp/"))) {
		p.cancelOnce.Do(p.cancel)
	}
	return id, e
}
func (p *playerCancellationProvider) ListRecursive(ctx context.Context, dir string) ([]storage.RemoteFile, error) {
	v, e := p.fakeStorageAcquirer.ListRecursive(ctx, dir)
	if e == nil && p.boundary == "list" {
		p.cancelOnce.Do(p.cancel)
	}
	return v, e
}
func TestPlayerPipelineGenerationAfterAcquireAndBeforeMove(t *testing.T) {
	for _, boundary := range []string{"temp", "list", "formal"} {
		t.Run(boundary, func(t *testing.T) {
			o, f := setupDelivery(t)
			enableFixturePlayer(t, o)
			paths, e := pathmap.NewResolver(pathmap.Config{CloudLibraryRoot: "/Media", CloudTempRoot: "/Temp", CloudRecycleRoot: "/Recycle", LocalSTRMRoot: t.TempDir()})
			if e != nil {
				t.Fatal(e)
			}
			var cancelled atomic.Bool
			p := &playerCancellationProvider{fakeStorageAcquirer: f, boundary: boundary, cancel: func() {
				e := o.store.Core.Write(context.Background(), func(ctx context.Context, tx *sql.Tx) error {
					_, e := tx.ExecContext(ctx, `UPDATE player_subscription_origin SET player_write=1,self_cancelled=1 WHERE subscription_id='sub';
     UPDATE subscription SET status='archived',updated_at='same' WHERE id='sub';
     UPDATE player_subscription_origin SET player_write=1,self_cancelled=0 WHERE subscription_id='sub';
     UPDATE subscription SET status='active',updated_at='same' WHERE id='sub';
     UPDATE player_subscription_origin SET player_write=0 WHERE subscription_id='sub';`)
					return e
				})
				if e != nil {
					t.Error(e)
				}
				cancelled.Store(true)
			}}
			o.SetDelivery(DeliveryDeps{Executor: pipeline.NewExecutor(p, p, pan115.NewCoordinator(time.Millisecond, nil), paths, NewSQLiteIntentStore(o.store), nil, nil, nil), PlayBaseURL: "http://localhost/play", AccountBinding: "fixture-account"})
			scope := orderScope{selected: &pansou.ResourceHit{Link: "code115://fixture", LinkType: "pan115_share"}}
			id, e := o.enqueue(context.Background(), "sub", jobcenter.LaneExpress, "manual", scope)
			if e != nil {
				t.Fatal(e)
			}
			st := awaitRun(t, o, id, nil)
			if !cancelled.Load() || st != "cancelled" {
				t.Fatalf("expected cancellation at %s: %v %s", boundary, cancelled.Load(), st)
			}
			f.mu.Lock()
			acq, moves, deletes := len(f.acquiredURLs), len(f.movedFiles), len(f.deletedDirs)
			f.mu.Unlock()
			if moves != 0 || deletes != 0 {
				t.Fatal("stale worker moved/cleaned", moves, deletes)
			}
			var unknown int
			if e = o.store.Runtime.ReadDB().QueryRow("SELECT count(*) FROM transfer_execution WHERE state='unknown_remote'").Scan(&unknown); e != nil {
				t.Fatal(e)
			}
			if boundary == "temp" {
				if acq != 0 || unknown != 0 {
					t.Fatalf("unsubmitted transfer: acquire=%d unknown=%d", acq, unknown)
				}
			} else {
				if acq != 1 || unknown != 1 {
					t.Fatalf("accepted transfer lost uncertainty: acquire=%d unknown=%d", acq, unknown)
				}
				var held int
				if e = o.store.Runtime.ReadDB().QueryRow("SELECT count(*) FROM acquisition_order WHERE failure_code='unknown_remote' AND status='waiting_user'").Scan(&held); e != nil || held != 1 {
					t.Fatal(held, e)
				}
				// Even an old queued reservation must not silently regain permission or
				// lose its unknown transfer hold when requeued after restoration.
				var ord string
				if e = o.store.Runtime.ReadDB().QueryRow("SELECT id FROM acquisition_order WHERE failure_code='unknown_remote'").Scan(&ord); e != nil {
					t.Fatal(e)
				}
				if e = o.store.Runtime.Write(context.Background(), func(c context.Context, tx *sql.Tx) error {
					_, e := tx.ExecContext(c, `UPDATE acquisition_order SET status='queued' WHERE id=?`, ord)
					return e
				}); e != nil {
					t.Fatal(e)
				}
				if _, e = o.EnqueueOrder(context.Background(), "sub", ord, "tv:1:S01E01", "manual_retry", jobcenter.LaneExpress); e == nil {
					t.Fatal("stale reserved order regained authorization")
				}
				if e = o.store.Runtime.ReadDB().QueryRow("SELECT count(*) FROM acquisition_order WHERE status='waiting_user' AND failure_code='unknown_remote'").Scan(&held); e != nil || held != 1 {
					t.Fatal("unknown hold lost", held, e)
				}
				// Simulate an old migrated reservation without the new
				// generation binding. Its exact player-owned subscription
				// provenance is still proof enough to retain UNKNOWN_REMOTE.
				if e = o.store.Runtime.Write(context.Background(), func(c context.Context, tx *sql.Tx) error {
					if _, e := tx.ExecContext(c, `DELETE FROM player_order_authorization WHERE order_id=?`, ord); e != nil {
						return e
					}
					_, e := tx.ExecContext(c, `UPDATE acquisition_order SET status='queued' WHERE id=?`, ord)
					return e
				}); e != nil {
					t.Fatal(e)
				}
				if _, e = o.EnqueueOrder(context.Background(), "sub", ord, "tv:1:S01E01", "manual_retry", jobcenter.LaneExpress); e == nil {
					t.Fatal("unbound historical player reservation gained authority")
				}
				if e = o.store.Runtime.ReadDB().QueryRow("SELECT count(*) FROM acquisition_order WHERE status='waiting_user' AND failure_code='unknown_remote'").Scan(&held); e != nil || held != 1 {
					t.Fatal("unbound unknown hold lost", held, e)
				}
				// A fresh generation does not get permission to re-submit the prior
				// uncertain transfer: existing unresolved order remains protected.
				id, e = o.enqueue(context.Background(), "sub", jobcenter.LaneExpress, "manual", scope)
				if e != nil {
					t.Fatal(e)
				}
				_ = awaitRun(t, o, id, nil)
				f.mu.Lock()
				n := len(f.acquiredURLs)
				f.mu.Unlock()
				if n != 1 {
					t.Fatal("duplicate transfer under new generation", n)
				}
			}
		})
	}
}
