package db

import (
	"context"
	"database/sql"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestSingleWriterPoolSerializesConcurrentWrites(t *testing.T) {
	pool := NewSingleWriterPool("core", nil, nil, 64)
	defer func() {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		_ = pool.Close(ctx)
	}()

	var inFlight atomic.Int32
	var maxConcurrent atomic.Int32
	var completed atomic.Int32

	const total = 40
	var wg sync.WaitGroup
	wg.Add(total)
	for i := 0; i < total; i++ {
		go func() {
			defer wg.Done()
			err := pool.Write(context.Background(), func(ctx context.Context, _ *sql.Tx) error {
				cur := inFlight.Add(1)
				for {
					prev := maxConcurrent.Load()
					if cur <= prev || maxConcurrent.CompareAndSwap(prev, cur) {
						break
					}
				}
				time.Sleep(1 * time.Millisecond)
				inFlight.Add(-1)
				completed.Add(1)
				return nil
			})
			if err != nil {
				t.Errorf("write failed: %v", err)
			}
		}()
	}
	wg.Wait()

	if maxConcurrent.Load() != 1 {
		t.Fatalf("expected strictly serialized writes (max=1), got %d", maxConcurrent.Load())
	}
	if completed.Load() != total {
		t.Fatalf("completed=%d, want %d", completed.Load(), total)
	}
}

func TestPruneBackupsKeepsNewestSeven(t *testing.T) {
	dir := t.TempDir()
	base := time.Date(2026, 12, 20, 3, 0, 0, 0, time.UTC)
	for i := 0; i < 10; i++ {
		name := BackupFilename(base.AddDate(0, 0, i))
		if err := os.WriteFile(filepath.Join(dir, name), []byte("ok"), 0600); err != nil {
			t.Fatal(err)
		}
		if err := os.Link(filepath.Join(dir, name), backupOwnershipPath(dir, name)); err != nil {
			t.Fatal(err)
		}
	}
	// An old manually managed snapshot and arbitrary backup must survive.
	unowned := []string{"core-archive.db", BackupFilename(base.AddDate(0, 0, -40)), BackupFilename(base.AddDate(0, 0, -30))}
	for _, name := range unowned {
		if err := os.WriteFile(filepath.Join(dir, name), []byte("foreign"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	// A marker pointing to another inode is not evidence of ownership.
	if err := os.Link(filepath.Join(dir, unowned[0]), backupOwnershipPath(dir, unowned[2])); err != nil {
		t.Fatal(err)
	}

	removed, err := PruneBackups(dir, "core-", 7)
	if err != nil {
		t.Fatalf("PruneBackups failed: %v", err)
	}
	if len(removed) != 3 {
		t.Fatalf("removed %d files, want 3: %v", len(removed), removed)
	}
	for _, name := range unowned {
		if b, e := os.ReadFile(filepath.Join(dir, name)); e != nil || string(b) != "foreign" {
			t.Fatalf("foreign backup lost: %s %q %v", name, b, e)
		}
	}
}
