package lifecycle

import (
	"context"
	"errors"
	"sync"
	"sync/atomic"
)

// DrainHook is executed in reverse registration order during graceful shutdown.
type DrainHook struct {
	Name string
	Fn   func(ctx context.Context) error
}

// Manager coordinates root application lifecycle and atomic drain barriers
// for Docker SIGTERM and live self-updates.
type Manager struct {
	draining atomic.Bool
	mu       sync.Mutex
	hooks    []DrainHook
}

func NewManager() *Manager {
	return &Manager{}
}

// IsDraining reports whether the runtime has entered drain mode and must reject new work.
func (m *Manager) IsDraining() bool {
	return m.draining.Load()
}

// Register adds a shutdown hook executed in LIFO order during Drain.
func (m *Manager) Register(name string, fn func(ctx context.Context) error) {
	if fn == nil {
		return
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	m.hooks = append(m.hooks, DrainHook{Name: name, Fn: fn})
}

// Drain transitions the runtime into draining state and runs all hooks in LIFO order.
func (m *Manager) Drain(ctx context.Context) error {
	m.draining.Store(true)

	m.mu.Lock()
	hooks := make([]DrainHook, len(m.hooks))
	copy(hooks, m.hooks)
	m.mu.Unlock()

	var errs []error
	for i := len(hooks) - 1; i >= 0; i-- {
		if err := hooks[i].Fn(ctx); err != nil {
			errs = append(errs, err)
		}
	}
	return errors.Join(errs...)
}
