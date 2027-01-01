package orchestrator

import (
	"automedia/internal/adapter/storage"
	"automedia/internal/adapter/strm"
	"automedia/internal/identity"
	"context"
	"crypto/sha256"
	"database/sql"
	"errors"
	"fmt"
	"path"
	"path/filepath"
	"strings"
	"sync"

	"automedia/internal/adapter/pan115"
	"automedia/internal/pipeline"
	"automedia/internal/storage/pathmap"
	"os"
	"testing"
)

func TestWave6ExistingUnregisteredSTRMNeverReplaced(t *testing.T) {
	root := t.TempDir()
	paths, e := pathmap.NewResolver(pathmap.Config{CloudLibraryRoot: "/Media", CloudTempRoot: "/Temp", CloudRecycleRoot: "/Recycle", LocalSTRMRoot: root})
	if e != nil {
		t.Fatal(e)
	}
	var path string
	for i := 0; i < 2; i++ {
		o, f := setupDelivery(t)
		o.SetDelivery(DeliveryDeps{Executor: pipeline.NewExecutor(f, f, pan115.NewCoordinator(0, nil), paths, NewSQLiteIntentStore(o.store), nil, nil, nil), PlayBaseURL: "http://localhost/play", AccountBinding: "test-account"})
		if i == 1 {
			if e := os.WriteFile(path, []byte("PRIVATE ORIGINAL FILE\n"), 0600); e != nil {
				t.Fatal(e)
			}
		}
		err := runReview(t, o, reviewShare)
		if i == 0 {
			if err != nil {
				t.Fatal(err)
			}
			if er := o.store.Core.ReadDB().QueryRow("SELECT strm_path FROM media_asset").Scan(&path); er != nil {
				t.Fatal(er)
			}
		} else {
			after, er := os.ReadFile(path)
			if er != nil {
				t.Fatal(er)
			}
			var n int
			o.store.Core.ReadDB().QueryRow("SELECT COUNT(*) FROM asset_delivery_receipt").Scan(&n)
			if string(after) != "PRIVATE ORIGINAL FILE\n" || err == nil || len(f.acquiredURLs)+len(f.movedFiles)+len(f.deletedDirs)+n != 0 {
				t.Fatalf("user file overwritten: err=%v fake moves=%d receipts=%d", err, len(f.movedFiles), n)
			}
		}
	}
}
func TestWave6DuplicateDeliveryEvent(t *testing.T) {
	o, _ := setupDelivery(t)
	if e := runReview(t, o, reviewShare); e != nil {
		t.Fatal(e)
	}
	var d pipeline.DeliveredEpisode
	var tr, work, account string
	if e := o.store.Core.ReadDB().QueryRow("select work_id,episode_id,order_id,transfer_id,account_binding,remote_id,remote_path,strm_path,strm_digest from asset_delivery_receipt").Scan(&work, &d.CanonicalEpisodeID, &d.OrderID, &tr, &account, &d.RemoteID, &d.FormalCloudPath, &d.LocalSTRMPath, &d.STRMDigest); e != nil {
		t.Fatal(e)
	}
	err := o.persistDeliveredAsset(t.Context(), work, tr, account, d)
	var assets, rec int
	if e := o.store.Core.ReadDB().QueryRow("select (select count(*) from media_asset),(select count(*) from asset_delivery_receipt)").Scan(&assets, &rec); e != nil {
		t.Fatal(e)
	}
	if err != nil || assets != 1 || rec != 1 {
		t.Fatalf("same delivery callback replay err=%v active asset rows=%d receipts=%d", err, assets, rec)
	}
}

// Introduce a user-written file after transfer acceptance, or during the
// simulated remote move. Neither race may overwrite it, publish a receipt, or
// allow a retry/cleanup of an ambiguous transfer.
type destinationRaceProvider struct {
	*fakeStorageAcquirer
	target string
	atMove bool
}

func (f *destinationRaceProvider) write() error {
	if err := os.MkdirAll(filepath.Dir(f.target), 0700); err != nil {
		return err
	}
	return os.WriteFile(f.target, []byte("user file created concurrently"), 0600)
}
func (f *destinationRaceProvider) ListRecursive(ctx context.Context, dir string) ([]storage.RemoteFile, error) {
	if !f.atMove {
		if err := f.write(); err != nil {
			return nil, err
		}
	}
	return f.fakeStorageAcquirer.ListRecursive(ctx, dir)
}
func (f *destinationRaceProvider) MoveAndRename(ctx context.Context, id, dir, name string) error {
	if err := f.fakeStorageAcquirer.MoveAndRename(ctx, id, dir, name); err != nil {
		return err
	}
	if f.atMove {
		return f.write()
	}
	return nil
}

func TestWave7LateSTRMCollisionNeverReacquiresOrCleans(t *testing.T) {
	for _, atMove := range []bool{false, true} {
		t.Run(fmt.Sprintf("during_move=%v", atMove), func(t *testing.T) {
			o, f := setupDelivery(t)
			root := t.TempDir()
			paths, err := pathmap.NewResolver(pathmap.Config{CloudLibraryRoot: "/Media", CloudTempRoot: "/Temp", LocalSTRMRoot: root})
			if err != nil {
				t.Fatal(err)
			}
			// Obtain the exact deterministic destination through the production
			// path resolver; no real media or provider is involved.
			w := identity.WorkContext{WorkID: "tv:1", Title: "测试剧", PrimaryTMDBID: 1}
			layout, err := o.workLayout(t.Context(), w, "tv", "", 2022, "/Media", o.getDelivery().Executor)
			if err != nil {
				t.Fatal(err)
			}
			target, err := paths.DeliverySTRM(path.Join(layout.dir, "Season 1", buildFormalBaseName(w.Title, 2022, "tv", 1, 1)+".mkv"), layout.localTMDB)
			if err != nil {
				t.Fatal(err)
			}
			race := &destinationRaceProvider{fakeStorageAcquirer: f, target: target, atMove: atMove}
			o.SetDelivery(DeliveryDeps{Executor: pipeline.NewExecutor(race, race, pan115.NewCoordinator(0, nil), paths, NewSQLiteIntentStore(o.store), nil, nil, nil), PlayBaseURL: "http://localhost/play", AccountBinding: "fixture"})
			if err := runReview(t, o, reviewShare); err == nil {
				t.Fatal("ambiguous transfer reported success")
			}
			_ = runReview(t, o, "code115://another")
			raw, err := os.ReadFile(target)
			if err != nil || string(raw) != "user file created concurrently" {
				t.Fatal("user STRM modified", string(raw), err)
			}
			wantMove := 0
			if atMove {
				wantMove = 1
			}
			if len(f.acquiredURLs) != 1 || len(f.deletedDirs) != 0 || len(f.movedFiles) != wantMove {
				t.Fatalf("provider effects acquire=%v move=%v cleanup=%v", f.acquiredURLs, f.movedFiles, f.deletedDirs)
			}
			var transfers, orders, assets int
			if err := o.store.Runtime.ReadDB().QueryRow("SELECT count(*) FROM transfer_execution WHERE state='unknown_remote'").Scan(&transfers); err != nil {
				t.Fatal(err)
			}
			if err := o.store.Runtime.ReadDB().QueryRow("SELECT count(*) FROM acquisition_order WHERE status='waiting_user' AND failure_code='unknown_remote' AND active_lock_key IS NOT NULL").Scan(&orders); err != nil {
				t.Fatal(err)
			}
			if err := o.store.Core.ReadDB().QueryRow("SELECT (SELECT count(*) FROM media_asset)+(SELECT count(*) FROM asset_delivery_receipt)").Scan(&assets); err != nil {
				t.Fatal(err)
			}
			if transfers != 1 || orders != 1 || assets != 0 {
				t.Fatal(transfers, orders, assets)
			}
		})
	}
}

func TestWave7ConcurrentReceiptReplayAndConflicts(t *testing.T) {
	o, _ := setupDelivery(t)
	if err := runReview(t, o, reviewShare); err != nil {
		t.Fatal(err)
	}
	var d pipeline.DeliveredEpisode
	var tr, work, account string
	if err := o.store.Core.ReadDB().QueryRow("SELECT work_id,episode_id,order_id,transfer_id,account_binding,remote_id,remote_path,strm_path,strm_digest FROM asset_delivery_receipt").Scan(&work, &d.CanonicalEpisodeID, &d.OrderID, &tr, &account, &d.RemoteID, &d.FormalCloudPath, &d.LocalSTRMPath, &d.STRMDigest); err != nil {
		t.Fatal(err)
	}
	var wg sync.WaitGroup
	for i := 0; i < 20; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			copyD := d
			if i%2 != 0 {
				copyD.RemoteID = "wrong"
			}
			err := o.persistDeliveredAsset(t.Context(), work, tr, account, copyD)
			if i%2 == 0 && err != nil || i%2 != 0 && !errors.Is(err, errDeliveryReceiptConflict) {
				t.Errorf("unexpected replay result %d: %v", i, err)
			}
		}(i)
	}
	wg.Wait()
	for _, variant := range []struct {
		transfer, account string
		d                 pipeline.DeliveredEpisode
	}{
		{tr, "different", d},
		{"different", account, d},
		{tr, account, func() pipeline.DeliveredEpisode { x := d; x.STRMDigest = strings.Repeat("a", 64); return x }()},
		{tr, account, func() pipeline.DeliveredEpisode { x := d; x.OrderID = "new"; return x }()},
		{"new", account, func() pipeline.DeliveredEpisode { x := d; x.OrderID = "new"; return x }()},
	} {
		if err := o.persistDeliveredAsset(t.Context(), work, variant.transfer, variant.account, variant.d); !errors.Is(err, errDeliveryReceiptConflict) {
			t.Fatal("conflict accepted", err)
		}
	}
	var n int
	if err := o.store.Core.ReadDB().QueryRow("SELECT (SELECT count(*) FROM media_asset)+(SELECT count(*) FROM asset_delivery_receipt)").Scan(&n); err != nil || n != 2 {
		t.Fatal("duplicate asset/receipt", n, err)
	}
	// Simulate a row deleted later. Immutable history survives; replay must
	// not manufacture a current asset from that history.
	if err := o.store.Core.Write(t.Context(), func(c context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(c, "DELETE FROM media_asset")
		return err
	}); err != nil {
		t.Fatal(err)
	}
	if err := o.persistDeliveredAsset(t.Context(), work, tr, account, d); !errors.Is(err, errDeliveryReceiptConflict) {
		t.Fatal("reanimated historical receipt", err)
	}
	// Historical duplicate receipt rows from the old callback bug stay intact
	// and must not be arbitrarily chosen or silently deleted.
	if err := o.store.Core.Write(t.Context(), func(c context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(c, `INSERT INTO asset_delivery_receipt SELECT 'legacy-duplicate',work_id,episode_id,order_id,transfer_id,provider,account_binding,remote_id,remote_path,strm_path,strm_digest,created_at FROM asset_delivery_receipt`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	if err := o.persistDeliveredAsset(t.Context(), work, tr, account, d); !errors.Is(err, errDeliveryReceiptConflict) {
		t.Fatal("ambiguous legacy duplicate treated as valid", err)
	}
	if err := o.store.Core.ReadDB().QueryRow("SELECT (SELECT count(*) FROM media_asset)+(SELECT count(*) FROM asset_delivery_receipt)").Scan(&n); err != nil || n != 2 {
		t.Fatal("legacy history changed", n, err)
	}
}

func TestWave7FirstConcurrentDeliveriesOneImmutableWinner(t *testing.T) {
	o, _ := setupDelivery(t)
	root := t.TempDir()
	a := pipeline.DeliveredEpisode{OrderID: "same-order", CanonicalEpisodeID: "tv:1:S01E01", RemoteID: "a", FormalCloudPath: "/Media/a.mkv", LocalSTRMPath: filepath.Join(root, "a.strm")}
	b := a
	b.RemoteID = "b"
	b.FormalCloudPath = "/Media/b.mkv"
	b.LocalSTRMPath = filepath.Join(root, "b.strm")
	for _, d := range []*pipeline.DeliveredEpisode{&a, &b} {
		var err error
		d.STRMDigest, err = strm.WriteNewWithDigest(root, d.LocalSTRMPath, "fixture-"+d.RemoteID)
		if err != nil {
			t.Fatal(err)
		}
	}
	start := make(chan struct{})
	type result struct {
		remote string
		err    error
	}
	out := make(chan result, 2)
	for _, d := range []pipeline.DeliveredEpisode{a, b} {
		go func(d pipeline.DeliveredEpisode) {
			<-start
			out <- result{d.RemoteID, o.persistDeliveredAsset(t.Context(), "tv:1", "tr", "fixture", d)}
		}(d)
	}
	close(start)
	winner := ""
	for range 2 {
		r := <-out
		if r.err == nil {
			if winner != "" {
				t.Fatal("multiple accepted deliveries")
			}
			winner = r.remote
		} else if !errors.Is(r.err, errDeliveryReceiptConflict) {
			t.Fatal(r.err)
		}
	}
	var remote, digest, local string
	var n int
	if err := o.store.Core.ReadDB().QueryRow("SELECT (SELECT count(*) FROM media_asset)+(SELECT count(*) FROM asset_delivery_receipt),remote_id,strm_digest,strm_path FROM asset_delivery_receipt").Scan(&n, &remote, &digest, &local); err != nil || n != 2 || winner == "" || remote != winner {
		t.Fatal("ownership/receipt winner mismatch", n, remote, winner, err)
	}
	if content, err := os.ReadFile(local); err != nil || digest != fmt.Sprintf("%x", sha256.Sum256(content)) {
		t.Fatal("wrong winning Digest", err)
	}
	// Both candidate files were published by the isolated writer; don't
	// remove the rejected candidate, which requires local review.
	for _, d := range []pipeline.DeliveredEpisode{a, b} {
		if _, err := os.Stat(d.LocalSTRMPath); err != nil {
			t.Fatal("unexpected cleanup", err)
		}
	}
}
