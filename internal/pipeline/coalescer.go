package pipeline

import (
	"sync"
	"time"
)

type CoalesceCandidate struct {
	OrderID          string
	CanonicalLinkKey string
	Lane             Lane
}

type CoalescedBatch struct {
	CanonicalLinkKey string
	Lane             Lane
	OrderIDs         []string
}

// CoalesceTransfers groups multiple episode orders targeting the same normalized
// share/magnet link into a single transfer batch so 115 is called once instead of N times.
// If any member order is Express, the entire batch is promoted to Express.
func CoalesceTransfers(items []CoalesceCandidate, negCache *LinkNegativeCache, now time.Time) (batches []CoalescedBatch, skippedDead []string) {
	batches = make([]CoalescedBatch, 0)
	skippedDead = make([]string, 0)

	byKey := make(map[string]int)
	for _, item := range items {
		if negCache != nil && negCache.IsDead(item.CanonicalLinkKey, now) {
			skippedDead = append(skippedDead, item.OrderID)
			continue
		}
		if idx, exists := byKey[item.CanonicalLinkKey]; exists {
			batches[idx].OrderIDs = append(batches[idx].OrderIDs, item.OrderID)
			if item.Lane == LaneExpress {
				batches[idx].Lane = LaneExpress
			}
			continue
		}
		byKey[item.CanonicalLinkKey] = len(batches)
		batches = append(batches, CoalescedBatch{
			CanonicalLinkKey: item.CanonicalLinkKey,
			Lane:             item.Lane,
			OrderIDs:         []string{item.OrderID},
		})
	}
	return batches, skippedDead
}

type negativeEntry struct {
	Reason    string
	ExpiresAt *time.Time // nil means permanent dead link
}

// LinkNegativeCache prevents repeatedly submitting dead/cancelled 115 shares or magnets.
type LinkNegativeCache struct {
	mu      sync.RWMutex
	entries map[string]negativeEntry
}

func NewLinkNegativeCache() *LinkNegativeCache {
	return &LinkNegativeCache{
		entries: make(map[string]negativeEntry),
	}
}

func (c *LinkNegativeCache) MarkDead(linkKey, reason string, ttl time.Duration, now time.Time) {
	c.mu.Lock()
	defer c.mu.Unlock()
	var exp *time.Time
	if ttl > 0 {
		t := now.Add(ttl)
		exp = &t
	}
	c.entries[linkKey] = negativeEntry{Reason: reason, ExpiresAt: exp}
}

func (c *LinkNegativeCache) IsDead(linkKey string, now time.Time) bool {
	c.mu.RLock()
	defer c.mu.RUnlock()
	entry, ok := c.entries[linkKey]
	if !ok {
		return false
	}
	if entry.ExpiresAt != nil && now.After(*entry.ExpiresAt) {
		return false
	}
	return true
}
