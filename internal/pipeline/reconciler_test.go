package pipeline

import (
	"fmt"
	"testing"
)

func TestReconcilerProgressiveExpressSplitAndUnverifiedProtection(t *testing.T) {
	desired := make([]string, 0, 10)
	for i := 1; i <= 10; i++ {
		desired = append(desired, fmt.Sprintf("tv:100:S01E%02d", i))
	}
	assets := map[string]AssetStatus{
		"tv:100:S01E01": AssetActive,     // already owned
		"tv:100:S01E02": AssetUnverified, // scan failed -> MUST NOT re-download
	}
	locks := map[string]bool{
		"tv:100:S01E03": true, // already in flight
	}

	planned := ReconcileDesiredEpisodes(desired, assets, locks, LaneExpress, 3)
	if len(planned) != 7 {
		t.Fatalf("expected 7 missing episodes (E04..E10), got %d", len(planned))
	}
	// First 3 missing (E04, E05, E06) go Express; rest (E07..E10) go Unattended.
	for i, p := range planned {
		wantLane := LaneUnattended
		if i < 3 {
			wantLane = LaneExpress
		}
		if p.Lane != wantLane {
			t.Fatalf("planned[%d] (%s) lane=%s, want %s", i, p.CanonicalEpisodeID, p.Lane, wantLane)
		}
	}
}
