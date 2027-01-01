package api

import (
	"automedia/internal/runtime/orchestrator"
)

func (s *Server) sourceRuntime() *orchestrator.Orchestrator {
	if s.orch != nil {
		return s.orch
	}
	if s.store == nil || s.store.Runtime == nil {
		return nil
	}
	// The API can be wired before its scheduler. This read-only facade shares
	// admission and fail-closed latch with the eventual scheduler on DualStore;
	// it is not started and cannot enqueue jobs or perform delivery.
	return orchestrator.New(s.store, nil, nil, nil, orchestrator.Config{ShadowMode: true})
}
