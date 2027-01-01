package playerguard_test

import (
	"context"
	"database/sql"
	"errors"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"automedia/internal/adapter/operationgate"
	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/storage"
	"automedia/internal/runtime/playerguard"
	"automedia/internal/storage/db"
)

func fixture(t *testing.T) *db.DualStore {
	t.Helper()
	ds, e := db.OpenDualStore(context.Background(), t.TempDir())
	if e != nil {
		t.Fatal(e)
	}
	t.Cleanup(func() { ds.Close(context.Background()) })
	change := `INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:11','tv',11,'fixture','1'),('tv:12','tv',12,'other','1');
 INSERT INTO subscription(id,work_id,season_number,status,created_at,updated_at) VALUES('sub','tv:11',1,'active','1','1'),('other','tv:12',1,'active','1','1');
 INSERT INTO player_principal(id,username,salt,verifier,created_at) VALUES('p','player-test',zeroblob(16),zeroblob(32),'1');
 INSERT INTO player_subscription_origin(subscription_id,principal_id) VALUES('sub','p');
 INSERT INTO app_config(section,key,value_json,updated_at) VALUES('player_subscriptions','protocol_v1','{"enabled":true,"autoFollow":true}','1');`
	coreWrite(t, ds, change)
	return ds
}
func coreWrite(t *testing.T, ds *db.DualStore, q string) {
	t.Helper()
	c, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	if e := ds.Core.Write(c, func(ctx context.Context, tx *sql.Tx) error { _, e := tx.ExecContext(ctx, q); return e }); e != nil {
		t.Fatal(e)
	}
}
func bound(t *testing.T, ds *db.DualStore) context.Context {
	t.Helper()
	ctx := context.Background()
	a, e := playerguard.Capture(ctx, ds.Core, "sub")
	if e != nil || a == nil {
		t.Fatal(a, e)
	}
	ctx, e = playerguard.Bind(ctx, ds.Core, "sub", a)
	if e != nil {
		t.Fatal(e)
	}
	return operationgate.WithReference(ctx, operationgate.Reference{JobID: "fixturejob", TransferID: "fixturetransfer"})
}
func count(t *testing.T, ds *db.DualStore, q string, want int) {
	t.Helper()
	var got int
	if e := ds.Core.ReadDB().QueryRow(q).Scan(&got); e != nil || got != want {
		t.Fatalf("%s: %d want %d (%v)", q, got, want, e)
	}
}

const cancelRestore = `UPDATE player_subscription_origin SET player_write=1,self_cancelled=1 WHERE subscription_id='sub';
 UPDATE subscription SET status='archived',updated_at='same' WHERE id='sub';
 UPDATE player_subscription_origin SET player_write=0 WHERE subscription_id='sub';
 UPDATE player_subscription_origin SET player_write=1,self_cancelled=0 WHERE subscription_id='sub';
 UPDATE subscription SET status='active',updated_at='same' WHERE id='sub';
 UPDATE player_subscription_origin SET player_write=0 WHERE subscription_id='sub';`

func TestActualMoveAdmissionDoesNotLockCoreAndStopsNextRename(t *testing.T) {
	ds := fixture(t)
	ctx := bound(t, ds)
	entering, release := make(chan struct{}), make(chan struct{})
	var moves, renames atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/files/move":
			if moves.Add(1) == 1 {
				close(entering)
				<-release
			}
		case "/files/edit":
			renames.Add(1)
		default:
			t.Errorf("unexpected mock endpoint %s", r.URL.Path)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"state":true}`))
	}))
	defer srv.Close()
	client := pan115.NewClient(pan115.ClientConfig{WebAPIBase: srv.URL, HTTPClient: srv.Client()}, pan115.NewCoordinator(time.Millisecond, nil))
	done := make(chan error, 1)
	go func() { done <- client.MoveAndRename(ctx, "synthetic", "formal", "fixture.mkv") }()
	select {
	case <-entering:
	case <-time.After(5 * time.Second):
		close(release)
		t.Fatal("write not admitted")
	}
	// Both unrelated core write and authorized cancellation complete while the
	// original remote HTTP request is waiting for a response.
	coreWrite(t, ds, `UPDATE subscription SET status='paused' WHERE id='other'`)
	coreWrite(t, ds, cancelRestore)
	count(t, ds, "SELECT count(*) FROM player_operation_admission WHERE revoked=1 AND returned_at IS NULL AND job_id='fixturejob' AND transfer_id='fixturetransfer'", 1)
	close(release)
	if e := <-done; !errors.Is(e, operationgate.ErrRevoked) {
		t.Fatalf("rename not fenced: %v", e)
	}
	if moves.Load() != 1 || renames.Load() != 0 {
		t.Fatal(moves.Load(), renames.Load())
	}
	count(t, ds, "SELECT count(*) FROM player_operation_admission WHERE revoked=1 AND returned_at IS NOT NULL", 1)
	if e := client.MoveAndRename(bound(t, ds), "different-fixture", "formal", "fresh.mkv"); e != nil {
		t.Fatal(e)
	}
	if moves.Load() != 2 || renames.Load() != 1 {
		t.Fatal(moves.Load(), renames.Load())
	}
	count(t, ds, "SELECT count(*) FROM player_operation_admission WHERE revoked=0 AND returned_at IS NOT NULL", 2)
}
func TestActualReceiveDeniedAfterReadOrBeforeSend(t *testing.T) {
	for _, which := range []string{"during_snapshot", "immediately_before_receive"} {
		t.Run(which, func(t *testing.T) {
			ds := fixture(t)
			ctx := bound(t, ds)
			entered, release := make(chan struct{}), make(chan struct{})
			var receive atomic.Int32
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				if r.URL.Path == "/share/snap" {
					if which == "during_snapshot" {
						close(entered)
						<-release
					}
					_, _ = w.Write([]byte(`{"state":true,"data":{"list":[{"fid":"fixture","n":"EP01.mkv"}]}}`))
					return
				}
				if r.URL.Path == "/share/receive" {
					receive.Add(1)
				}
				_, _ = w.Write([]byte(`{"state":true}`))
			}))
			defer srv.Close()
			client := pan115.NewClient(pan115.ClientConfig{WebAPIBase: srv.URL, HTTPClient: srv.Client()}, pan115.NewCoordinator(time.Millisecond, nil))
			done := make(chan error, 1)
			go func() {
				_, e := client.Acquire(ctx, storage.AcquireRequest{Mode: storage.AcquireShareReceive, SourceURL: "code115://fixture", TargetDirID: "target", BeforeReceive: func(context.Context) error {
					if which == "immediately_before_receive" {
						close(entered)
						<-release
					}
					return nil
				}})
				done <- e
			}()
			select {
			case <-entered:
			case <-time.After(5 * time.Second):
				close(release)
				t.Fatal("mock boundary not reached")
			}
			coreWrite(t, ds, cancelRestore)
			close(release)
			e := <-done
			if !errors.Is(e, operationgate.ErrRevoked) || !errors.Is(e, pan115.ErrSharePreflight) || receive.Load() != 0 {
				t.Fatalf("unexpected %v; receives=%d", e, receive.Load())
			}
			count(t, ds, "SELECT count(*) FROM player_operation_admission", 0)
		})
	}
}
func TestPlayerEpochNoABAAndIndependentAuthority(t *testing.T) {
	for _, change := range []string{
		cancelRestore,
		"UPDATE player_principal SET generation=generation+1 WHERE id='p'",
		"UPDATE app_config SET value_json='{\"enabled\":false}' WHERE section='player_subscriptions';UPDATE player_authorization_revision SET generation=generation+1;UPDATE app_config SET value_json='{\"enabled\":true,\"autoFollow\":true}' WHERE section='player_subscriptions';UPDATE player_authorization_revision SET generation=generation+1",
		"UPDATE subscription SET updated_at='same' WHERE id='sub'", // management adoption
		"DELETE FROM player_subscription_origin WHERE subscription_id='sub';INSERT INTO player_subscription_origin(subscription_id,principal_id) VALUES('sub','p')",
	} {
		t.Run(change[:min(35, len(change))], func(t *testing.T) {
			ds := fixture(t)
			ctx := bound(t, ds)
			coreWrite(t, ds, "UPDATE subscription SET status='paused' WHERE id='other'")
			if e := operationgate.Check(ctx); e != nil {
				t.Fatal("unrelated subscription affected", e)
			}
			coreWrite(t, ds, change)
			if e := operationgate.Check(ctx); !errors.Is(e, operationgate.ErrRevoked) {
				t.Fatal("stale token remains active", e)
			}
			if r, e := operationgate.Admit(ctx, true); e == nil {
				r()
				t.Fatal("stale write admitted")
			}
		})
	}
}
