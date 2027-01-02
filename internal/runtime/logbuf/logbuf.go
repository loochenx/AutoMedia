package logbuf

import (
	"fmt"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

// Entry represents one structured runtime log event compatible with the v6.8 WebFrontend LogEntry schema.
type Entry struct {
	EventID   string `json:"eventId"`
	Timestamp string `json:"timestamp"`
	Level     string `json:"level"`
	Category  string `json:"category"`
	Message   string `json:"message"`
}

// QueryOptions configures filtering and cursor pagination over the in-memory ring buffer.
type QueryOptions struct {
	Level    string
	Category string
	Since    string
	Until    string
	Cursor   string
	Limit    int
}

// Page matches the v6.8 LogPage JSON contract.
type Page struct {
	Items         []Entry `json:"items"`
	OldestEventAt *string `json:"oldestEventAt"`
	NewestEventAt *string `json:"newestEventAt"`
	NextCursor    *string `json:"nextCursor"`
}

// Buffer is a thread-safe bounded ring buffer of structured runtime logs.
type Buffer struct {
	mu      sync.RWMutex
	cap     int
	entries []Entry
	seq     atomic.Uint64
	onAdd   func(Entry)
}

func New(capacity int) *Buffer {
	if capacity <= 0 {
		capacity = 1000
	}
	return &Buffer{
		cap:     capacity,
		entries: make([]Entry, 0, min(capacity, 256)),
	}
}

// SetOnAdd registers an optional callback (e.g. SSE broadcaster) invoked outside the lock.
func (b *Buffer) SetOnAdd(fn func(Entry)) {
	b.mu.Lock()
	b.onAdd = fn
	b.mu.Unlock()
}

// Add appends a new structured log entry and evicts the oldest when at capacity.
func (b *Buffer) Add(level, category, message string) Entry {
	lvl := strings.ToUpper(strings.TrimSpace(level))
	if lvl == "" {
		lvl = "INFO"
	}
	cat := strings.TrimSpace(category)
	if cat == "" {
		cat = "main"
	}
	seq := b.seq.Add(1)
	entry := Entry{
		EventID:   fmt.Sprintf("evt_%06d", seq),
		Timestamp: time.Now().UTC().Format(time.RFC3339Nano),
		Level:     lvl,
		Category:  Redact(cat),
		Message:   Redact(strings.TrimSpace(message)),
	}

	b.mu.Lock()
	if len(b.entries) >= b.cap {
		copy(b.entries, b.entries[1:])
		b.entries[len(b.entries)-1] = entry
	} else {
		b.entries = append(b.entries, entry)
	}
	cb := b.onAdd
	b.mu.Unlock()

	if cb != nil {
		cb(entry)
	}
	return entry
}

func (b *Buffer) Info(category, message string) Entry {
	return b.Add("INFO", category, message)
}

func (b *Buffer) Warn(category, message string) Entry {
	return b.Add("WARNING", category, message)
}

func (b *Buffer) Error(category, message string) Entry {
	return b.Add("ERROR", category, message)
}

func levelMatches(entryLevel, filter string) bool {
	f := strings.ToLower(strings.TrimSpace(filter))
	if f == "" || f == "all" {
		return true
	}
	el := strings.ToUpper(entryLevel)
	if f == "problems" {
		return el == "WARNING" || el == "ERROR" || el == "CRITICAL"
	}
	return strings.EqualFold(el, f)
}

// Query returns matching entries ordered newest-first, along with oldest/newest timestamps and nextCursor.
func (b *Buffer) Query(opts QueryOptions) Page {
	limit := opts.Limit
	if limit <= 0 || limit > 500 {
		limit = 200
	}

	var sinceTime, untilTime time.Time
	var hasSince, hasUntil bool
	if t, err := time.Parse(time.RFC3339Nano, strings.TrimSpace(opts.Since)); err == nil {
		sinceTime = t
		hasSince = true
	} else if t, err := time.Parse(time.RFC3339, strings.TrimSpace(opts.Since)); err == nil {
		sinceTime = t
		hasSince = true
	}
	if t, err := time.Parse(time.RFC3339Nano, strings.TrimSpace(opts.Until)); err == nil {
		untilTime = t
		hasUntil = true
	} else if t, err := time.Parse(time.RFC3339, strings.TrimSpace(opts.Until)); err == nil {
		untilTime = t
		hasUntil = true
	}

	catFilter := strings.ToLower(strings.TrimSpace(opts.Category))
	cursor := strings.TrimSpace(opts.Cursor)

	b.mu.RLock()
	snapshot := make([]Entry, len(b.entries))
	copy(snapshot, b.entries)
	b.mu.RUnlock()

	page := Page{Items: make([]Entry, 0)}
	if len(snapshot) == 0 {
		return page
	}
	oldest := snapshot[0].Timestamp
	newest := snapshot[len(snapshot)-1].Timestamp
	page.OldestEventAt = &oldest
	page.NewestEventAt = &newest

	// Walk newest -> oldest.
	startIdx := len(snapshot) - 1
	if cursor != "" {
		found := false
		for i := len(snapshot) - 1; i >= 0; i-- {
			if snapshot[i].EventID == cursor {
				startIdx = i - 1
				found = true
				break
			}
		}
		if !found {
			return page
		}
	}

	for i := startIdx; i >= 0; i-- {
		e := snapshot[i]
		if !levelMatches(e.Level, opts.Level) {
			continue
		}
		if catFilter != "" {
			if !strings.Contains(strings.ToLower(e.Category), catFilter) &&
				!strings.Contains(strings.ToLower(e.Message), catFilter) {
				continue
			}
		}
		if hasSince || hasUntil {
			et, err := time.Parse(time.RFC3339Nano, e.Timestamp)
			if err == nil {
				if hasSince && et.Before(sinceTime) {
					continue
				}
				if hasUntil && et.After(untilTime) {
					continue
				}
			}
		}
		if len(page.Items) == limit {
			lastID := page.Items[len(page.Items)-1].EventID
			page.NextCursor = &lastID
			break
		}
		page.Items = append(page.Items, e)
	}
	return page
}
