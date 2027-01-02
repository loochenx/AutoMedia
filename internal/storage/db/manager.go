package db

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

var (
	ErrWriteQueueFull = errors.New("sqlite write queue full")
	ErrClosed         = errors.New("database manager closed")
)

type writeReq struct {
	ctx  context.Context
	fn   func(ctx context.Context, tx *sql.Tx) error
	done chan error
}

// SingleWriterPool wraps a SQLite database with concurrent read connections
// and a bounded single-writer goroutine to eliminate "database is locked" errors.
type SingleWriterPool struct {
	name    string
	readDB  *sql.DB
	writeDB *sql.DB
	writeCh chan writeReq
	closed  atomic.Bool
	wg      sync.WaitGroup
	// Background projectors terminate with store shutdown. Guard enqueue/close
	// so their bounded writes cannot race closing the writer channel.
	submitMu sync.RWMutex
	done     chan struct{}
}

func NewSingleWriterPool(name string, readDB, writeDB *sql.DB, queueSize int) *SingleWriterPool {
	if queueSize <= 0 {
		queueSize = 128
	}
	p := &SingleWriterPool{
		name:    name,
		readDB:  readDB,
		writeDB: writeDB,
		writeCh: make(chan writeReq, queueSize),
		done:    make(chan struct{}),
	}
	p.wg.Add(1)
	go p.writeLoop()
	return p
}

func (p *SingleWriterPool) ReadDB() *sql.DB {
	return p.readDB
}

func (p *SingleWriterPool) writeLoop() {
	defer p.wg.Done()
	for req := range p.writeCh {
		req.done <- p.execTx(req.ctx, req.fn)
	}
}

func (p *SingleWriterPool) execTx(ctx context.Context, fn func(ctx context.Context, tx *sql.Tx) error) error {
	if ctx.Err() != nil {
		return ctx.Err()
	}
	if p.writeDB == nil {
		return fn(ctx, nil)
	}
	tx, err := p.writeDB.BeginTx(ctx, nil)
	if err != nil {
		return fmt.Errorf("%s begin tx: %w", p.name, err)
	}
	if err := fn(ctx, tx); err != nil {
		_ = tx.Rollback()
		return err
	}
	if err := tx.Commit(); err != nil {
		return fmt.Errorf("%s commit tx: %w", p.name, err)
	}
	return nil
}

// Write serializes a mutating transaction through the bounded single-writer queue.
func (p *SingleWriterPool) Done() <-chan struct{} { return p.done }
func (p *SingleWriterPool) Write(ctx context.Context, fn func(ctx context.Context, tx *sql.Tx) error) error {
	p.submitMu.RLock()
	if p.closed.Load() {
		p.submitMu.RUnlock()
		return ErrClosed
	}
	req := writeReq{
		ctx:  ctx,
		fn:   fn,
		done: make(chan error, 1),
	}
	select {
	case p.writeCh <- req:
		p.submitMu.RUnlock()
	case <-ctx.Done():
		p.submitMu.RUnlock()
		return ctx.Err()
	default:
		p.submitMu.RUnlock()
		return ErrWriteQueueFull
	}
	select {
	case err := <-req.done:
		return err
	case <-ctx.Done():
		return ctx.Err()
	}
}

// Checkpoint truncates the WAL journal during maintenance or graceful shutdown.
func (p *SingleWriterPool) Checkpoint(ctx context.Context) error {
	if p.writeDB == nil {
		return nil
	}
	return p.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, "PRAGMA wal_checkpoint(TRUNCATE);")
		return err
	})
}

// Close drains all queued writes, checkpoints WAL, and closes underlying pools.
func (p *SingleWriterPool) Close(ctx context.Context) error {
	p.submitMu.Lock()
	if p.closed.Swap(true) {
		p.submitMu.Unlock()
		return nil
	}
	close(p.done)
	close(p.writeCh)
	p.submitMu.Unlock()
	done := make(chan struct{})
	go func() {
		p.wg.Wait()
		close(done)
	}()
	select {
	case <-done:
	case <-ctx.Done():
		return ctx.Err()
	}
	var errs []error
	if p.writeDB != nil {
		_, _ = p.writeDB.ExecContext(ctx, "PRAGMA wal_checkpoint(TRUNCATE);")
		if err := p.writeDB.Close(); err != nil {
			errs = append(errs, err)
		}
	}
	if p.readDB != nil && p.readDB != p.writeDB {
		if err := p.readDB.Close(); err != nil {
			errs = append(errs, err)
		}
	}
	return errors.Join(errs...)
}

// SourceRequestScope is process memory shared by all provider-access facades
// over one open DualStore. Durable protection still lives in runtime.db.
// Failed is accessed only while holding Mu: a failed protection write cannot
// be bypassed by opening another API or scheduler facade in the same process.
type SourceRequestScope struct {
	Mu     sync.Mutex
	Failed bool
}

// DualStore separates high-value cold state (core.db) from regenerable hot state (runtime.db).
type DualStore struct {
	Core           *SingleWriterPool
	Runtime        *SingleWriterPool
	sourceRequests SourceRequestScope
}

func (ds *DualStore) SourceRequests() *SourceRequestScope { return &ds.sourceRequests }

// Mark a new snapshot as managed by this backup writer with an inode-bound
// hardlink. A name or timestamp alone is never authority to delete a file.
// Existing pre-marker backups and manually copied snapshots remain untouched.
func backupOwnershipPath(dir, name string) string {
	return filepath.Join(dir, ".automedia-managed-"+name)
}

func managedBackup(dir, name string) bool {
	path := filepath.Join(dir, name)
	data, err := os.Lstat(path)
	if err != nil || !data.Mode().IsRegular() || data.Mode().Perm() != 0600 {
		return false
	}
	marker, err := os.Lstat(backupOwnershipPath(dir, name))
	return err == nil && marker.Mode().IsRegular() && os.SameFile(data, marker)
}

// PruneBackups retains the newest keepCount managed timestamped snapshots.
// Foreign files, legacy backups, symlinks and replaced snapshot paths survive.
func PruneBackups(dir, prefix string, keepCount int) ([]string, error) {
	if keepCount <= 0 {
		keepCount = 7
	}
	info, err := os.Lstat(dir)
	if err != nil {
		return nil, err
	}
	if !info.IsDir() || info.Mode().Perm()&0022 != 0 {
		return nil, errors.New("backup directory is not exclusively writable")
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		return nil, err
	}
	var matched []string
	for _, e := range entries {
		name := e.Name()
		if !strings.HasPrefix(name, prefix) || !strings.HasSuffix(name, ".db") {
			continue
		}
		stamp := strings.TrimSuffix(strings.TrimPrefix(name, prefix), ".db")
		if ts, err := time.Parse("20060102-150405", stamp); err != nil || ts.Format("20060102-150405") != stamp {
			continue
		}
		if managedBackup(dir, name) {
			matched = append(matched, name)
		}
	}
	sort.Strings(matched) // timestamped names sort oldest -> newest
	removed := make([]string, 0)
	if len(matched) <= keepCount {
		return removed, nil
	}
	for _, name := range matched[:len(matched)-keepCount] {
		if !managedBackup(dir, name) {
			continue
		}
		full := filepath.Join(dir, name)
		if err := os.Remove(full); err != nil {
			return removed, err
		}
		removed = append(removed, name)
		if err := os.Remove(backupOwnershipPath(dir, name)); err != nil {
			return removed, err
		}
	}
	return removed, nil
}

// BackupFilename builds a deterministic UTC timestamped snapshot name for core.db.
func BackupFilename(now time.Time) string {
	return fmt.Sprintf("core-%s.db", now.UTC().Format("20060102-150405"))
}
