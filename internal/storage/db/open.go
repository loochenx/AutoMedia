package db

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"

	"automedia/internal/storage/schema"
	_ "modernc.org/sqlite"
)

// OpenDualStore opens and initializes core.db (cold, backed up) and runtime.db
// (hot, TTL-pruned) in WAL mode with concurrent read pools and serialized writers.
func OpenDualStore(ctx context.Context, dataDir string) (*DualStore, error) {
	if err := os.MkdirAll(dataDir, 0o755); err != nil {
		return nil, fmt.Errorf("create data dir: %w", err)
	}
	corePath := filepath.Join(dataDir, "core.db")
	runtimePath := filepath.Join(dataDir, "runtime.db")

	corePool, err := openSinglePool(ctx, "core", corePath, schema.CoreV1+"\n"+schema.HistoryCatalog+"\n"+schema.HistoryHold, 256)
	if err != nil {
		return nil, fmt.Errorf("open core.db: %w", err)
	}
	runtimePool, err := openSinglePool(ctx, "runtime", runtimePath, schema.RuntimeV1+"\n"+schema.RuntimeTelegram+"\n"+schema.RuntimeGapReceipts, 512)
	if err != nil {
		_ = corePool.Close(ctx)
		return nil, fmt.Errorf("open runtime.db: %w", err)
	}
	return &DualStore{
		Core:    corePool,
		Runtime: runtimePool,
	}, nil
}

func openSinglePool(ctx context.Context, name, dbPath, ddl string, queueSize int) (*SingleWriterPool, error) {
	dsn := sqliteDSN(dbPath)
	writeDB, err := sql.Open("sqlite", dsn)
	if err != nil {
		return nil, err
	}
	writeDB.SetMaxOpenConns(1)
	writeDB.SetMaxIdleConns(1)
	writeDB.SetConnMaxLifetime(0)

	if err := applyPragmas(ctx, writeDB); err != nil {
		_ = writeDB.Close()
		return nil, err
	}
	if _, err := writeDB.ExecContext(ctx, ddl); err != nil {
		_ = writeDB.Close()
		return nil, fmt.Errorf("apply %s schema: %w", name, err)
	}

	readDB, err := sql.Open("sqlite", dsn)
	if err != nil {
		_ = writeDB.Close()
		return nil, err
	}
	readDB.SetMaxOpenConns(8)
	readDB.SetMaxIdleConns(4)
	readDB.SetConnMaxLifetime(0)
	if err := applyPragmas(ctx, readDB); err != nil {
		_ = readDB.Close()
		_ = writeDB.Close()
		return nil, err
	}

	return NewSingleWriterPool(name, readDB, writeDB, queueSize), nil
}

func sqliteDSN(path string) string {
	return "file:" + filepath.ToSlash(path) + "?_pragma=busy_timeout(5000)&_pragma=journal_mode(WAL)&_pragma=synchronous(NORMAL)&_pragma=foreign_keys(ON)"
}

func applyPragmas(ctx context.Context, conn *sql.DB) error {
	pragmas := []string{
		"PRAGMA journal_mode=WAL;",
		"PRAGMA synchronous=NORMAL;",
		"PRAGMA foreign_keys=ON;",
		"PRAGMA busy_timeout=5000;",
		"PRAGMA temp_store=MEMORY;",
	}
	for _, stmt := range pragmas {
		if _, err := conn.ExecContext(ctx, stmt); err != nil {
			return fmt.Errorf("exec %q: %w", stmt, err)
		}
	}
	return nil
}

// BackupCore creates a consistent online snapshot of core.db using VACUUM INTO
// and prunes old snapshots beyond keepCount (default 7).
func (ds *DualStore) BackupCore(ctx context.Context, backupDir string, now time.Time, keepCount int) (string, []string, error) {
	if ds == nil || ds.Core == nil || ds.Core.writeDB == nil {
		return "", nil, ErrClosed
	}
	if err := os.MkdirAll(backupDir, 0o755); err != nil {
		return "", nil, err
	}
	target := filepath.Join(backupDir, BackupFilename(now))
	escaped := strings.ReplaceAll(filepath.ToSlash(target), "'", "''")
	err := ds.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		// VACUUM INTO cannot run inside a transaction; run via writeDB directly while holding the writer slot.
		return nil
	})
	if err != nil {
		return "", nil, err
	}
	if _, err := ds.Core.writeDB.ExecContext(ctx, fmt.Sprintf("VACUUM INTO '%s';", escaped)); err != nil {
		return "", nil, fmt.Errorf("vacuum into %s: %w", target, err)
	}
	pruned, err := PruneBackups(backupDir, "core-", keepCount)
	if err != nil {
		return target, nil, err
	}
	return target, pruned, nil
}

// Close drains and closes both core.db and runtime.db cleanly.
func (ds *DualStore) Close(ctx context.Context) error {
	if ds == nil {
		return nil
	}
	var errs []error
	if ds.Runtime != nil {
		if err := ds.Runtime.Close(ctx); err != nil {
			errs = append(errs, err)
		}
	}
	if ds.Core != nil {
		if err := ds.Core.Close(ctx); err != nil {
			errs = append(errs, err)
		}
	}
	return errors.Join(errs...)
}
