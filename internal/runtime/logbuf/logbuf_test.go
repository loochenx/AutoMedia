package logbuf

import "testing"

func TestBufferRingAndFiltering(t *testing.T) {
	b := New(3)
	b.Info("main", "boot")
	b.Warn("pansou", "rate limited")
	b.Error("pipeline", "timeout")
	b.Info("operations", "manual run")

	// Capacity 3 should have evicted "boot".
	all := b.Query(QueryOptions{Level: "all", Limit: 10})
	if len(all.Items) != 3 {
		t.Fatalf("all len = %d, want 3", len(all.Items))
	}
	if all.Items[0].Message != "manual run" || all.Items[2].Message != "rate limited" {
		t.Fatalf("unexpected order: %+v", all.Items)
	}

	problems := b.Query(QueryOptions{Level: "problems", Limit: 10})
	if len(problems.Items) != 2 {
		t.Fatalf("problems len = %d, want 2", len(problems.Items))
	}

	byCat := b.Query(QueryOptions{Category: "pansou", Limit: 10})
	if len(byCat.Items) != 1 || byCat.Items[0].Category != "pansou" {
		t.Fatalf("byCat = %+v", byCat.Items)
	}

	// Cursor pagination
	p1 := b.Query(QueryOptions{Level: "all", Limit: 2})
	if len(p1.Items) != 2 || p1.NextCursor == nil {
		t.Fatalf("p1 = %+v", p1)
	}
	p2 := b.Query(QueryOptions{Level: "all", Limit: 2, Cursor: *p1.NextCursor})
	if len(p2.Items) != 1 || p2.NextCursor != nil {
		t.Fatalf("p2 = %+v", p2)
	}
}
