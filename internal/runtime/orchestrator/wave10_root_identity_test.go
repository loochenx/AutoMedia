package orchestrator

import (
	"automedia/internal/adapter/storage"
	"context"
	"database/sql"
	"database/sql/driver"
	"fmt"
	"modernc.org/sqlite"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"automedia/internal/adapter/pan115"
	"automedia/internal/pipeline"
	"automedia/internal/storage/pathmap"
)

type r9RootSwitchProvider struct {
	*fakeStorageAcquirer
	root           string
	newRootSymlink bool
}

func (p *r9RootSwitchProvider) MoveAndRename(ctx context.Context, id, dir, name string) error {
	if err := p.fakeStorageAcquirer.MoveAndRename(ctx, id, dir, name); err != nil {
		return err
	}
	if err := os.Rename(p.root, p.root+".previous"); err != nil {
		return err
	}
	if p.newRootSymlink {
		dest := p.root + ".other"
		if err := os.Mkdir(dest, 0700); err != nil {
			return err
		}
		return os.Symlink(dest, p.root)
	}
	return os.Mkdir(p.root, 0700)
}

func TestWave9RootReplacedBetweenRemoteMoveAndSTRMPublication(t *testing.T) {
	for _, symlink := range []bool{false, true} {
		name := "directory"
		if symlink {
			name = "symlink"
		}
		t.Run(name, func(t *testing.T) {
			o, f := setupDelivery(t)
			root := filepath.Join(t.TempDir(), "nas")
			if err := os.Mkdir(root, 0700); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(root, "mount-witness"), []byte("original root"), 0600); err != nil {
				t.Fatal(err)
			}
			paths, err := pathmap.NewResolver(pathmap.Config{CloudLibraryRoot: "/Media", CloudTempRoot: "/Temp", CloudRecycleRoot: "/Recycle", LocalSTRMRoot: root})
			if err != nil {
				t.Fatal(err)
			}
			p := &r9RootSwitchProvider{fakeStorageAcquirer: f, root: root, newRootSymlink: symlink}
			o.SetDelivery(DeliveryDeps{Executor: pipeline.NewExecutor(p, p, pan115.NewCoordinator(0, nil), paths, NewSQLiteIntentStore(o.store), nil, nil, nil), PlayBaseURL: "http://localhost/play", AccountBinding: "test"})
			err = runReview(t, o, reviewShare)
			var n, unknown int
			if e := o.store.Core.ReadDB().QueryRow("select count(*) from asset_delivery_receipt").Scan(&n); e != nil {
				t.Fatal(e)
			}
			if e := o.store.Runtime.ReadDB().QueryRow("select count(*) from transfer_execution where state='unknown_remote'").Scan(&unknown); e != nil {
				t.Fatal(e)
			}
			_ = runReview(t, o, "code115://alternate")
			if err == nil || n != 0 || unknown != 1 || len(f.acquiredURLs) != 1 || len(f.movedFiles) != 1 || len(f.deletedDirs) != 0 {
				t.Fatalf("root swapped during simulated MoveAndRename; err=%v, receipts=%d, unknown=%d, moves=%d, cleanup=%d", err, n, unknown, len(f.movedFiles), len(f.deletedDirs))
			}
			if countSTRM(t, root+".previous") != 0 {
				t.Fatal("wrote into displaced root")
			}
			if symlink {
				if countSTRM(t, root+".other") != 0 {
					t.Fatal("wrote into symlink target")
				}
			} else if countSTRM(t, root) != 0 {
				t.Fatal("wrote into replacement root")
			}
		})
	}
}

func countSTRM(t *testing.T, root string) int {
	t.Helper()
	n := 0
	if err := filepath.WalkDir(root, func(p string, d os.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if strings.HasSuffix(p, ".strm") {
			n++
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	return n
}

func replaceFixtureRoot(root string) error {
	if err := os.Rename(root, root+".previous"); err != nil {
		return err
	}
	return os.Mkdir(root, 0700)
}

type rootWindowProvider struct {
	*fakeStorageAcquirer
	root, window string
	onMove       func()
}

func (p *rootWindowProvider) EnsureDir(ctx context.Context, path string) (string, error) {
	id, err := p.fakeStorageAcquirer.EnsureDir(ctx, path)
	if err != nil {
		return "", err
	}
	if p.window == "prepare" && strings.Contains(path, "_am_job_") {
		err = replaceFixtureRoot(p.root)
	}
	return id, err
}
func (p *rootWindowProvider) Acquire(ctx context.Context, req storage.AcquireRequest) (storage.AcquireResult, error) {
	if p.window == "before_receive" {
		if err := replaceFixtureRoot(p.root); err != nil {
			return storage.AcquireResult{}, err
		}
		if err := req.BeforeReceive(ctx); err != nil {
			return storage.AcquireResult{}, fmt.Errorf("%w: %w", pan115.ErrSharePreflight, err)
		}
	}
	r, err := p.fakeStorageAcquirer.Acquire(ctx, req)
	if err == nil && p.window == "accepted" {
		err = replaceFixtureRoot(p.root)
	}
	return r, err
}
func (p *rootWindowProvider) MoveAndRename(ctx context.Context, id, dir, name string) error {
	err := p.fakeStorageAcquirer.MoveAndRename(ctx, id, dir, name)
	if err == nil && p.window == "second_move" && id == "two" {
		err = replaceFixtureRoot(p.root)
	}
	if err == nil && p.onMove != nil {
		p.onMove()
	}
	return err
}

type rootSwapEmby struct{ root string }

func (e rootSwapEmby) RefreshPath(context.Context, string) error { return replaceFixtureRoot(e.root) }

func TestWave10RootSwitchAtPrepareReceiveAndAfterSTRM(t *testing.T) {
	for _, window := range []string{"prepare", "before_receive", "accepted", "after_strm", "config"} {
		t.Run(window, func(t *testing.T) {
			o, f := setupDelivery(t)
			root := filepath.Join(t.TempDir(), "nas")
			if err := os.Mkdir(root, 0700); err != nil {
				t.Fatal(err)
			}
			paths, err := pathmap.NewResolver(pathmap.Config{CloudLibraryRoot: "/Media", CloudTempRoot: "/Temp", LocalSTRMRoot: root})
			if err != nil {
				t.Fatal(err)
			}
			p := &rootWindowProvider{fakeStorageAcquirer: f, root: root, window: window}
			var emby pipeline.EmbyRefresher
			if window == "after_strm" {
				emby = rootSwapEmby{root}
			}
			deps := DeliveryDeps{Executor: pipeline.NewExecutor(p, p, pan115.NewCoordinator(0, nil), paths, NewSQLiteIntentStore(o.store), nil, emby, nil), PlayBaseURL: "http://localhost/play", AccountBinding: "test"}
			o.SetDelivery(deps)
			if window == "config" {
				p.onMove = func() {
					changed := deps
					changed.Executor = pipeline.NewExecutor(f, f, pan115.NewCoordinator(0, nil), paths, NewSQLiteIntentStore(o.store), nil, nil, nil)
					o.SetDelivery(changed)
				}
			}
			if err := runReview(t, o, reviewShare); err == nil {
				t.Fatal("root change reported success")
			}
			_ = runReview(t, o, "code115://another")
			var assets, unknown, success int
			if err := o.store.Core.ReadDB().QueryRow("SELECT (SELECT count(*) FROM media_asset)+(SELECT count(*) FROM asset_delivery_receipt)").Scan(&assets); err != nil {
				t.Fatal(err)
			}
			if err := o.store.Runtime.ReadDB().QueryRow("SELECT count(*) FROM transfer_execution WHERE state='unknown_remote'").Scan(&unknown); err != nil {
				t.Fatal(err)
			}
			if err := o.store.Runtime.ReadDB().QueryRow("SELECT count(*) FROM acquisition_order WHERE status='succeeded'").Scan(&success); err != nil {
				t.Fatal(err)
			}
			acquires, moves, wantUnknown := 0, 0, 0
			if window == "accepted" {
				acquires, wantUnknown = 1, 1
			}
			if window == "after_strm" || window == "config" {
				acquires, moves, wantUnknown = 1, 1, 1
			}
			if len(f.acquiredURLs) != acquires || len(f.movedFiles) != moves || len(f.deletedDirs) != 0 || assets != 0 || unknown != wantUnknown || success != 0 {
				t.Fatalf("window=%s acquire=%v move=%v cleanup=%v assets=%d unknown=%d success=%d", window, f.acquiredURLs, f.movedFiles, f.deletedDirs, assets, unknown, success)
			}
			if countSTRM(t, root) != 0 {
				t.Fatal("STRM published to replacement/current wrong root")
			}
			if window == "after_strm" && countSTRM(t, root+".previous") != 1 {
				t.Fatal("real historical written file was destroyed")
			}
		})
	}
}

var registerRootSwitch sync.Once
var registerRootSwitchErr error

func TestWave10RootSwitchInsideReceiptTransactionRollsBackBothRows(t *testing.T) {
	registerRootSwitch.Do(func() {
		registerRootSwitchErr = sqlite.RegisterScalarFunction("fixture_wave10_root_switch", 1, func(_ *sqlite.FunctionContext, args []driver.Value) (driver.Value, error) {
			return int64(1), replaceFixtureRoot(args[0].(string))
		})
	})
	if registerRootSwitchErr != nil {
		t.Fatal(registerRootSwitchErr)
	}
	o, f := setupDelivery(t)
	root := filepath.Join(t.TempDir(), "nas")
	if err := os.Mkdir(root, 0700); err != nil {
		t.Fatal(err)
	}
	paths, err := pathmap.NewResolver(pathmap.Config{CloudLibraryRoot: "/Media", CloudTempRoot: "/Temp", LocalSTRMRoot: root})
	if err != nil {
		t.Fatal(err)
	}
	o.SetDelivery(DeliveryDeps{Executor: pipeline.NewExecutor(f, f, pan115.NewCoordinator(0, nil), paths, NewSQLiteIntentStore(o.store), nil, nil, nil), PlayBaseURL: "http://localhost/play", AccountBinding: "test"})
	// SQLite test-only trigger displaces the root after the INSERT statement.
	// The guard at transaction end must roll both asset and receipt back.
	if err := o.store.Core.Write(t.Context(), func(c context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(c, fmt.Sprintf("CREATE TRIGGER wave10_swap AFTER INSERT ON asset_delivery_receipt BEGIN SELECT fixture_wave10_root_switch('%s'); END", strings.ReplaceAll(root, "'", "''")))
		return err
	}); err != nil {
		t.Fatal(err)
	}
	if err := runReview(t, o, reviewShare); err == nil {
		t.Fatal("root-swapped receipt claimed success")
	}
	_ = runReview(t, o, "code115://another")
	var n, held int
	if err := o.store.Core.ReadDB().QueryRow("SELECT (SELECT count(*) FROM media_asset)+(SELECT count(*) FROM asset_delivery_receipt)").Scan(&n); err != nil {
		t.Fatal(err)
	}
	if err := o.store.Runtime.ReadDB().QueryRow("SELECT count(*) FROM acquisition_order WHERE status='waiting_user' AND failure_code='unknown_remote' AND active_lock_key IS NOT NULL").Scan(&held); err != nil {
		t.Fatal(err)
	}
	if n != 0 || held != 1 || len(f.acquiredURLs) != 1 || len(f.deletedDirs) != 0 || countSTRM(t, root) != 0 || countSTRM(t, root+".previous") != 1 {
		t.Fatal(n, held, f.acquiredURLs, f.deletedDirs)
	}
}

func TestWave10RootLostAfterValidReceiptRemainsHistoricalNotSuccess(t *testing.T) {
	o, f := setupDelivery(t)
	addEpisode(t, o)
	root := filepath.Join(t.TempDir(), "nas")
	if err := os.Mkdir(root, 0700); err != nil {
		t.Fatal(err)
	}
	paths, err := pathmap.NewResolver(pathmap.Config{CloudLibraryRoot: "/Media", CloudTempRoot: "/Temp", LocalSTRMRoot: root})
	if err != nil {
		t.Fatal(err)
	}
	p := &rootWindowProvider{fakeStorageAcquirer: f, root: root, window: "second_move"}
	o.SetDelivery(DeliveryDeps{Executor: pipeline.NewExecutor(p, p, pan115.NewCoordinator(0, nil), paths, NewSQLiteIntentStore(o.store), nil, nil, nil), PlayBaseURL: "http://localhost/play", AccountBinding: "test"})
	if err := runReview(t, o, reviewShare); err == nil {
		t.Fatal("changed root reported success")
	}
	_ = runReview(t, o, "code115://another")
	var receipts, unverified, success, held int
	if err := o.store.Core.ReadDB().QueryRow("SELECT (SELECT count(*) FROM asset_delivery_receipt),(SELECT count(*) FROM media_asset WHERE status='unverified')").Scan(&receipts, &unverified); err != nil {
		t.Fatal(err)
	}
	if err := o.store.Runtime.ReadDB().QueryRow("SELECT sum(status='succeeded'),sum(status='waiting_user' AND failure_code='unknown_remote') FROM acquisition_order").Scan(&success, &held); err != nil {
		t.Fatal(err)
	}
	if receipts != 1 || unverified != 1 || success != 0 || held != 2 || len(f.acquiredURLs) != 1 || len(f.movedFiles) != 2 || len(f.deletedDirs) != 0 || countSTRM(t, root) != 0 || countSTRM(t, root+".previous") != 1 {
		t.Fatal(receipts, unverified, success, held, f.acquiredURLs, f.movedFiles, f.deletedDirs)
	}
}

type rootSwitchOnOriginalRead struct {
	*fakeStorageAcquirer
	root  string
	count int
}

func (p *rootSwitchOnOriginalRead) ListRecursive(ctx context.Context, dir string) ([]storage.RemoteFile, error) {
	r, err := p.fakeStorageAcquirer.ListRecursive(ctx, dir)
	p.count++
	if err == nil && p.count == 2 {
		err = replaceFixtureRoot(p.root)
	}
	return r, err
}

func TestWave10ConfirmOriginalPinsRootBeforeMove(t *testing.T) {
	for _, window := range []string{"move", "original_read"} {
		t.Run(window, func(t *testing.T) {

			o, f := setupDelivery(t)
			f.filesToList = []storage.RemoteFile{{RemoteID: "99", Path: "/测试剧.S01E01.mkv", Name: "测试剧.S01E01.mkv", Provider: "pan115", SizeBytes: 500, ProviderMeta: map[string]string{"pickcode": "pc1"}}}
			f.failURLs[reviewShare] = pan115.ErrReceiveUnknown
			root := filepath.Join(t.TempDir(), "nas")
			if err := os.Mkdir(root, 0700); err != nil {
				t.Fatal(err)
			}
			paths, err := pathmap.NewResolver(pathmap.Config{CloudLibraryRoot: "/Media", CloudTempRoot: "/Temp", LocalSTRMRoot: root})
			if err != nil {
				t.Fatal(err)
			}
			var p storage.StorageProvider = &r9RootSwitchProvider{fakeStorageAcquirer: f, root: root}
			wantMoves := 1
			if window == "original_read" {
				p = &rootSwitchOnOriginalRead{fakeStorageAcquirer: f, root: root}
				wantMoves = 0
			}
			o.SetDelivery(DeliveryDeps{Executor: pipeline.NewExecutor(p, uncertainReceive{f}, pan115.NewCoordinator(0, nil), paths, NewSQLiteIntentStore(o.store), nil, nil, nil), PlayBaseURL: "http://localhost/play", AccountBinding: "test"})
			if err := runReview(t, o, reviewShare); err == nil {
				t.Fatal("unknown receive reported success")
			}
			var tr, ord, version, task string
			if err := o.store.Runtime.ReadDB().QueryRow("SELECT t.id,a.id,t.updated_at,a.updated_at FROM transfer_execution t JOIN order_transfer_link l ON t.id=l.transfer_id JOIN acquisition_order a ON a.id=l.order_id WHERE t.state='unknown_remote'").Scan(&tr, &ord, &version, &task); err != nil {
				t.Fatal(err)
			}
			if _, err := o.RecheckTransfer(t.Context(), ord, tr, version); err != nil {
				t.Fatal(err)
			}
			if err := o.store.Runtime.ReadDB().QueryRow("SELECT updated_at FROM transfer_execution WHERE id=?", tr).Scan(&version); err != nil {
				t.Fatal(err)
			}
			if err := o.ConfirmFile(t.Context(), ord, tr, version, task, "99"); err != nil {
				t.Fatal(err)
			}
			for n := 0; n < 200; n++ {
				var state string
				if err := o.store.Runtime.ReadDB().QueryRow("SELECT status FROM job_run WHERE job_kind='confirm_file'").Scan(&state); err != nil {
					t.Fatal(err)
				}
				if state == "succeeded" {
					t.Fatal("changed root original file reported success")
				}
				if state == "failed" {
					var n, held int
					if err := o.store.Core.ReadDB().QueryRow("SELECT count(*) FROM asset_delivery_receipt").Scan(&n); err != nil {
						t.Fatal(err)
					}
					if err := o.store.Runtime.ReadDB().QueryRow("SELECT count(*) FROM acquisition_order WHERE status='waiting_user' AND failure_code='unknown_remote'").Scan(&held); err != nil {
						t.Fatal(err)
					}
					f.mu.Lock()
					defer f.mu.Unlock()
					if n != 0 || held != 1 || len(f.acquiredURLs) != 1 || len(f.movedFiles) != wantMoves || len(f.deletedDirs) != 0 || countSTRM(t, root) != 0 || countSTRM(t, root+".previous") != 0 {
						t.Fatal(n, held, f.acquiredURLs, f.movedFiles, f.deletedDirs)
					}
					return
				}
				time.Sleep(10 * time.Millisecond)
			}
			t.Fatal("original-file test did not complete")
		})
	}
}
