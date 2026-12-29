package identity

import (
	"errors"
	"testing"
)

func TestNumberingSegmentFiniteBounds(t *testing.T) {
	seg := NumberingSegment{
		ID:            "seg-1",
		WorkID:        "tv:224839",
		SourceOrigin:  "tg:donghua",
		SourceEpStart: 158,
		SourceEpEnd:   180,
		TargetSeason:  1,
		TargetEpStart: 158,
		Active:        true,
	}

	got, err := seg.Resolve(nil, 179)
	if err != nil {
		t.Fatalf("unexpected error inside segment: %v", err)
	}
	if got.Season != 1 || got.Episode != 179 {
		t.Fatalf("got %+v, want S01E179", got)
	}

	// Extrapolating past observed finite bounds must be rejected.
	if _, err := seg.Resolve(nil, 181); !errors.Is(err, ErrSegmentOutOfBounds) {
		t.Fatalf("expected ErrSegmentOutOfBounds for E181, got %v", err)
	}
}

func TestResolveRedirectAndCycleGuard(t *testing.T) {
	redirects := map[string]string{
		"tv:326935:S01E01": "tv:259231:S02E01",
	}
	got, err := ResolveRedirect("tv:326935:S01E01", redirects)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if got != "tv:259231:S02E01" {
		t.Fatalf("got %s, want tv:259231:S02E01", got)
	}

	cyclic := map[string]string{
		"a": "b",
		"b": "a",
	}
	if _, err := ResolveRedirect("a", cyclic); !errors.Is(err, ErrRedirectCycle) {
		t.Fatalf("expected ErrRedirectCycle, got %v", err)
	}
}
