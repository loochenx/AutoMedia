package jobcenter

import (
	"context"
	"errors"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestDrainFinishesEveryAcceptedJobDuringConcurrentSubmit(t *testing.T) {
	jc := New(DefaultConfig())
	jc.Start(2, 2)
	var accepted, completed atomic.Int32
	job := Job{Run: func(context.Context) error { completed.Add(1); return nil }}
	if err := jc.Submit(job); err != nil {
		t.Fatal(err)
	}
	accepted.Add(1)
	start := make(chan struct{})
	var callers sync.WaitGroup
	for i := 0; i < 32; i++ {
		callers.Add(1)
		go func() {
			defer callers.Done()
			<-start
			if err := jc.Submit(job); err == nil {
				accepted.Add(1)
			} else if !errors.Is(err, ErrDraining) {
				t.Errorf("submit: %v", err)
			}
		}()
	}
	close(start)
	if err := jc.Drain(context.Background()); err != nil {
		t.Fatal(err)
	}
	callers.Wait()
	if completed.Load() != accepted.Load() {
		t.Fatalf("completed %d of %d accepted jobs", completed.Load(), accepted.Load())
	}
}

func TestExpressLaneNeverBlockedByUnattended(t *testing.T) {
	jc := New(DefaultConfig())
	jc.Start(1, 1)

	blockBg := make(chan struct{})
	bgStarted := make(chan struct{})
	expressDone := make(chan struct{})

	if err := jc.Submit(Job{
		ID:   "bg-1",
		Lane: LaneUnattended,
		Run: func(ctx context.Context) error {
			close(bgStarted)
			<-blockBg
			return nil
		},
	}); err != nil {
		t.Fatalf("submit bg failed: %v", err)
	}
	<-bgStarted

	if err := jc.Submit(Job{
		ID:   "exp-1",
		Lane: LaneExpress,
		Run: func(ctx context.Context) error {
			close(expressDone)
			return nil
		},
	}); err != nil {
		t.Fatalf("submit express failed: %v", err)
	}

	select {
	case <-expressDone:
	case <-time.After(2 * time.Second):
		t.Fatal("express lane was blocked by unattended background worker")
	}

	close(blockBg)
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	if err := jc.Drain(ctx); err != nil {
		t.Fatalf("drain failed: %v", err)
	}

	if err := jc.Submit(Job{ID: "after-drain", Lane: LaneExpress}); !errors.Is(err, ErrDraining) {
		t.Fatalf("expected ErrDraining after drain, got %v", err)
	}
}
