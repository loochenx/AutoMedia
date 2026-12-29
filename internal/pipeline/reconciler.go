package pipeline

// AssetStatus mirrors the 4-layer fact separation rule:
// a scan failure produces "unverified", NEVER "missing".
type AssetStatus string

const (
	AssetActive     AssetStatus = "active"
	AssetUnverified AssetStatus = "unverified"
	AssetMissing    AssetStatus = "missing"
)

type PlannedOrder struct {
	CanonicalEpisodeID string `json:"canonical_episode_id"`
	Lane               Lane   `json:"lane"`
}

// ReconcileDesiredEpisodes compares desired episodes against actual asset states
// and active locks.
// - "active" or "unverified" assets NEVER trigger re-download (4-layer fact protection).
// - When triggerLane is LaneExpress (manual/player subscription), the first
//   expressHeadCount missing episodes are scheduled on Express Fast-Watch lane so
//   the user can start watching within seconds, while the tail drops to Unattended
//   for coalesced background backfill.
func ReconcileDesiredEpisodes(
	desiredOrder []string,
	assetStates map[string]AssetStatus,
	activeLocks map[string]bool,
	triggerLane Lane,
	expressHeadCount int,
) []PlannedOrder {
	if expressHeadCount <= 0 {
		expressHeadCount = 3
	}
	planned := make([]PlannedOrder, 0)
	expressAssigned := 0
	for _, epID := range desiredOrder {
		if activeLocks[epID] {
			continue
		}
		st := assetStates[epID]
		if st == AssetActive || st == AssetUnverified {
			continue
		}
		lane := LaneUnattended
		if triggerLane == LaneExpress && expressAssigned < expressHeadCount {
			lane = LaneExpress
			expressAssigned++
		}
		planned = append(planned, PlannedOrder{
			CanonicalEpisodeID: epID,
			Lane:               lane,
		})
	}
	return planned
}
