package pipeline

import (
	"context"
	"errors"
	"os"
	"testing"

	"automedia/internal/adapter/pan115"
	"automedia/internal/adapter/storage"
	"automedia/internal/identity"
	"automedia/internal/storage/pathmap"
)

type failingMoveStorage struct {
	*fakeStorage
	failID string
}

func (f *failingMoveStorage) MoveAndRename(ctx context.Context, fileID, targetDirID, newName string) error {
	if fileID == f.failID {
		return errors.New("simulated move failure")
	}
	return f.fakeStorage.MoveAndRename(ctx, fileID, targetDirID, newName)
}

func TestP0_02_NoTitlePrefixFabrication(t *testing.T) {
	strmRoot := t.TempDir()
	resolver, err := pathmap.NewResolver(pathmap.Config{
		CloudLibraryRoot: "/Media",
		CloudTempRoot:    "/MediaTemp",
		CloudRecycleRoot: "/MediaRecycle",
		LocalSTRMRoot:    strmRoot,
	})
	if err != nil {
		t.Fatal(err)
	}
	fs := newFakeStorage()
	acq := &fakeAcquirer{
		store: fs,
		files: []storage.RemoteFile{
			{RemoteID: "r1", Name: "其他电视剧.S01E02.2160p.mkv", Path: "/凡人修仙传/其他电视剧.S01E02.2160p.mkv", SizeBytes: 1000},
		},
	}
	exec := NewExecutor(fs, acq, pan115.NewCoordinator(0, nil), resolver, nil, nil, nil, nil)
	res, err := exec.ExecuteBatch(context.Background(), BatchExecutionRequest{
		TransferID:     "tr_p002",
		IdempotencyKey: "idem_p002",
		Mode:           storage.AcquireShareReceive,
		SourceURL:      "share-p002",
		PlayBaseURL:    "/proxy/play",
		WorkCtx:        identity.WorkContext{WorkID: "tv:101", Title: "凡人修仙传"},
		Targets: map[string]EpisodeOrderTarget{
			"tv:101:S01E02": {OrderID: "ord_2", CanonicalEpisodeID: "tv:101:S01E02", FormalDirPath: "/Media/凡人修仙传/Season 1", FormalFilenameBase: "凡人修仙传.S01E02"},
		},
	})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(res.Delivered) != 0 || len(fs.moved) != 0 {
		t.Fatalf("expected wrong show file to be rejected, got delivered=%d moved=%v", len(res.Delivered), fs.moved)
	}
}

func TestP0_06_DeduplicateSameEpisodeInBatch(t *testing.T) {
	strmRoot := t.TempDir()
	resolver, err := pathmap.NewResolver(pathmap.Config{
		CloudLibraryRoot: "/Media",
		CloudTempRoot:    "/MediaTemp",
		CloudRecycleRoot: "/MediaRecycle",
		LocalSTRMRoot:    strmRoot,
	})
	if err != nil {
		t.Fatal(err)
	}
	fs := newFakeStorage()
	acq := &fakeAcquirer{
		store: fs,
		files: []storage.RemoteFile{
			{RemoteID: "small", Name: "凡人修仙传.S01E02.1080p.mkv", SizeBytes: 1000},
			{RemoteID: "large", Name: "凡人修仙传.S01E02.2160p.mkv", SizeBytes: 5000},
		},
	}
	exec := NewExecutor(fs, acq, pan115.NewCoordinator(0, nil), resolver, nil, nil, nil, nil)
	res, err := exec.ExecuteBatch(context.Background(), BatchExecutionRequest{
		TransferID:     "tr_p006",
		IdempotencyKey: "idem_p006",
		Mode:           storage.AcquireShareReceive,
		SourceURL:      "share-p006",
		PlayBaseURL:    "/proxy/play",
		WorkCtx:        identity.WorkContext{WorkID: "tv:101", Title: "凡人修仙传"},
		Targets: map[string]EpisodeOrderTarget{
			"tv:101:S01E02": {OrderID: "ord_2", CanonicalEpisodeID: "tv:101:S01E02", FormalDirPath: "/Media/凡人修仙传/Season 1", FormalFilenameBase: "凡人修仙传.S01E02"},
		},
	})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(res.Delivered) != 1 || res.Delivered[0].RemoteID != "large" {
		t.Fatalf("expected only largest version 'large' delivered, got %+v", res.Delivered)
	}
}

func TestP0_07_PartialBatchInvokesPerEpisodeCallback(t *testing.T) {
	strmRoot := t.TempDir()
	resolver, err := pathmap.NewResolver(pathmap.Config{
		CloudLibraryRoot: "/Media",
		CloudTempRoot:    "/MediaTemp",
		CloudRecycleRoot: "/MediaRecycle",
		LocalSTRMRoot:    strmRoot,
	})
	if err != nil {
		t.Fatal(err)
	}
	baseFS := newFakeStorage()
	fs := &failingMoveStorage{fakeStorage: baseFS, failID: "ep2"}
	acq := &fakeAcquirer{
		store: baseFS,
		files: []storage.RemoteFile{
			{RemoteID: "ep1", Name: "凡人修仙传.S01E01.2160p.mkv", SizeBytes: 5000},
			{RemoteID: "ep2", Name: "凡人修仙传.S01E02.2160p.mkv", SizeBytes: 4000},
		},
	}
	var callbackIDs []string
	exec := NewExecutor(fs, acq, pan115.NewCoordinator(0, nil), resolver, nil, nil, nil, nil)
	res, err := exec.ExecuteBatch(context.Background(), BatchExecutionRequest{
		TransferID:     "tr_p007",
		IdempotencyKey: "idem_p007",
		Mode:           storage.AcquireShareReceive,
		SourceURL:      "share-p007",
		PlayBaseURL:    "/proxy/play",
		WorkCtx:        identity.WorkContext{WorkID: "tv:101", Title: "凡人修仙传"},
		Targets: map[string]EpisodeOrderTarget{
			"tv:101:S01E01": {OrderID: "ord_1", CanonicalEpisodeID: "tv:101:S01E01", FormalDirPath: "/Media/凡人修仙传/Season 1", FormalFilenameBase: "凡人修仙传.S01E01"},
			"tv:101:S01E02": {OrderID: "ord_2", CanonicalEpisodeID: "tv:101:S01E02", FormalDirPath: "/Media/凡人修仙传/Season 1", FormalFilenameBase: "凡人修仙传.S01E02"},
		},
		OnEpisodeDelivered: func(ctx context.Context, del DeliveredEpisode) error {
			callbackIDs = append(callbackIDs, del.CanonicalEpisodeID)
			return nil
		},
	})
	if err == nil {
		t.Fatalf("expected error from ep2 move failure")
	}
	if len(callbackIDs) != 1 || callbackIDs[0] != "tv:101:S01E01" {
		t.Fatalf("expected ep1 callback persisted before ep2 failure, got %v (delivered=%d)", callbackIDs, len(res.Delivered))
	}
	if _, statErr := os.Stat(res.Delivered[0].LocalSTRMPath); statErr != nil {
		t.Fatalf("expected ep1 strm file on disk: %v", statErr)
	}
}
