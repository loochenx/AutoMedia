package orchestrator

import (
	"context"
	"database/sql"
	"errors"
	"io/fs"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/pansou"
	"automedia/internal/adapter/storage"
	"automedia/internal/identity"
	"automedia/internal/pipeline"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/storage/db"
	"automedia/internal/storage/pathmap"
)

const reviewShare = "code115://selected"

func setupDelivery(t *testing.T) (*Orchestrator, *fakeStorageAcquirer) {
	t.Helper()
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	jc := jobcenter.New(jobcenter.DefaultConfig())
	jc.Start(1, 1)
	t.Cleanup(func() { jc.Drain(ctx); ds.Close(ctx) })
	if err := ds.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.Exec(`INSERT INTO media_work(id,media_type,primary_tmdb_id,title,year,updated_at) VALUES('tv:1','tv',1,'测试剧',2022,'1');
 INSERT INTO subscription(id,work_id,status,created_at,updated_at) VALUES('sub','tv:1','active','1','1');
 INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES('tv:1:S01E01','tv:1',1,1,'2020-01-01');`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	paths, err := pathmap.NewResolver(pathmap.Config{CloudLibraryRoot: "/Media", CloudTempRoot: "/Temp", CloudRecycleRoot: "/Recycle", LocalSTRMRoot: t.TempDir()})
	if err != nil {
		t.Fatal(err)
	}
	f := &fakeStorageAcquirer{failURLs: map[string]error{}, filesToList: []storage.RemoteFile{{RemoteID: "one", Name: "测试剧.S01E01.mkv"}, {RemoteID: "two", Name: "测试剧.S01E02.mkv"}}}
	o := New(ds, jc, nil, &spyPublisher{}, Config{})
	o.SetDelivery(DeliveryDeps{Executor: pipeline.NewExecutor(f, f, pan115.NewCoordinator(0, nil), paths, NewSQLiteIntentStore(ds), nil, nil, nil), PlayBaseURL: "http://localhost/play"})
	return o, f
}

func runReview(t *testing.T, o *Orchestrator, link string) error {
	t.Helper()
	scope := orderScope{selected: &pansou.ResourceHit{Link: link, LinkType: "pan115_share"}}
	return o.runReconcile(context.Background(), "audit", "sub", jobcenter.LaneUnattended, "scheduled", scope)
}

func addEpisode(t *testing.T, o *Orchestrator) {
	t.Helper()
	if err := o.store.Core.Write(context.Background(), func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.Exec(`INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES('tv:1:S01E02','tv:1',1,2,'2020-01-01')`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
}

func TestUnconfirmedReceiveHoldsEpisodeAcrossSources(t *testing.T) {
	o, f := setupDelivery(t)
	f.failURLs[reviewShare] = pan115.ErrReceiveUnknown
	for i, link := range []string{reviewShare, reviewShare, "code115://another"} {
		if err := runReview(t, o, link); i == 0 && err == nil {
			t.Fatal("unknown transfer reported success")
		}
	}
	if len(f.acquiredURLs) != 1 || len(f.deletedDirs) != 0 || len(f.movedFiles) != 0 {
		t.Fatalf("unexpected retry or cleanup: %+v", f)
	}
	var n, locked int
	if err := o.store.Runtime.ReadDB().QueryRow(`SELECT count(*),count(active_lock_key) FROM acquisition_order WHERE status='waiting_user'`).Scan(&n, &locked); err != nil || n != 1 || locked != 1 {
		t.Fatalf("pending=%d locks=%d err=%v", n, locked, err)
	}
}

func TestSettledRetryCreatesFreshLinkedAttempt(t *testing.T) {
	o, f := setupDelivery(t)
	f.failURLs[reviewShare] = errors.New("snapshot unavailable before submission")
	runReview(t, o, reviewShare)
	delete(f.failURLs, reviewShare)
	runReview(t, o, reviewShare)
	var failed, delivered int
	err := o.store.Runtime.ReadDB().QueryRow(`SELECT SUM(t.state='failed'),SUM(t.state='cleaned' AND o.status='succeeded' AND t.received_files_json!='[]')
 FROM transfer_execution t JOIN order_transfer_link l ON t.id=l.transfer_id JOIN acquisition_order o ON o.id=l.order_id`).Scan(&failed, &delivered)
	if err != nil || failed != 1 || delivered != 1 {
		t.Fatalf("failed=%d delivered=%d err=%v", failed, delivered, err)
	}
}

func TestContinuingShareCanDeliverAnotherEpisode(t *testing.T) {
	o, f := setupDelivery(t)
	runReview(t, o, reviewShare)
	addEpisode(t, o)
	runReview(t, o, reviewShare)
	runReview(t, o, reviewShare)
	if len(f.acquiredURLs) != 2 || len(f.movedFiles) != 2 {
		t.Fatalf("acquires=%v moved=%v", f.acquiredURLs, f.movedFiles)
	}
}

func TestSelectionUsesOnlyReservedOrderAndResource(t *testing.T) {
	o, f := setupDelivery(t)
	addEpisode(t, o)
	ctx := context.Background()
	if err := o.store.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.Exec(`INSERT INTO acquisition_order(id,work_id,canonical_episode_id,trigger_type,trigger_ref_id,stage,status,active_lock_key,selected_resource_id,created_at,updated_at)
 VALUES('ord','tv:1','tv:1:S01E01','subscription','sub','transfer','queued','tv:1:S01E01','selected','1','1');
 INSERT INTO discovered_resource(id,work_id,title,share_url,created_at,updated_at) VALUES('selected','tv:1','测试剧','code115://selected','1','1');`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	job, err := o.EnqueueOrder(ctx, "sub", "ord", "tv:1:S01E01", "manual_select", jobcenter.LaneExpress)
	if err != nil {
		t.Fatal(err)
	}
	var state string
	for deadline := time.Now().Add(3 * time.Second); time.Now().Before(deadline); time.Sleep(time.Millisecond * 10) {
		if err := o.store.Runtime.ReadDB().QueryRow("SELECT status FROM job_run WHERE id=?", job).Scan(&state); err != nil {
			t.Fatal(err)
		}
		if state == "succeeded" || state == "failed" {
			break
		}
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if state != "succeeded" || len(f.acquiredURLs) != 1 || f.acquiredURLs[0] != reviewShare || len(f.movedFiles) != 1 || !strings.HasPrefix(f.movedFiles[0], "one->") {
		t.Fatalf("state=%s acquired=%v moved=%v", state, f.acquiredURLs, f.movedFiles)
	}
	var n int
	if err := o.store.Runtime.ReadDB().QueryRow("SELECT count(*) FROM acquisition_order WHERE id='ord' AND status='succeeded' AND active_lock_key IS NULL").Scan(&n); err != nil || n != 1 {
		t.Fatalf("original order did not settle: %v", err)
	}
}

func TestRecheckWithoutOriginalAccountProofNeverReadsOrResubmits(t *testing.T) {
	o, f := setupDelivery(t)
	f.failURLs[reviewShare] = pan115.ErrReceiveUnknown
	if runReview(t, o, reviewShare) == nil {
		t.Fatal("ambiguous result reported success")
	}
	var id, order, version, dir, cid string
	if err := o.store.Runtime.ReadDB().QueryRow(`SELECT t.id,l.order_id,t.updated_at,t.isolated_dir_path,t.isolated_dir_cid FROM transfer_execution t JOIN order_transfer_link l ON l.transfer_id=t.id`).Scan(&id, &order, &version, &dir, &cid); err != nil {
		t.Fatal(err)
	}
	if dir == "" || cid == "" || cid == "0" {
		t.Fatal("fixture must have a correctly bound directory")
	}
	beforeReads := len(f.listedDirs)
	if _, err := o.RecheckTransfer(context.Background(), order, id, "stale"); err == nil {
		t.Fatal("stale recheck allowed")
	}
	if n, err := o.RecheckTransfer(context.Background(), order, id, version); err == nil || n != 0 || !strings.Contains(err.Error(), "原转存账号未核实") {
		t.Fatalf("missing account proof must block even the exact directory: n=%d err=%v", n, err)
	}
	if len(f.listedDirs) != beforeReads || len(f.acquiredURLs) != 1 || len(f.deletedDirs) != 0 || len(f.movedFiles) != 0 {
		t.Fatal("unproven recheck touched provider")
	}
	var state, manifest string
	if err := o.store.Runtime.ReadDB().QueryRow("SELECT state,received_files_json FROM transfer_execution WHERE id=?", id).Scan(&state, &manifest); err != nil || state != "unknown_remote" || manifest != "[]" {
		t.Fatalf("unproven account must retain ledger hold: %s %s %v", state, manifest, err)
	}
}

func TestRecoverInterruptedConvertsPollingToUnknownRemote(t *testing.T) {
	o, _ := setupDelivery(t)
	ctx := context.Background()
	if err := o.store.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.Exec(`INSERT INTO transfer_execution(id,provider,transfer_mode,canonical_link_key,source_url,idempotency_key,isolated_dir_path,isolated_dir_cid,state,created_at,updated_at)
 VALUES('tr_poll','pan115','share_receive','code115://poll','code115://poll','idem_poll','/Temp/_am_job_tr_poll','cid_poll','polling','1','1')`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	if err := o.RecoverInterrupted(ctx); err != nil {
		t.Fatal(err)
	}
	var state, errCode string
	if err := o.store.Runtime.ReadDB().QueryRow(`SELECT state,error_code FROM transfer_execution WHERE id='tr_poll'`).Scan(&state, &errCode); err != nil {
		t.Fatal(err)
	}
	if state != "unknown_remote" || errCode != "interrupted" {
		t.Fatalf("expected unknown_remote/interrupted after boot recovery, got %s/%s", state, errCode)
	}
}

func TestReconcileOnlyAiredAndCurrentScopeEvenWithPack(t *testing.T) {
	o, f := setupDelivery(t)
	ctx := context.Background()
	if err := o.store.Core.Write(ctx, func(_ context.Context, tx *sql.Tx) error {
		_, err := tx.Exec(`INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES
    ('tv:1:S01E02','tv:1',1,2,'2099-01-01'),
    ('tv:1:S01E03','tv:1',1,3,''),
    ('tv:1:S01E04','tv:1',1,4,'2020-02-31'),
    ('tv:1:S00E01','tv:1',0,1,'2020-01-01')`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	if err := runReview(t, o, reviewShare); err != nil {
		t.Fatal(err)
	}
	var count int
	if err := o.store.Runtime.ReadDB().QueryRow("SELECT COUNT(*) FROM acquisition_order WHERE canonical_episode_id!='tv:1:S01E01'").Scan(&count); err != nil {
		t.Fatal(err)
	}
	if count != 0 || len(f.acquiredURLs) != 1 || len(f.movedFiles) != 1 {
		t.Fatalf("scope leaked: orders=%d acquires=%v moves=%v", count, f.acquiredURLs, f.movedFiles)
	}
}

func TestStaleReconcilePlanCannotSubmitAfterScopeEdit(t *testing.T) {
	o, f := setupDelivery(t)
	ctx := context.Background()
	// A candidate search just completed, but the user changed the subscription
	// start from E1 to E2 while it was in flight.
	if err := o.store.Core.Write(ctx, func(_ context.Context, tx *sql.Tx) error {
		_, err := tx.Exec(`UPDATE subscription SET quality_policy_json='{"start_episode":2}' WHERE id='sub'`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	n, err := o.executeAutoChase(ctx, identity.WorkContext{WorkID: "tv:1", PrimaryTMDBID: 1, Title: "测试剧", MediaType: "tv"}, "tv", "", 2022, "sub", []pipeline.PlannedOrder{{CanonicalEpisodeID: "tv:1:S01E01", Lane: pipeline.LaneExpress}}, []pansou.ResourceHit{{Link: reviewShare, LinkType: "pan115_share"}}, jobcenter.LaneExpress, "")
	if err != nil || n != 0 || len(f.acquiredURLs) != 0 || len(f.ensuredDirs) != 0 {
		t.Fatalf("stale plan submitted, delivered=%d err=%v provider=%+v", n, err, f)
	}
}

type scopeChangingStorage struct {
	*fakeStorageAcquirer
	onDirectory int
	calls       int
	edit        func()
	onMove      bool
}

func (f *scopeChangingStorage) EnsureDir(c context.Context, p string) (string, error) {
	id, err := f.fakeStorageAcquirer.EnsureDir(c, p)
	f.calls++
	if f.calls == f.onDirectory {
		f.edit()
	}
	return id, err
}
func (f *scopeChangingStorage) MoveAndRename(c context.Context, id, dir, name string) error {
	err := f.fakeStorageAcquirer.MoveAndRename(c, id, dir, name)
	if f.onMove {
		f.edit()
	}
	return err
}

func TestScopeRecheckAtActualRemoteAndDeliveryBoundaries(t *testing.T) {
	for _, tc := range []struct {
		name                     string
		dir                      int
		move                     bool
		acquires, moves, deletes int
		state                    string
	}{
		{"before_acquire", 1, false, 0, 0, 1, "cancelled"},
		{"before_move", 2, false, 1, 0, 0, "unknown_remote"},
		{"after_move_before_STRM", 0, true, 1, 1, 0, "unknown_remote"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			o, f := setupDelivery(t)
			ctx := context.Background()
			strmRoot := t.TempDir()
			edit := func() {
				if err := o.store.Core.Write(ctx, func(_ context.Context, tx *sql.Tx) error {
					_, err := tx.Exec("UPDATE media_episode SET air_date='2099-01-01' WHERE id='tv:1:S01E01'")
					return err
				}); err != nil {
					t.Fatal(err)
				}
			}
			h := &scopeChangingStorage{fakeStorageAcquirer: f, onDirectory: tc.dir, onMove: tc.move, edit: edit}
			p, err := pathmap.NewResolver(pathmap.Config{CloudLibraryRoot: "/Media", CloudTempRoot: "/Temp", CloudRecycleRoot: "/Recycle", LocalSTRMRoot: strmRoot})
			if err != nil {
				t.Fatal(err)
			}
			o.SetDelivery(DeliveryDeps{Executor: pipeline.NewExecutor(h, h, pan115.NewCoordinator(0, nil), p, NewSQLiteIntentStore(o.store), nil, nil, nil), PlayBaseURL: "http://localhost/test"})
			_ = runReview(t, o, reviewShare)
			var n int
			var state string
			if err := o.store.Core.ReadDB().QueryRow("SELECT COUNT(*) FROM media_asset WHERE status='active'").Scan(&n); err != nil {
				t.Fatal(err)
			}
			if err := o.store.Runtime.ReadDB().QueryRow("SELECT state FROM transfer_execution").Scan(&state); err != nil {
				t.Fatal(err)
			}
			if n != 0 || state != tc.state || len(f.acquiredURLs) != tc.acquires || len(f.movedFiles) != tc.moves || len(f.deletedDirs) != tc.deletes {
				t.Fatalf("scope guard failed: state=%s active=%d acquired=%v moved=%v deleted=%v", state, n, f.acquiredURLs, f.movedFiles, f.deletedDirs)
			}
			if err := filepath.WalkDir(strmRoot, func(p string, d fs.DirEntry, err error) error {
				if err != nil {
					return err
				}
				if !d.IsDir() && strings.HasSuffix(p, ".strm") {
					t.Fatalf("stale scope wrote STRM: %s", p)
				}
				return nil
			}); err != nil {
				t.Fatal(err)
			}
		})
	}
}

func TestSelectedOfflineLinkCannotCreateTransfer(t *testing.T) {
	o, f := setupDelivery(t)
	for _, link := range []string{"magnet:?xt=urn:btih:fixture", "ed2k://|file|fixture|1|hash|/"} {
		_ = runReview(t, o, link) // even mislabeled as a share
	}
	var n int
	if err := o.store.Runtime.ReadDB().QueryRow("SELECT count(*) FROM transfer_execution").Scan(&n); err != nil || n != 0 || len(f.acquiredURLs) != 0 || len(f.ensuredDirs) != 0 {
		t.Fatalf("offline external work attempted: %d %v %v %v", n, f.acquiredURLs, f.ensuredDirs, err)
	}
}
