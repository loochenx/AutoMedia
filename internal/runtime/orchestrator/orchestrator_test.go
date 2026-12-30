package orchestrator

import (
	"context"
	"database/sql"
	"sync"
	"testing"
	"time"

	"automedia/internal/runtime/jobcenter"
	"automedia/internal/storage/db"
)

type spyPublisher struct {
	mu     sync.Mutex
	events []string
}

func (s *spyPublisher) Publish(eventType string, _ any) {
	s.mu.Lock()
	s.events = append(s.events, eventType)
	s.mu.Unlock()
}

func (s *spyPublisher) count() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return len(s.events)
}

func TestOrchestratorExpressReconcileAndPersistence(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatalf("open dual store: %v", err)
	}
	defer ds.Close(ctx)

	now := time.Now().UTC().Format(time.RFC3339)
	if err := ds.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.ExecContext(ctx, `INSERT INTO media_work (id, media_type, primary_tmdb_id, title, updated_at) VALUES ('tv:107371', 'tv', 107371, '一念永恒', ?)`, now)
		if err != nil {
			return err
		}
		_, err = tx.ExecContext(ctx, `INSERT INTO subscription (id, work_id, status, created_at, updated_at) VALUES ('sub_1', 'tv:107371', 'active', ?, ?)`, now, now)
		if err != nil {
			return err
		}
		_, err = tx.ExecContext(ctx, `INSERT INTO media_episode (id, work_id, season_number, episode_number, title) VALUES ('tv:107371:S01E01', 'tv:107371', 1, 1, '第 1 集')`)
		if err != nil {
			return err
		}
		_, err = tx.ExecContext(ctx, `INSERT INTO media_asset (id, work_id, episode_id, remote_id, remote_path, status, created_at, updated_at) VALUES ('a1', 'tv:107371', 'tv:107371:S01E01', 'r1', '/Media/1.strm', 'active', ?, ?)`, now, now)
		return err
	}); err != nil {
		t.Fatalf("seed core: %v", err)
	}

	jc := jobcenter.New(jobcenter.DefaultConfig())
	jc.Start(2, 2)
	defer jc.Drain(context.Background())

	pub := &spyPublisher{}
	orch := New(ds, jc, nil, pub, Config{Interval: time.Hour, ShadowMode: true})

	jobID, err := orch.EnqueueReconcile(ctx, "sub_1", jobcenter.LaneExpress, "manual")
	if err != nil {
		t.Fatalf("enqueue reconcile: %v", err)
	}

	// Poll runtime.db until succeeded (max 3s)
	deadline := time.Now().Add(3 * time.Second)
	var status string
	for time.Now().Before(deadline) {
		_ = ds.Runtime.ReadDB().QueryRow(`SELECT status FROM job_run WHERE id = ?`, jobID).Scan(&status)
		if status == "succeeded" {
			break
		}
		time.Sleep(25 * time.Millisecond)
	}
	if status != "succeeded" {
		t.Fatalf("job status = %q, want succeeded", status)
	}
	if err := jc.Drain(ctx); err != nil {
		t.Fatal(err)
	}
	pub.mu.Lock()
	defer pub.mu.Unlock()
	completed := false
	for _, event := range pub.events {
		if event == "express.ready" {
			t.Fatal("read-only job reported a new delivery")
		}
		if event == "express.completed" {
			completed = true
		}
	}
	if !completed {
		t.Fatal("missing job completion event")
	}
}
