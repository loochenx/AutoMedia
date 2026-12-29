package pipeline

import (
	"fmt"
	"testing"
	"time"
)

func TestCoalesceFortyEpisodesIntoOneTransfer(t *testing.T) {
	now := time.Date(2026, 12, 28, 12, 0, 0, 0, time.UTC)
	cache := NewLinkNegativeCache()
	cache.MarkDead("115:deadcode", "share_cancelled", 7*24*time.Hour, now)

	items := make([]CoalesceCandidate, 0, 41)
	for i := 1; i <= 40; i++ {
		lane := LaneUnattended
		if i == 1 {
			lane = LaneExpress // First episode Express promotes the shared batch
		}
		items = append(items, CoalesceCandidate{
			OrderID:          fmt.Sprintf("ord-%02d", i),
			CanonicalLinkKey: "115:fullseason40",
			Lane:             lane,
		})
	}
	items = append(items, CoalesceCandidate{
		OrderID:          "ord-dead",
		CanonicalLinkKey: "115:deadcode",
		Lane:             LaneUnattended,
	})

	batches, skipped := CoalesceTransfers(items, cache, now)
	if len(batches) != 1 {
		t.Fatalf("expected 1 coalesced batch, got %d", len(batches))
	}
	if len(batches[0].OrderIDs) != 40 || batches[0].Lane != LaneExpress {
		t.Fatalf("unexpected batch: len=%d lane=%s", len(batches[0].OrderIDs), batches[0].Lane)
	}
	if len(skipped) != 1 || skipped[0] != "ord-dead" {
		t.Fatalf("expected dead link order skipped, got %v", skipped)
	}
}
