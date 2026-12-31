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
	PriorityP0Playback    Priority = 0 // P0: Playback direct_link & foreground directory browse
	PriorityP05Express    Priority = 1 // P0.5: Express fast-watch receive_share & move
	PriorityP1Background  Priority = 2 // P1: Unattended coalesced transfer & move
	PriorityP2Maintenance Priority = 3 // P2: Directory scan, temp GC, media header probe
)

var (
	ErrRiskControl = errors.New("pan115 risk control triggered")
	ErrAuthExpired = errors.New("pan115 cookie/auth expired")
	ErrCircuitOpen = errors.New("pan115 global risk circuit breaker open")
	ErrLinkInvalid = errors.New("pan115 share link invalid or cancelled")
)

type CircuitState struct {
	Open      bool      `json:"open"`
	Reason    string    `json:"reason"`
	TrippedAt time.Time `json:"tripped_at,omitempty"`
}

// Coordinator enforces global rate pacing, priority ordering, and an instant
// risk-control circuit breaker protecting the user's 115 account from bans.
type Coordinator struct {
	mu            sync.RWMutex
	circuitOpen   atomic.Bool
	tripReason    string
	trippedAt     time.Time
	onTrip        func(reason string)
	minInterval   time.Duration
	lastReqMu     sync.Mutex
	lastReqAt     time.Time
	networkGate   chan struct{}
	lastNetworkAt time.Time // accessed only within networkGate
}

func NewCoordinator(minInterval time.Duration, onTrip func(reason string)) *Coordinator {
	return &Coordinator{
		minInterval: minInterval,
		onTrip:      onTrip,
		networkGate: make(chan struct{}, 1),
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
// All priorities stop when the account circuit opens. This is the orchestration
// boundary; the HTTP client uses DoNetwork for the actual request boundary.
func (c *Coordinator) Do(ctx context.Context, pri Priority, fn func(ctx context.Context) error) error {
	if c.circuitOpen.Load() {
		return ErrCircuitOpen
	}
	if err := c.pace(ctx, pri); err != nil {
		return err
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	if c.circuitOpen.Load() {
		return ErrCircuitOpen
	}
	return c.run(ctx, fn)
}

// DoNetwork owns one actual HTTP operation at a time per configured account.
// It deliberately does not hold a lock around a whole pipeline transaction:
// callers already nest Do around multi-operation adapters. The serial gate
// covers the HTTP dispatch, reply evaluation and circuit trip before release.
func (c *Coordinator) DoNetwork(ctx context.Context, fn func(context.Context) error) error {
	if c.circuitOpen.Load() {
		return ErrCircuitOpen
	}
	select {
	case <-ctx.Done():
		return ctx.Err()
	case c.networkGate <- struct{}{}:
	}
	defer func() { <-c.networkGate }()
	if c.circuitOpen.Load() {
		return ErrCircuitOpen
	}
	// Pace all actual API operations, including uncached P0 playback.
	// Cache hits do not call this method.
	wait := time.Until(c.lastNetworkAt.Add(c.minInterval))
	if c.minInterval > 0 && wait > 0 {
		timer := time.NewTimer(wait)
		defer timer.Stop()
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-timer.C:
		}
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	if c.circuitOpen.Load() {
		return ErrCircuitOpen
	}
	c.lastNetworkAt = time.Now()
	return c.run(ctx, fn)
}

func (c *Coordinator) run(ctx context.Context, fn func(context.Context) error) error {
	err := fn(ctx)
	// Keep account-wide alerts categorical; provider response details may
	// contain URLs, file information or account data.
	if errors.Is(err, ErrRiskControl) {
		c.trip(ErrRiskControl.Error())
	} else if errors.Is(err, ErrAuthExpired) {
		c.trip(ErrAuthExpired.Error())
	}
	return err
}

func (c *Coordinator) trip(reason string) {
	c.mu.Lock()
	if c.circuitOpen.Load() {
		c.mu.Unlock()
		return
	}
	c.circuitOpen.Store(true)
	c.tripReason = reason
	c.trippedAt = time.Now().UTC()
	cb := c.onTrip
	c.mu.Unlock()
	if cb != nil {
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
