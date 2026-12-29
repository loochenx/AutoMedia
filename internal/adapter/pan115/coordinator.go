package pan115

import (
	"context"
	"errors"
	"sync"
	"sync/atomic"
	"time"
)

// Priority orders 115 API access so background scans never starve playback or Express fast-watch.
type Priority int

const (
	PriorityP0Playback   Priority = 0 // P0: Playback direct_link & foreground directory browse
	PriorityP05Express   Priority = 1 // P0.5: Express fast-watch receive_share & move
	PriorityP1Background Priority = 2 // P1: Unattended coalesced transfer & move
	PriorityP2Maintenance Priority = 3 // P2: Directory scan, temp GC, media header probe
)

var (
	ErrRiskControl  = errors.New("pan115 risk control triggered")
	ErrAuthExpired  = errors.New("pan115 cookie/auth expired")
	ErrCircuitOpen  = errors.New("pan115 global risk circuit breaker open")
	ErrLinkInvalid  = errors.New("pan115 share link invalid or cancelled")
)

type CircuitState struct {
	Open       bool      `json:"open"`
	Reason     string    `json:"reason"`
	TrippedAt  time.Time `json:"tripped_at,omitempty"`
}

// Coordinator enforces global rate pacing, priority ordering, and an instant
// risk-control circuit breaker protecting the user's 115 account from bans.
type Coordinator struct {
	mu           sync.RWMutex
	circuitOpen  atomic.Bool
	tripReason   string
	trippedAt    time.Time
	onTrip       func(reason string)
	minInterval  time.Duration
	lastReqMu    sync.Mutex
	lastReqAt    time.Time
}

func NewCoordinator(minInterval time.Duration, onTrip func(reason string)) *Coordinator {
	return &Coordinator{
		minInterval: minInterval,
		onTrip:      onTrip,
	}
}

func (c *Coordinator) State() CircuitState {
	c.mu.RLock()
	defer c.mu.RUnlock()
	return CircuitState{
		Open:      c.circuitOpen.Load(),
		Reason:    c.tripReason,
		TrippedAt: c.trippedAt,
	}
}

// ResetCircuit resumes background queues after the user completes QR/risk recovery.
func (c *Coordinator) ResetCircuit() {
	c.mu.Lock()
	c.tripReason = ""
	c.trippedAt = time.Time{}
	c.circuitOpen.Store(false)
	c.mu.Unlock()
}

// Do executes a 115 call under priority and global risk circuit breaker protection.
// When the circuit is open, P1/P2 background work is immediately rejected without hitting 115.
func (c *Coordinator) Do(ctx context.Context, pri Priority, fn func(ctx context.Context) error) error {
	if c.circuitOpen.Load() && pri >= PriorityP1Background {
		return ErrCircuitOpen
	}
	if err := c.pace(ctx, pri); err != nil {
		return err
	}
	err := fn(ctx)
	if errors.Is(err, ErrRiskControl) || errors.Is(err, ErrAuthExpired) {
		c.trip(err.Error())
	}
	return err
}

func (c *Coordinator) trip(reason string) {
	alreadyOpen := c.circuitOpen.Swap(true)
	c.mu.Lock()
	c.tripReason = reason
	c.trippedAt = time.Now().UTC()
	cb := c.onTrip
	c.mu.Unlock()
	if !alreadyOpen && cb != nil {
		cb(reason)
	}
}

func (c *Coordinator) pace(ctx context.Context, pri Priority) error {
	if c.minInterval <= 0 || pri == PriorityP0Playback {
		return ctx.Err()
	}
	c.lastReqMu.Lock()
	wait := time.Until(c.lastReqAt.Add(c.minInterval))
	if wait <= 0 {
		c.lastReqAt = time.Now()
		c.lastReqMu.Unlock()
		return ctx.Err()
	}
	c.lastReqAt = time.Now().Add(wait)
	c.lastReqMu.Unlock()

	timer := time.NewTimer(wait)
	defer timer.Stop()
	select {
	case <-timer.C:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}
