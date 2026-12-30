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

	submitMu sync.RWMutex
	draining atomic.Bool
	ctx      context.Context
	cancel   context.CancelFunc
	wg       sync.WaitGroup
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
	for i := 0; i < expressWorkers; i++ {
		c.wg.Add(1)
		go c.worker(c.expressCh)
	}
	for i := 0; i < unattendedWorkers; i++ {
		c.wg.Add(1)
		go c.worker(c.unattendedCh)
	}
}

func (c *Center) worker(ch <-chan Job) {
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
				_ = job.Run(c.ctx)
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
