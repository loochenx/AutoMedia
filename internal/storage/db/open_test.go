package db

import (
	"context"
	"database/sql"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestOpenDualStoreAndBackupCore(t *testing.T) {
	ctx := context.Background()
	dataDir := t.TempDir()

	ds, err := OpenDualStore(ctx, dataDir)
	if err != nil {
		t.Fatalf("OpenDualStore failed: %v", err)
	}
	defer func() {
		if err := ds.Close(ctx); err != nil {
			t.Errorf("Close failed: %v", err)
		}
	}()

	// Verify core.db WAL mode.
	var mode string
	if err := ds.Core.ReadDB().QueryRowContext(ctx, "PRAGMA journal_mode;").Scan(&mode); err != nil {
		t.Fatalf("query journal_mode: %v", err)
	}
	if mode != "wal" {
		t.Fatalf("expected core.db journal_mode=wal, got %q", mode)
	}

	nowStr := time.Now().UTC().Format(time.RFC3339)

	// Insert primary media_work + Douban external anchor (逆天邪神年番1 -> Season 2).
	err = ds.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		if _, err := tx.ExecContext(ctx,
			`INSERT INTO media_work (id, media_type, primary_tmdb_id, title, updated_at) VALUES (?, ?, ?, ?, ?)`,
			"tv:235920", "tv", 235920, "逆天邪神", nowStr,
		); err != nil {
			return err
		}
		_, err := tx.ExecContext(ctx,
			`INSERT INTO work_external_anchor (id, primary_work_id, provider, external_id, title, mapped_season, created_at, updated_at)
			 VALUES (?, ?, ?, ?, ?, ?, ?, ?)`,
			"douban:36838657", "tv:235920", "douban", "36838657", "逆天邪神年番1", 2, nowStr, nowStr,
		)
		return err
	})
	if err != nil {
		t.Fatalf("insert work_external_anchor failed: %v", err)
	}

	var gotTitle string
	var gotSeason int
	if err := ds.Core.ReadDB().QueryRowContext(ctx,
		`SELECT title, mapped_season FROM work_external_anchor WHERE provider='douban' AND external_id='36838657'`,
	).Scan(&gotTitle, &gotSeason); err != nil {
		t.Fatalf("read back anchor failed: %v", err)
	}
	if gotTitle != "逆天邪神年番1" || gotSeason != 2 {
		t.Fatalf("expected (逆天邪神年番1, 2), got (%q, %d)", gotTitle, gotSeason)
	}

	// Write a runtime.db job_run row to verify hot DB schema.
	err = ds.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx,
			`INSERT INTO job_run (id, lane, job_kind, status, priority, payload_json, created_at, updated_at)
			 VALUES (?, ?, ?, ?, ?, ?, ?, ?)`,
			"job-1", "express", "express_transfer", "queued", 10, `{"ep":1}`, nowStr, nowStr,
		)
		return err
	})
	if err != nil {
		t.Fatalf("insert runtime job_run failed: %v", err)
	}

	// Run online backup of core.db using VACUUM INTO.
	backupDir := filepath.Join(dataDir, "backups")
	snapPath, _, err := ds.BackupCore(ctx, backupDir, time.Date(2026, 12, 29, 4, 0, 0, 0, time.UTC), 7)
	if err != nil {
		t.Fatalf("BackupCore failed: %v", err)
	}
	info, err := os.Stat(snapPath)
	if err != nil || info.Size() == 0 {
		t.Fatalf("expected non-empty backup file at %s, err=%v", snapPath, err)
	}
}

func TestCoreAndBackupNewFilesPrivateExistingModeUntouched(t *testing.T) {
	ctx := context.Background()
	dir := t.TempDir()
	d, e := OpenDualStore(ctx, dir)
	if e != nil {
		t.Fatal(e)
	}
	core := filepath.Join(dir, "core.db")
	stamp := time.Now()
	name, _, e := d.BackupCore(ctx, t.TempDir(), stamp, 7)
	if e != nil {
		t.Fatal(e)
	}
	for _, n := range []string{core, name} {
		i, e := os.Stat(n)
		if e != nil || i.Mode().Perm()&0077 != 0 {
			t.Fatalf("private file permissions: %s", filepath.Base(n))
		}
	}
	if _, _, e = d.BackupCore(ctx, filepath.Dir(name), stamp, 7); e == nil {
		t.Fatal("backup overwrote prior snapshot")
	}
	if e = d.Close(ctx); e != nil {
		t.Fatal(e)
	}
	if e = os.Chmod(core, 0640); e != nil {
		t.Fatal(e)
	}
	d, e = OpenDualStore(ctx, dir)
	if e != nil {
		t.Fatal(e)
	}
	defer d.Close(ctx)
	i, e := os.Stat(core)
	if e != nil || i.Mode().Perm() != 0640 {
		t.Fatal("existing permissions changed")
	}
}
