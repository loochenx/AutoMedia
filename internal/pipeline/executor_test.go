package pipeline

import (
	"automedia/internal/adapter/strm"
	"context"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/storage"
	"automedia/internal/identity"
	"automedia/internal/storage/pathmap"
)

type fakeStorage struct {
	dirs        map[string]string
	filesByDir  map[string][]storage.RemoteFile
	moved       map[string]string
	deletedDirs []string
}

func newFakeStorage() *fakeStorage {
	return &fakeStorage{
		dirs:       make(map[string]string),
		filesByDir: make(map[string][]storage.RemoteFile),
		moved:      make(map[string]string),
	}
}

func (f *fakeStorage) Name() string { return "fake115" }
func (f *fakeStorage) EnsureDir(_ context.Context, remotePath string) (string, error) {
	if id, ok := f.dirs[remotePath]; ok {
		return id, nil
	}
	id := "cid:" + remotePath
	f.dirs[remotePath] = id
	return id, nil
}
func (f *fakeStorage) ListRecursive(_ context.Context, dirID string) ([]storage.RemoteFile, error) {
	return f.filesByDir[dirID], nil
}
func (f *fakeStorage) MoveAndRename(_ context.Context, fileID, targetDirID, newName string) error {
	f.moved[fileID] = targetDirID + "/" + newName
	return nil
}
func (f *fakeStorage) DeleteDir(_ context.Context, dirID string) error {
	f.deletedDirs = append(f.deletedDirs, dirID)
	return nil
}
func (f *fakeStorage) DirectLink(_ context.Context, fileID string) (string, error) {
	return "/cdn/" + fileID, nil
}

type fakeAcquirer struct {
	store *fakeStorage
	files []storage.RemoteFile
	err   error
}

func (a *fakeAcquirer) Acquire(_ context.Context, req storage.AcquireRequest) (storage.AcquireResult, error) {
	if a.err != nil {
		return storage.AcquireResult{}, a.err
	}
	a.store.filesByDir[req.TargetDirID] = a.files
	return storage.AcquireResult{ProviderTaskID: "task-1", Completed: true}, nil
}
func (a *fakeAcquirer) PollOffline(_ context.Context, _ string) (float64, bool, error) {
	return 100, true, nil
}

type fakeVerifier struct {
	pass bool
}

func (v fakeVerifier) Verify(_ context.Context, _ storage.RemoteFile, target MediaSpec) (bool, MediaSpec, error) {
	return v.pass, target, nil
}

type fakeEmby struct {
	refreshed []string
}

func (e *fakeEmby) RefreshPath(_ context.Context, p string) error {
	e.refreshed = append(e.refreshed, p)
	return nil
}

type fakeEvents struct {
	types []string
}

func (e *fakeEvents) Publish(t string, _ any) {
	e.types = append(e.types, t)
}

func TestEndToEndExpressSelectiveExtractionAndAtomicSTRM(t *testing.T) {
	strmRoot := t.TempDir()
	resolver, err := pathmap.NewResolver(pathmap.Config{
		CloudLibraryRoot: "/Media",
		CloudTempRoot:    "/MediaTemp",
		CloudRecycleRoot: "/MediaRecycle",
		LocalSTRMRoot:    strmRoot,
		EmbyMediaRoot:    "/emby/strm",
	})
	if err != nil {
		t.Fatal(err)
	}

	fs := newFakeStorage()
	acq := &fakeAcquirer{
		store: fs,
		files: []storage.RemoteFile{
			{RemoteID: "f-ep1", Name: "逆天邪神年番1 第01集 4K.mkv"},
			{RemoteID: "f-ep2", Name: "逆天邪神年番1 第02集 4K.mkv"},
			{RemoteID: "f-ep3", Name: "逆天邪神年番1 第03集 4K.mkv"},
		},
	}
	emby := &fakeEmby{}
	evts := &fakeEvents{}
	coord := pan115.NewCoordinator(0, nil)
	exec := NewExecutor(fs, acq, coord, resolver, nil, nil, emby, evts)

	season2 := 2
	workCtx := identity.WorkContext{
		WorkID:        "tv:235000",
		PrimaryTMDBID: 235000,
		Title:         "逆天邪神",
		Anchors: []identity.ExternalAnchor{{
			ID: "anc-db", PrimaryWorkID: "tv:235000", Provider: identity.ProviderDouban,
			ExternalID: "36838657", Title: "逆天邪神年番1", MappedSeason: &season2, Active: true,
		}},
	}

	res, err := exec.ExecuteBatch(context.Background(), BatchExecutionRequest{
		TransferID:     "tr-exp-1",
		IdempotencyKey: "idem-1",
		Lane:           LaneExpress,
		SourceOrigin:   "tg:guoman",
		Mode:           storage.AcquireShareReceive,
		SourceURL:      "share-token-test",
		WorkCtx:        workCtx,
		PlayBaseURL:    "/proxy/play",
		Targets: map[string]EpisodeOrderTarget{
			"tv:235000:S02E01": {OrderID: "o1", CanonicalEpisodeID: "tv:235000:S02E01", FormalDirPath: "/Media/剧集/逆天邪神/Season 02", FormalFilenameBase: "逆天邪神 S02E01"},
			"tv:235000:S02E02": {OrderID: "o2", CanonicalEpisodeID: "tv:235000:S02E02", FormalDirPath: "/Media/剧集/逆天邪神/Season 02", FormalFilenameBase: "逆天邪神 S02E02"},
		},
	})
	if err != nil {
		t.Fatalf("ExecuteBatch failed: %v", err)
	}
	if len(res.Delivered) != 2 || len(res.SkippedFiles) != 1 {
		t.Fatalf("expected 2 delivered & 1 skipped, got %+v", res)
	}
	if _, touched := fs.moved["f-ep3"]; touched {
		t.Fatal("unwanted episode f-ep3 must NOT be moved into formal library")
	}
	if len(fs.deletedDirs) != 1 || !strings.Contains(fs.deletedDirs[0], "_am_job_tr-exp-1") {
		t.Fatalf("isolated temp dir should be deleted, got %v", fs.deletedDirs)
	}
	raw, err := os.ReadFile(res.Delivered[0].LocalSTRMPath)
	if err != nil || !strings.Contains(string(raw), "/proxy/play/f-ep1") {
		t.Fatalf("atomic strm content invalid: %q err=%v", string(raw), err)
	}
	if len(emby.refreshed) != 2 {
		t.Fatalf("expected 2 targeted emby refreshes, got %v", emby.refreshed)
	}
}

func TestWashSpecFailureNeverTouchesExistingAsset(t *testing.T) {
	strmRoot := t.TempDir()
	resolver, _ := pathmap.NewResolver(pathmap.Config{
		CloudLibraryRoot: "/Media", CloudTempRoot: "/MediaTemp", CloudRecycleRoot: "/MediaRecycle", LocalSTRMRoot: strmRoot,
	})
	fs := newFakeStorage()
	acq := &fakeAcquirer{
		store: fs,
		files: []storage.RemoteFile{{RemoteID: "f-fake4k", Name: "繁花 S01E01 1080p.mkv"}},
	}
	coord := pan115.NewCoordinator(0, nil)
	exec := NewExecutor(fs, acq, coord, resolver, nil, fakeVerifier{pass: false}, nil, nil)

	res, err := exec.ExecuteBatch(context.Background(), BatchExecutionRequest{
		TransferID:     "tr-wash-1",
		IdempotencyKey: "idem-wash-1",
		Lane:           LaneExpress,
		Mode:           storage.AcquireShareReceive,
		RecycleDirPath: "/MediaRecycle",
		PlayBaseURL:    "/proxy/play",
		WorkCtx:        identity.WorkContext{WorkID: "tv:134567", PrimaryTMDBID: 134567, Title: "繁花"},
		Targets: map[string]EpisodeOrderTarget{
			"tv:134567:S01E01": {
				OrderID: "wash-1", CanonicalEpisodeID: "tv:134567:S01E01",
				FormalDirPath: "/Media/剧集/繁花/Season 01", FormalFilenameBase: "繁花 S01E01",
				ReplaceRemoteID: "old-1080p-id",
				TargetSpec:      &MediaSpec{Resolution: "2160p", BitDepth: 10},
			},
		},
	})
	if err != nil {
		t.Fatalf("ExecuteBatch failed: %v", err)
	}
	if len(res.Delivered) != 0 || len(res.FailedSpecs) != 1 {
		t.Fatalf("expected 0 delivered and 1 failed spec, got %+v", res)
	}
	if len(fs.moved) != 0 {
		t.Fatalf("zero files should be moved on failed wash spec: %+v", fs.moved)
	}
}

func TestWashSpecSuccessReplacesAtomicallyAndRecyclesOld(t *testing.T) {
	strmRoot := t.TempDir()
	resolver, _ := pathmap.NewResolver(pathmap.Config{
		CloudLibraryRoot: "/Media", CloudTempRoot: "/MediaTemp", CloudRecycleRoot: "/MediaRecycle", LocalSTRMRoot: strmRoot,
	})
	fs := newFakeStorage()
	acq := &fakeAcquirer{
		store: fs,
		files: []storage.RemoteFile{{RemoteID: "f-real4k", Name: "繁花 S01E01 2160p.mkv"}},
	}
	coord := pan115.NewCoordinator(0, nil)
	exec := NewExecutor(fs, acq, coord, resolver, nil, fakeVerifier{pass: true}, nil, nil)

	res, err := exec.ExecuteBatch(context.Background(), BatchExecutionRequest{
		TransferID:     "tr-wash-2",
		IdempotencyKey: "idem-wash-2",
		Lane:           LaneExpress,
		Mode:           storage.AcquireShareReceive,
		RecycleDirPath: "/MediaRecycle",
		PlayBaseURL:    "/proxy/play",
		WorkCtx:        identity.WorkContext{WorkID: "tv:134567", PrimaryTMDBID: 134567, Title: "繁花"},
		Targets: map[string]EpisodeOrderTarget{
			"tv:134567:S01E01": {
				OrderID: "wash-2", CanonicalEpisodeID: "tv:134567:S01E01",
				FormalDirPath: "/Media/剧集/繁花/Season 01", FormalFilenameBase: "繁花 S01E01",
				ReplaceRemoteID: "old-1080p-id",
				TargetSpec:      &MediaSpec{Resolution: "2160p", BitDepth: 10},
			},
		},
	})
	if err != nil {
		t.Fatalf("ExecuteBatch failed: %v", err)
	}
	if len(res.Delivered) != 1 || res.Delivered[0].ReplacedOldID != "old-1080p-id" {
		t.Fatalf("expected atomic wash replacement + recycle, got %+v", res)
	}
	if dst, ok := fs.moved["old-1080p-id"]; !ok || !strings.Contains(dst, "/MediaRecycle") {
		t.Fatalf("old asset should be moved to /MediaRecycle, got %q", dst)
	}
}

func TestMalformedDestinationStopsBeforeAcquisition(t *testing.T) {
	resolver, err := pathmap.NewResolver(pathmap.Config{CloudLibraryRoot: "/Media", CloudTempRoot: "/Temp", LocalSTRMRoot: t.TempDir()})
	if err != nil {
		t.Fatal(err)
	}
	// No adapters are attached. Reaching an external operation would panic.
	exec := NewExecutor(nil, nil, nil, resolver, nil, nil, nil, nil)
	for _, dir := range []string{"动漫/示例", "/Media/../Other", "/Other/剧集"} {
		_, err = exec.ExecuteBatch(t.Context(), BatchExecutionRequest{Targets: map[string]EpisodeOrderTarget{"ep": {FormalDirPath: dir, FormalFilenameBase: "示例.S01E01"}}})
		if err != pathmap.ErrOutsideRoot {
			t.Fatal(dir, err)
		}
	}
}

func TestMountReplacedDuringPlanValidationNeverContactsProvider(t *testing.T) {
	root := filepath.Join(t.TempDir(), "nas")
	if err := os.Mkdir(root, 0700); err != nil {
		t.Fatal(err)
	}
	paths, err := pathmap.NewResolver(pathmap.Config{CloudTempRoot: "/Temp", CloudLibraryRoot: "/Media", LocalSTRMRoot: root})
	if err != nil {
		t.Fatal(err)
	}
	e := NewExecutor(nil, nil, nil, paths, nil, nil, nil, nil)
	res, err := e.ExecuteBatch(t.Context(), BatchExecutionRequest{
		Targets: map[string]EpisodeOrderTarget{"ep": {FormalDirPath: "/Media/folder", FormalFilenameBase: "episode"}},
		RequireExactShareFiles: func(context.Context) (bool, error) {
			if e := os.Rename(root, root+".previous"); e != nil {
				return false, e
			}
			return false, os.Mkdir(root, 0700)
		},
	})
	if !errors.Is(err, strm.ErrRootChanged) || res.TransferState != TransferPreparing {
		t.Fatal(res, err)
	}
}

func TestRootReplacementAfterDeliveryCallbackNeverCleans(t *testing.T) {
	root := filepath.Join(t.TempDir(), "nas")
	if err := os.Mkdir(root, 0700); err != nil {
		t.Fatal(err)
	}
	paths, err := pathmap.NewResolver(pathmap.Config{CloudTempRoot: "/Temp", CloudLibraryRoot: "/Media", LocalSTRMRoot: root})
	if err != nil {
		t.Fatal(err)
	}
	f := newFakeStorage()
	acq := &fakeAcquirer{store: f, files: []storage.RemoteFile{{RemoteID: "f", Name: "Fixture S01E01.mkv"}}}
	e := NewExecutor(f, acq, pan115.NewCoordinator(0, nil), paths, nil, nil, nil, nil)
	calls := 0
	res, err := e.ExecuteBatch(t.Context(), BatchExecutionRequest{
		TransferID: "tr", IdempotencyKey: "key", Mode: storage.AcquireShareReceive, WorkCtx: identity.WorkContext{WorkID: "tv:1", Title: "Fixture"}, PlayBaseURL: "/play",
		Targets: map[string]EpisodeOrderTarget{"tv:1:S01E01": {OrderID: "ord", CanonicalEpisodeID: "tv:1:S01E01", FormalDirPath: "/Media/folder", FormalFilenameBase: "episode"}},
		OnEpisodeDelivered: func(_ context.Context, d DeliveredEpisode) error {
			calls++
			if e := d.CheckStorageBinding(); e != nil {
				return e
			}
			if e := os.Rename(root, root+".previous"); e != nil {
				return e
			}
			return os.Mkdir(root, 0700)
		},
	})
	if !errors.Is(err, strm.ErrRootChanged) || res.TransferState != TransferUnknownRemote || len(res.Delivered) != 0 || calls != 1 || len(f.moved) != 1 || len(f.deletedDirs) != 0 {
		t.Fatal(res, err, calls, f.moved, f.deletedDirs)
	}
	if b, e := os.ReadFile(filepath.Join(root+".previous", "folder", "episode.strm")); e != nil || string(b) != "/play/f\n" {
		t.Fatal("real historic file not retained", string(b), e)
	}
	if _, e := os.Stat(filepath.Join(root, "folder", "episode.strm")); !errors.Is(e, os.ErrNotExist) {
		t.Fatal("retargeted", e)
	}
}

func TestUnprovenOfflineModeStopsBeforeAnyProviderOrIntent(t *testing.T) {
	// No dependencies at all: reaching the provider or an intent would panic.
	e := &Executor{}
	result, err := e.ExecuteBatch(context.Background(), BatchExecutionRequest{Mode: storage.AcquireOfflineDownload, SourceURL: "magnet:?xt=urn:btih:fixture"})
	if !errors.Is(err, ErrOfflineAcquisitionUnproven) || result.TransferState != TransferPreparing {
		t.Fatalf("offline not safely blocked: %+v %v", result, err)
	}
}

type boundaryFailureAcquirer struct{}

func (boundaryFailureAcquirer) Acquire(ctx context.Context, r storage.AcquireRequest) (storage.AcquireResult, error) {
	if err := r.BeforeReceive(ctx); err != nil {
		return storage.AcquireResult{}, err
	}
	return storage.AcquireResult{}, errors.New("malformed reply following submission boundary")
}
func TestProviderErrorAfterReceiveBoundaryPreservesUncertainIntent(t *testing.T) {
	fs := newFakeStorage()
	paths, err := pathmap.NewResolver(pathmap.Config{CloudLibraryRoot: "/Media", CloudTempRoot: "/Temp", CloudRecycleRoot: "/Recycle", LocalSTRMRoot: t.TempDir()})
	if err != nil {
		t.Fatal(err)
	}
	e := NewExecutor(fs, boundaryFailureAcquirer{}, pan115.NewCoordinator(0, nil), paths, nil, nil, nil, nil)
	called := false
	out, err := e.ExecuteBatch(context.Background(), BatchExecutionRequest{Mode: storage.AcquireShareReceive, TransferID: "boundary-failure", BeforeReceive: func(context.Context) error { called = true; return nil }})
	if err == nil || !called || out.TransferState != TransferUnknownRemote || len(fs.deletedDirs) != 0 {
		t.Fatalf("failed to retain uncertain provider facts: err=%v out=%+v deleted=%v", err, out, fs.deletedDirs)
	}
}

func (boundaryFailureAcquirer) PollOffline(context.Context, string) (float64, bool, error) {
	panic("offline polling is not authorized")
}
