package jobcenter

import (
	"context"
	"errors"
	"testing"
	"time"
)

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
