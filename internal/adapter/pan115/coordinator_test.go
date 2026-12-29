package pan115

import (
	"context"
	"errors"
	"testing"
	"time"
)

func TestGlobalRiskCircuitBreakerProtectsAccount(t *testing.T) {
	trippedReasons := make([]string, 0)
	coord := NewCoordinator(0, func(reason string) {
		trippedReasons = append(trippedReasons, reason)
	})

	// Simulate a 115 risk control response.
	err := coord.Do(context.Background(), PriorityP1Background, func(ctx context.Context) error {
		return ErrRiskControl
	})
	if !errors.Is(err, ErrRiskControl) {
		t.Fatalf("expected ErrRiskControl, got %v", err)
	}
	if !coord.State().Open || len(trippedReasons) != 1 {
		t.Fatalf("expected circuit open with 1 alert, state=%+v alerts=%v", coord.State(), trippedReasons)
	}

	// Background P1/P2 calls must be blocked immediately without hitting 115.
	called := false
	err = coord.Do(context.Background(), PriorityP2Maintenance, func(ctx context.Context) error {
		called = true
		return nil
	})
	if !errors.Is(err, ErrCircuitOpen) || called {
		t.Fatalf("expected ErrCircuitOpen without invoking fn, got err=%v called=%v", err, called)
	}

	// After user recovers account, ResetCircuit resumes normal execution.
	coord.ResetCircuit()
	err = coord.Do(context.Background(), PriorityP1Background, func(ctx context.Context) error {
		called = true
		return nil
	})
	if err != nil || !called {
		t.Fatalf("expected resumed execution after reset, err=%v called=%v", err, called)
	}
}

func TestPlaybackBypassesBackgroundPacing(t *testing.T) {
	coord := NewCoordinator(50*time.Millisecond, nil)
	start := time.Now()
	if err := coord.Do(context.Background(), PriorityP0Playback, func(ctx context.Context) error {
		return nil
	}); err != nil {
		t.Fatalf("playback failed: %v", err)
	}
	if elapsed := time.Since(start); elapsed > 20*time.Millisecond {
		t.Fatalf("P0 playback should not be delayed by pacing, took %v", elapsed)
	}
}
