package orchestrator

import (
	"context"
	"database/sql"
	"errors"
	"testing"

	"automedia/internal/adapter/pan115"
	"automedia/internal/pipeline"
	"automedia/internal/storage/db"
	"automedia/internal/storage/pathmap"
)

func TestUncertainTerminalTransferStillFencesSameIntent(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer ds.Close(ctx)
	intent := NewSQLiteIntentStore(ds)
	const insert = `INSERT INTO transfer_execution(id,transfer_mode,canonical_link_key,source_url,idempotency_key,isolated_dir_path,state,error_code,created_at,updated_at)
		 VALUES(?,'share_receive',?,'',?,'/Temp/test',?,?,'0',?)`
	if err := ds.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		// Same target exact key, changed pack subset, an old erroneously
		// archived row, and an explicit unknown on a cancelled local attempt.
		rows := [][]any{
			{"old", "sub:1:source", "sub:1:source/episodes/a", "failed", "unknown_remote", "0"},
			{"newer_terminal", "sub:1:source", "sub:1:source/episodes/b", "failed", "", "1"},
			{"history", "legacy-inconsistent", "sub:1:other/episodes/a/history/history", "failed", "unknown_remote", "0"},
			{"cancelled", "sub:1:cancel", "sub:1:cancel/episodes/a", "cancelled", "unknown_remote", "0"},
			{"known_failure", "sub:1:expired", "sub:1:expired/episodes/a", "failed", "share_expired", "0"},
			{"known_cancel", "sub:1:done", "sub:1:done/episodes/a", "cancelled", "", "0"},
			{"known_ready", "sub:1:ready", "sub:1:ready/episodes/a", "ready", "", "0"},
		}
		for _, row := range rows {
			if _, err := tx.ExecContext(ctx, insert, row...); err != nil {
				return err
			}
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	for _, key := range []string{"sub:1:source/episodes/a", "sub:1:source/episodes/b", "sub:1:source/episodes/c", "sub:1:other/episodes/b", "sub:1:cancel/episodes/a"} {
		if err := intent.RecordSubmitting(ctx, "should_not_exist", key, "/Temp/not-created"); !errors.Is(err, pipeline.ErrUnknownRemotePending) {
			t.Fatalf("unresolved original did not fence submission: %q: %v", key, err)
		}
	}
	// The real executor must stop before directory creation, provider
	// submission, cleanup, or delivery when the persisted intent is held.
	paths, err := pathmap.NewResolver(pathmap.Config{CloudLibraryRoot: "/Media", CloudTempRoot: "/Temp", CloudRecycleRoot: "/Recycle", LocalSTRMRoot: t.TempDir()})
	if err != nil {
		t.Fatal(err)
	}
	fake := &fakeStorageAcquirer{}
	executor := pipeline.NewExecutor(fake, fake, pan115.NewCoordinator(0, nil), paths, intent, nil, nil, nil)
	out, err := executor.ExecuteBatch(ctx, pipeline.BatchExecutionRequest{
		TransferID: "should_not_exist", IdempotencyKey: "sub:1:source/episodes/new", Targets: map[string]pipeline.EpisodeOrderTarget{
			"e": {OrderID: "ord", CanonicalEpisodeID: "e", FormalDirPath: "/Media/Test", FormalFilenameBase: "Test.S01E01"},
		},
	})
	if !errors.Is(err, pipeline.ErrUnknownRemotePending) || out.TransferState != pipeline.TransferUnknownRemote ||
		len(fake.ensuredDirs)+len(fake.acquiredURLs)+len(fake.deletedDirs)+len(fake.movedFiles) != 0 {
		t.Fatalf("executor touched provider before intent ownership: %v %v, fake=%+v", out.TransferState, err, fake)
	}
	if err := intent.RecordSubmitting(ctx, "should_not_exist", "sub:1:ready/episodes/a", "/Temp/not-created"); !errors.Is(err, pipeline.ErrTransferIdempotentConflict) {
		t.Fatalf("ready intent must not be overwritten: %v", err)
	}
	var count int
	if err := ds.Runtime.ReadDB().QueryRow(`SELECT COUNT(*) FROM transfer_execution WHERE idempotency_key LIKE '%/history/%' OR id='should_not_exist'`).Scan(&count); err != nil || count != 1 {
		t.Fatalf("blocked attempts unexpectedly mutated ledger: %d %v", count, err)
	}
	for _, retry := range []struct{ id, key, previous string }{
		{"retry_expired", "sub:1:expired/episodes/a", "known_failure"},
		{"retry_cancelled", "sub:1:done/episodes/a", "known_cancel"},
	} {
		if err := intent.RecordSubmitting(ctx, retry.id, retry.key, "/Temp/new"); err != nil {
			t.Fatal(err)
		}
		var key string
		if err := ds.Runtime.ReadDB().QueryRow("SELECT idempotency_key FROM transfer_execution WHERE id=?", retry.previous).Scan(&key); err != nil || key != retry.key+"/history/"+retry.previous {
			t.Fatalf("known terminal history was not retained: %q %v", key, err)
		}
	}
	// No promise that an unrelated account/source is fenced by this ledger.
	if err := intent.RecordSubmitting(ctx, "different_scope", "sub:2:source/episodes/a", "/Temp/other-scope"); err != nil {
		t.Fatal(err)
	}
}
