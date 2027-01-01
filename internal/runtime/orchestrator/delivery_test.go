package orchestrator

import (
	"context"
	"database/sql"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/pansou"
	"automedia/internal/adapter/storage"
	"automedia/internal/pipeline"
	"automedia/internal/proxy"
	"automedia/internal/runtime/jobcenter"
	"automedia/internal/storage/db"
	"automedia/internal/storage/pathmap"
)

type fakeStorageAcquirer struct {
	mu           sync.Mutex
	ensuredDirs  []string
	acquiredURLs []string
	movedFiles   []string
	deletedDirs  []string
	listedDirs   []string
	filesToList  []storage.RemoteFile
	failURLs     map[string]error
}

func (f *fakeStorageAcquirer) Name() string { return "fake115" }

func (f *fakeStorageAcquirer) EnsureDir(_ context.Context, remotePath string) (string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.ensuredDirs = append(f.ensuredDirs, remotePath)
	return "cid_" + remotePath, nil
}

func (f *fakeStorageAcquirer) ListRecursive(_ context.Context, dir string) ([]storage.RemoteFile, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.listedDirs = append(f.listedDirs, dir)
	return append([]storage.RemoteFile(nil), f.filesToList...), nil
}

func (f *fakeStorageAcquirer) MoveAndRename(_ context.Context, fileID, targetDirID, newName string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.movedFiles = append(f.movedFiles, fileID+"->"+targetDirID+"/"+newName)
	return nil
}

func (f *fakeStorageAcquirer) DeleteDir(_ context.Context, dirID string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.deletedDirs = append(f.deletedDirs, dirID)
	return nil
}

func (f *fakeStorageAcquirer) DirectLink(_ context.Context, remoteID string) (string, error) {
	return "https://cdn.example.invalid/" + remoteID, nil
}

func (f *fakeStorageAcquirer) Acquire(_ context.Context, req storage.AcquireRequest) (storage.AcquireResult, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.acquiredURLs = append(f.acquiredURLs, req.SourceURL)
	if err, ok := f.failURLs[req.SourceURL]; ok {
		return storage.AcquireResult{}, err
	}
	return storage.AcquireResult{ProviderTaskID: "share_ok", Completed: true}, nil
}

func (f *fakeStorageAcquirer) PollOffline(_ context.Context, _ string) (float64, bool, error) {
	return 100, true, nil
}

type spyEmby struct {
	mu    sync.Mutex
	paths []string
}

func (s *spyEmby) RefreshPath(_ context.Context, embyPath string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.paths = append(s.paths, embyPath)
	return nil
}

func TestAutoChaseEndToEndDeliveryAndShadowGuard(t *testing.T) {
	ctx := context.Background()
	tmpDir := t.TempDir()
	strmRoot := filepath.Join(tmpDir, "media")
	// A configured mounted library must already be present; the executor
	// cannot recreate a detached mount on the host.
	if err := os.Mkdir(strmRoot, 0700); err != nil {
		t.Fatal(err)
	}
	keyPath := filepath.Join(tmpDir, "strm-sign.key")
	signingKey := []byte("0123456789abcdef0123456789abcdef")
	if err := os.WriteFile(keyPath, signingKey, 0o600); err != nil {
		t.Fatal(err)
	}

	// Local fake PanSou HTTP server returning 1 expired share + 1 valid share.
	expiredLink := "code115://expired01"
	validLink := "code115://valid0002"
	psSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"code": 0,
			"data": map[string]any{
				"merged_by_type": map[string]any{
					"115": []map[string]any{
						{"url": expiredLink, "note": "凡人修仙传 S01E02 2160p", "source": "tg_ch1"},
						{"url": validLink, "note": "凡人修仙传 S01E02 2160p HDR", "source": "tg_ch2"},
					},
				},
			},
		})
	}))
	defer psSrv.Close()

	ds, err := db.OpenDualStore(ctx, filepath.Join(tmpDir, "db"))
	if err != nil {
		t.Fatalf("OpenDualStore: %v", err)
	}
	defer ds.Close(ctx)

	now := time.Now().UTC().Format(time.RFC3339)
	if err := ds.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		if _, err := tx.ExecContext(ctx, `INSERT INTO media_work (id, media_type, primary_tmdb_id, title, year, updated_at) VALUES ('tv:1001', 'tv', 1001, '凡人修仙传', 2020, ?)`, now); err != nil {
			return err
		}
		if _, err := tx.ExecContext(ctx, `INSERT INTO media_episode (id, work_id, season_number, episode_number, air_date) VALUES ('tv:1001:S01E01', 'tv:1001', 1, 1, '2020-01-01'), ('tv:1001:S01E02', 'tv:1001', 1, 2, '2020-01-01')`); err != nil {
			return err
		}
		if _, err := tx.ExecContext(ctx, `INSERT INTO media_asset (id, work_id, episode_id, provider, remote_id, remote_path, status, created_at, updated_at) VALUES ('ast_e1', 'tv:1001', 'tv:1001:S01E01', 'pan115', 'fid_e1', '/Media/剧集/凡人修仙传 (2020)/Season 1/凡人修仙传.2020.S01E01.第1集.mkv', 'active', ?, ?)`, now, now); err != nil {
			return err
		}
		if _, err := tx.ExecContext(ctx, `INSERT INTO subscription (id, work_id, status, created_at, updated_at) VALUES ('sub_1001', 'tv:1001', 'active', ?, ?)`, now, now); err != nil {
			return err
		}
		return nil
	}); err != nil {
		t.Fatalf("seed core.db: %v", err)
	}

	fake := &fakeStorageAcquirer{
		filesToList: []storage.RemoteFile{
			{RemoteID: "fid_e1_dup", Name: "凡人修仙传.S01E01.mkv", SizeBytes: 1000, ProviderMeta: map[string]string{"pickcode": "pc_e1"}},
			{RemoteID: "fid_e2_new", Name: "凡人修仙传.S01E02.2160p.mkv", SizeBytes: 2048, ProviderMeta: map[string]string{"pickcode": "pc_e2_xyz"}},
			{RemoteID: "fid_nfo", Name: "凡人修仙传.S01E02.nfo", SizeBytes: 120},
		},
		failURLs: map[string]error{
			expiredLink: pan115.ErrShareExpired,
		},
	}
	embySpy := &spyEmby{}
	coord := pan115.NewCoordinator(0, nil)
	paths, err := pathmap.NewResolver(pathmap.Config{
		CloudLibraryRoot: "/Media",
		CloudTempRoot:    "/MediaTemp",
		CloudRecycleRoot: "/MediaRecycle",
		LocalSTRMRoot:    strmRoot,
		EmbyMediaRoot:    "/media",
	})
	if err != nil {
		t.Fatalf("pathmap: %v", err)
	}

	pub := &spyPublisher{}
	exec := pipeline.NewExecutor(fake, fake, coord, paths, NewSQLiteIntentStore(ds), nil, embySpy, pub)
	jc := jobcenter.New(jobcenter.DefaultConfig())
	jc.Start(1, 1)
	defer jc.Drain(ctx)

	psClient := pansou.NewClient(pansou.Config{BaseURL: psSrv.URL})

	// 1. Shadow mode must NEVER acquire or write STRM.
	shadowOrch := New(ds, jc, psClient, pub, Config{Interval: time.Hour, ShadowMode: true})
	shadowOrch.SetDelivery(DeliveryDeps{
		Executor:         exec,
		DriveID:          "drv-115",
		CloudLibraryRoot: "/Media",
		RedirectBaseURL:  "http://172.17.0.1:11580",
		STRMKeyPath:      keyPath,
	})
	if _, err := shadowOrch.EnqueueReconcile(ctx, "sub_1001", jobcenter.LaneExpress, "manual"); err != nil {
		t.Fatalf("shadow enqueue: %v", err)
	}
	time.Sleep(150 * time.Millisecond)
	if len(fake.acquiredURLs) != 0 {
		t.Fatalf("shadow mode must not call Acquire, got %v", fake.acquiredURLs)
	}

	// 2. Production mode executes full auto-chase: expired link -> negCache -> 2nd link -> organize -> signed STRM -> core.db -> Emby refresh.
	prodOrch := New(ds, jc, psClient, pub, Config{Interval: time.Hour, ShadowMode: false})
	prodOrch.SetDelivery(DeliveryDeps{
		Executor:         exec,
		DriveID:          "drv-115",
		CloudLibraryRoot: "/Media",
		CloudRecycleRoot: "/MediaRecycle",
		RedirectBaseURL:  "http://172.17.0.1:11580",
		STRMKeyPath:      keyPath,
	})
	// A later desired revision and unrelated drive record must not retarget
	// a delivery admitted under the current boot snapshot.
	if err := ds.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `INSERT INTO app_config(section,key,value_json,updated_at)
			VALUES ('runtime_settings','v7','{"redirectBaseURL":"https://later.invalid"}','later'),
			('cloud_drives','other','{"id":"another-drive"}','later')`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	jobID, err := prodOrch.EnqueueReconcile(ctx, "sub_1001", jobcenter.LaneExpress, "manual")
	if err != nil {
		t.Fatalf("prod enqueue: %v", err)
	}

	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		var st string
		_ = ds.Runtime.ReadDB().QueryRowContext(ctx, `SELECT status FROM job_run WHERE id = ?`, jobID).Scan(&st)
		if st == "succeeded" {
			break
		}
		time.Sleep(30 * time.Millisecond)
	}

	// Verify expired link was cached in link_negative_cache and 2nd link succeeded.
	if len(fake.acquiredURLs) != 2 {
		t.Fatalf("expected 2 acquire attempts (expired + valid), got %v", fake.acquiredURLs)
	}
	var negReason string
	if err := ds.Runtime.ReadDB().QueryRowContext(ctx, `SELECT reason_code FROM link_negative_cache WHERE canonical_link_key = ?`, expiredLink).Scan(&negReason); err != nil || negReason != "share_invalid" {
		t.Fatalf("expected expired link in negative cache, got reason=%q err=%v", negReason, err)
	}

	// Verify selective extraction: ONLY S01E02 moved (S01E01 skipped, .nfo skipped).
	if len(fake.movedFiles) != 1 || !strings.Contains(fake.movedFiles[0], "fid_e2_new") {
		t.Fatalf("expected only fid_e2_new moved, got %v", fake.movedFiles)
	}

	// Verify media_asset persisted in core.db and .strm written with valid HMAC-SHA256 signature.
	var remotePath, strmPath string
	if err := ds.Core.ReadDB().QueryRowContext(ctx, `SELECT remote_path, strm_path FROM media_asset WHERE episode_id = 'tv:1001:S01E02' AND status = 'active'`).Scan(&remotePath, &strmPath); err != nil {
		t.Fatalf("expected active media_asset for S01E02: %v", err)
	}
	strmBytes, err := os.ReadFile(strmPath)
	if err != nil {
		t.Fatalf("read written .strm %s: %v", strmPath, err)
	}
	if !strings.HasPrefix(string(strmBytes), "http://172.17.0.1:11580/redirect?") {
		t.Fatal("STRM destination did not stay at the running revision")
	}
	cPath, pc, drv, sig, ok := proxy.ParseRedirectURL(string(strmBytes))
	if !ok {
		t.Fatalf("invalid .strm redirect URL: %s", string(strmBytes))
	}
	if cPath != remotePath || pc != "pc_e2_xyz" || drv != "drv-115" {
		t.Fatalf("unexpected .strm params: path=%q pc=%q drv=%q", cPath, pc, drv)
	}
	if !proxy.VerifyRedirectSignature(cPath, pc, drv, sig, signingKey) {
		t.Fatalf("written .strm HMAC-SHA256 signature failed verification")
	}

	// Verify acquisition_order lock was released and Emby refresh was triggered.
	var activeLocks int
	_ = ds.Runtime.ReadDB().QueryRowContext(ctx, `SELECT COUNT(*) FROM acquisition_order WHERE active_lock_key IS NOT NULL`).Scan(&activeLocks)
	if activeLocks != 0 {
		t.Fatalf("expected 0 remaining active_lock_key, got %d", activeLocks)
	}
	if len(embySpy.paths) != 1 {
		t.Fatalf("expected 1 Emby RefreshPath call, got %v", embySpy.paths)
	}
}
