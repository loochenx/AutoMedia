package api

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"net/http/httptest"
	"net/url"
	"strconv"
	"testing"
	"time"

	"automedia/internal/adapter/pan115"
	"automedia/internal/runtime/lifecycle"
	"automedia/internal/storage/db"
)

func TestV6InboxPaginationAndExactHeldBookmark(t *testing.T) {
	ctx := context.Background()
	ds, err := db.OpenDualStore(ctx, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer ds.Close(ctx)
	srv := NewServer(lifecycle.NewManager(), NewSSEHub(), pan115.NewCoordinator(time.Millisecond, nil), "", "7.0.7-fixture")
	srv.AttachStore(ds)
	const orderSQL = `INSERT INTO acquisition_order (id,work_id,canonical_episode_id,trigger_type,stage,status,failure_code,created_at,updated_at)
		VALUES(?,'work',?,'manual_import','transfer','waiting_user',?,?,?)`
	const transferSQL = `INSERT INTO transfer_execution (id,provider,source_url,transfer_mode,canonical_link_key,idempotency_key,isolated_dir_path,state,error_code,updated_at,created_at)
		VALUES(?,'pan115','','share_receive',?,?,'/Temp/test',?,?,?,?)`
	const orderCount, transferCount = 205, 50
	if err := ds.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		for i := 0; i < orderCount; i++ {
			id := fmt.Sprintf("order_%03d", i)
			if _, err := tx.ExecContext(ctx, orderSQL, id, id, "identity_conflict", "2", "2"); err != nil {
				return err
			}
		}
		for i := 0; i < transferCount; i++ {
			id := fmt.Sprintf("transfer_%03d", i)
			if _, err := tx.ExecContext(ctx, transferSQL, id, id, id, "unknown_remote", "", "1", "1"); err != nil {
				return err
			}
		}
		// This old but still unresolved transfer must appear after every tied
		// newer row, not disappear because the SQL fetch capped at 50 or 200.
		if _, err := tx.ExecContext(ctx, orderSQL, "old_order", "episode-old", "unknown_remote", "0", "0"); err != nil {
			return err
		}
		if _, err := tx.ExecContext(ctx, transferSQL, "old_held", "old_source", "old_source/episodes/old", "failed", "unknown_remote", "0", "0"); err != nil {
			return err
		}
		_, err := tx.ExecContext(ctx, "INSERT INTO order_transfer_link(order_id,transfer_id) VALUES('old_order','old_held')")
		return err
	}); err != nil {
		t.Fatal(err)
	}
	type item struct {
		ID, Cursor, OwnerID, Reason string
	}
	type page struct {
		Items      []item
		NextCursor *string
		Total      int
		Counts     map[string]int
	}
	read := func(q string) page {
		t.Helper()
		w := httptest.NewRecorder()
		srv.handleV6ReviewsInbox(w, httptest.NewRequest("GET", "/api/v1/reviews/inbox?"+q, nil))
		if w.Code != 200 {
			t.Fatalf("%d: %s", w.Code, w.Body)
		}
		var result page
		if err := json.Unmarshal(w.Body.Bytes(), &result); err != nil {
			t.Fatal(err)
		}
		return result
	}
	const expected = orderCount + transferCount + 1
	var ids []string
	for cursor := ""; ; {
		result := read("limit=40&cursor=" + cursor)
		if result.Total != expected || result.Counts["transfer"] != expected || result.Counts["all"] != expected {
			t.Fatalf("incomplete counts: %#v", result)
		}
		for _, row := range result.Items {
			ids = append(ids, row.ID)
			if row.Cursor != strconv.Itoa(len(ids)) {
				t.Fatalf("cursor is not full-list position: %#v", row)
			}
		}
		if result.NextCursor == nil {
			break
		}
		cursor = *result.NextCursor
	}
	if len(ids) != expected || ids[expected-1] != "transfer:old_held" {
		t.Fatalf("incomplete traversal: %v", ids)
	}
	for i := 0; i < orderCount; i++ {
		if ids[i] != fmt.Sprintf("job:order_%03d", i) {
			t.Fatalf("unstable order/tie: %d: %s", i, ids[i])
		}
	}
	for i := 0; i < transferCount; i++ {
		if ids[orderCount+i] != fmt.Sprintf("transfer:transfer_%03d", i) {
			t.Fatalf("unstable transfer/tie: %d", i)
		}
	}
	for _, decisionID := range []string{"transfer:old_held", "job:old_order", "media:old_order", "job:order_204"} {
		result := read("decisionId=" + url.QueryEscape(decisionID) + "&limit=1&cursor=999")
		if result.Total != 1 || result.Counts["all"] != expected || len(result.Items) != 1 || result.Items[0].ID != decisionID {
			t.Fatalf("exact bookmark is not a complete projection: %s: %#v", decisionID, result)
		}
		if decisionID != "job:order_204" && (result.Items[0].OwnerID != "old_held" || result.Items[0].Reason != "original_request" || result.Items[0].Cursor != strconv.Itoa(expected)) {
			t.Fatalf("held order bookmark must point at the actual held transfer: %#v", result)
		}
	}
	last := read("scope=resources&limit=1&cursor=" + strconv.Itoa(expected-1))
	if len(last.Items) != 1 || last.Items[0].ID != "transfer:old_held" || last.NextCursor != nil {
		t.Fatalf("last cursor: %#v", last)
	}
	if result := read("cursor=9223372036854775807&limit=100"); result.Total != expected || len(result.Items) != 0 || result.NextCursor != nil {
		t.Fatalf("cursor overflow: %#v", result)
	}
}
