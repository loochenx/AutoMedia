package jobcenter

import (
	"context"
	"errors"
	"sync"
	"sync/atomic"
)

// Lane separates interactive Express Fast-Watch jobs from Unattended background work.
type Lane string

const (
	LaneExpress    Lane = "express"
	LaneUnattended Lane = "unattended"
)

var (
	ErrDraining  = errors.New("jobcenter is draining")
	ErrQueueFull = errors.New("jobcenter queue full")
)

type Job struct {
	ID   string
	Lane Lane
	Kind string
	Run  func(ctx context.Context) error
}

// Center is a dual-lane in-process worker pool guaranteeing that Express Fast-Watch
// requests never block behind Unattended background scans or bulk backfills.
type Center struct {
	expressCh    chan Job
	unattendedCh chan Job

	expressWorkers    int
	unattendedWorkers int
	expressRunning    atomic.Int32
	unattendedRunning atomic.Int32
	started           atomic.Bool

	submitMu sync.RWMutex
	draining atomic.Bool
	ctx      context.Context
	cancel   context.CancelFunc
	wg       sync.WaitGroup
}

// LaneStats reports live concurrency and queue depth for one JobCenter lane.
type LaneStats struct {
	Slots   int `json:"slots"`
	Running int `json:"running"`
	Queued  int `json:"queued"`
}

// CenterStats reports live JobCenter worker state across both lanes.
type CenterStats struct {
	Started    bool      `json:"started"`
	Draining   bool      `json:"draining"`
	Express    LaneStats `json:"express"`
	Unattended LaneStats `json:"unattended"`
}

// Stats returns a point-in-time snapshot of JobCenter worker utilization.
func (c *Center) Stats() CenterStats {
	if c == nil {
		return CenterStats{}
	}
	return CenterStats{
		Started:  c.started.Load(),
		Draining: c.draining.Load(),
		Express: LaneStats{
			Slots:   c.expressWorkers,
			Running: int(c.expressRunning.Load()),
			Queued:  len(c.expressCh),
		},
		Unattended: LaneStats{
			Slots:   c.unattendedWorkers,
			Running: int(c.unattendedRunning.Load()),
			Queued:  len(c.unattendedCh),
		},
	}
}

type Config struct {
	ExpressWorkers    int
	UnattendedWorkers int
	ExpressQueueSize  int
	BackgroundQueue   int
}

func DefaultConfig() Config {
	return Config{
		ExpressWorkers:    2,
		UnattendedWorkers: 2,
		ExpressQueueSize:  64,
		BackgroundQueue:   256,
	}
}

func New(cfg Config) *Center {
	if cfg.ExpressWorkers <= 0 {
		cfg.ExpressWorkers = 2
	}
	if cfg.UnattendedWorkers <= 0 {
		cfg.UnattendedWorkers = 2
	}
	if cfg.ExpressQueueSize <= 0 {
		cfg.ExpressQueueSize = 64
	}
	if cfg.BackgroundQueue <= 0 {
		cfg.BackgroundQueue = 256
	}
	ctx, cancel := context.WithCancel(context.Background())
	return &Center{
		expressCh:    make(chan Job, cfg.ExpressQueueSize),
		unattendedCh: make(chan Job, cfg.BackgroundQueue),
		ctx:          ctx,
		cancel:       cancel,
	}
}

// Start launches isolated worker pools for Express and Unattended lanes.
func (c *Center) Start(expressWorkers, unattendedWorkers int) {
	if expressWorkers <= 0 {
		expressWorkers = 2
	}
	if unattendedWorkers <= 0 {
		unattendedWorkers = 2
	}
	c.expressWorkers = expressWorkers
	c.unattendedWorkers = unattendedWorkers
	c.started.Store(true)
	for i := 0; i < expressWorkers; i++ {
		c.wg.Add(1)
		go c.worker(c.expressCh, &c.expressRunning)
	}
	for i := 0; i < unattendedWorkers; i++ {
		c.wg.Add(1)
		go c.worker(c.unattendedCh, &c.unattendedRunning)
	}
}

func (c *Center) worker(ch <-chan Job, running *atomic.Int32) {
	defer c.wg.Done()
	for {
		select {
		case <-c.ctx.Done():
			return
		case job, ok := <-ch:
			if !ok {
				return
			}
			if job.Run != nil {
				running.Add(1)
				_ = job.Run(c.ctx)
				running.Add(-1)
			}
		}
	}
}

// Submit enqueues a job into its target lane without blocking callers.
func (c *Center) Submit(job Job) error {
	c.submitMu.RLock()
	defer c.submitMu.RUnlock()
	if c.draining.Load() {
		return ErrDraining
	}
	ch := c.unattendedCh
	if job.Lane == LaneExpress {
		ch = c.expressCh
	}
	select {
	case ch <- job:
		return nil
	default:
		return ErrQueueFull
	}
}

// Drain stops accepting new jobs and waits for in-flight atomic work until ctx expires.
func (c *Center) Drain(ctx context.Context) error {
	if c.draining.Swap(true) {
		return nil
	}
	c.submitMu.Lock()
	close(c.expressCh)
	close(c.unattendedCh)
	c.submitMu.Unlock()

	done := make(chan struct{})
	go func() {
		c.wg.Wait()
		close(done)
	}()

	select {
	case <-done:
		c.cancel()
		return nil
	case <-ctx.Done():
		c.cancel()
		return ctx.Err()
	}
}
