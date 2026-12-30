package telegram

import "testing"

func TestIncrementalHistoryWindow(t *testing.T) {
	for _, checkpoint := range []int{10, 110, 210} {
		req := historyRequest(nil, checkpoint, 100)
		if req.MinID != checkpoint || req.OffsetID != checkpoint+1 || req.AddOffset != -100 || req.Limit != 100 {
			t.Fatal(req)
		}
	}
	req := historyRequest(nil, 0, 200)
	if req.OffsetID != 0 || req.AddOffset != 0 || req.Limit != 200 {
		t.Fatal(req)
	}
}
