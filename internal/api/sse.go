package api

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"sync"
	"time"
)

type Event struct {
	Type      string `json:"type"`
	Payload   any    `json:"payload"`
	Timestamp string `json:"timestamp"`
}

// SSEHub broadcasts real-time Express Live Activity progress, logs, and inbox counts.
type SSEHub struct {
	mu      sync.RWMutex
	clients map[chan []byte]struct{}
	done    chan struct{}
	stop    sync.Once
}

func NewSSEHub() *SSEHub {
	return &SSEHub{
		clients: make(map[chan []byte]struct{}),
		done:    make(chan struct{}),
	}
}

func (h *SSEHub) Publish(eventType string, payload any) {
	evt := Event{
		Type:      eventType,
		Payload:   payload,
		Timestamp: time.Now().UTC().Format(time.RFC3339),
	}
	raw, err := json.Marshal(evt)
	if err != nil {
		return
	}
	msg := fmt.Appendf(nil, "event: %s\ndata: %s\n\n", eventType, raw)

	h.mu.RLock()
	defer h.mu.RUnlock()
	for ch := range h.clients {
		select {
		case ch <- msg:
		default:
			// Slow client: drop best-effort nudge without blocking publishers.
		}
	}
}

// Event streams are console sessions too. Revalidate before delivering a new
// message (and on idle heartbeats); a logout, expiry or password change must
// not leave a previously opened tab subscribed. A failed storage read closes
// the stream rather than sending new data with stale authorization.
func (s *Server) handleConsoleEvents(w http.ResponseWriter, r *http.Request) {
	if s.sse == nil {
		consoleUnavailable(w)
		return
	}
	current := func() bool {
		ctx, cancel := context.WithTimeout(r.Context(), 2*time.Second)
		defer cancel()
		_, ok, err := s.v6.authenticate(r.WithContext(ctx))
		return ok && err == nil
	}
	s.sse.serve(w, r, current)
}

func (h *SSEHub) serve(w http.ResponseWriter, r *http.Request, current func() bool) {
	flusher, ok := w.(http.Flusher)
	if !ok {
		http.Error(w, "streaming unsupported", http.StatusInternalServerError)
		return
	}
	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "private, no-store")
	w.Header().Set("Connection", "keep-alive")
	w.Header().Set("X-Accel-Buffering", "no")

	ch := make(chan []byte, 32)
	h.mu.Lock()
	h.clients[ch] = struct{}{}
	h.mu.Unlock()
	defer func() {
		h.mu.Lock()
		delete(h.clients, ch)
		h.mu.Unlock()
	}()

	_, _ = w.Write([]byte(": connected\n\n"))
	flusher.Flush()

	heartbeat := time.NewTicker(25 * time.Second)
	defer heartbeat.Stop()

	for {
		select {
		case <-h.done:
			return
		case <-r.Context().Done():
			return
		case msg := <-ch:
			if !current() {
				return
			}
			if _, err := w.Write(msg); err != nil {
				return
			}
			flusher.Flush()
		case <-heartbeat.C:
			if !current() {
				return
			}
			if _, err := w.Write([]byte(": ping\n\n")); err != nil {
				return
			}
			flusher.Flush()
		}
	}
}

func (h *SSEHub) Stop() { h.stop.Do(func() { close(h.done) }) }
