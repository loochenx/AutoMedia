package api

import (
	"automedia/internal/runtime/orchestrator"
	"context"
	"database/sql"
	"fmt"
	"net/http/httptest"
	"strings"
	"testing"

	"automedia/internal/catalogrecovery"
)

// The coordinates mirror the eight-series / 34-gap migration regression;
// every other fact (ids, dates, episode titles, assets) is synthetic.
func TestHistoryCatalog34IsVisibleNotActionable(t *testing.T) {
	s := readModelServer(t)
	ctx := context.Background()
	series := [][]int{{36, 42, 43, 47, 60, 61, 62, 63, 64, 65, 66, 67, 69}, {1, 2, 3, 4, 5}, {182, 188, 189, 190, 191}, {106, 107, 108, 109}, {172, 173}, {205, 206}, {2, 8}, {196}}
	const created = "2024-01-01T12:34:56.12345Z"
	var observations []catalogrecovery.Episode
	if err := s.store.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		for ix, missing := range series {
			work := fmt.Sprintf("tv:%d", ix+1)
			sub := fmt.Sprintf("sub-%d", ix)
			if _, err := tx.Exec("INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES(?,'tv',?,'fixture','x')", work, ix+1); err != nil {
				return err
			}
			if _, err := tx.Exec("INSERT INTO subscription(id,work_id,season_number,status,created_at,updated_at) VALUES(?,?,1,'active',?,'x')", sub, work, created); err != nil {
				return err
			}
			add := func(n int) {
				observations = append(observations, catalogrecovery.Episode{Sub: sub, Work: work, Season: 1, Number: n, Air: "2024-01-01", Created: "2024-01-01T12:34:56.123450"})
			}
			for _, n := range missing {
				add(n)
			}
			if ix == 0 {
				for n := 1; n <= 69; n++ {
					gap := false
					for _, v := range missing {
						if v == n {
							gap = true
						}
					}
					if gap {
						continue
					}
					id := fmt.Sprintf("native-%d", n)
					add(n)
					if _, err := tx.Exec("INSERT INTO media_episode(id,work_id,season_number,episode_number) VALUES(?,'tv:1',1,?)", id, n); err != nil {
						return err
					}
					if _, err := tx.Exec("INSERT INTO media_asset(id,work_id,episode_id,remote_id,remote_path,strm_path,status,created_at,updated_at) VALUES(?,'tv:1',?,?,'path','/no-op.strm','active','x','x')", id, id, id); err != nil {
						return err
					}
				}
			}
		}
		r, err := catalogrecovery.Project(ctx, tx, observations, false)
		if err != nil {
			return err
		}
		if r.CatalogOnly != 34 || r.DatedInventory != 56 {
			return fmt.Errorf("wrong projection %+v", r)
		}
		// Native sync changes ID, and a genuinely future episode exists.
		_, err = tx.Exec("INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES('new-id','tv:1',1,42,'2024-01-01'),('future','tv:1',1,70,'2999-01-01'),('unknown','tv:1',1,71,'')")
		return err
	}); err != nil {
		t.Fatal(err)
	}
	var page struct {
		Total, Searchable int
		Items             []struct {
			Group                       string
			CanSearch, RequiresDecision bool
			SearchTargetID, TaskID      *string
		}
	}
	projectRead(t, s.handleV6SubscriptionGaps, "/api/v1/subscriptions/gaps?limit=100", "", &page)
	if page.Total != 34 || len(page.Items) != 34 || page.Searchable != 0 {
		t.Fatalf("gap counts %+v", page)
	}
	for _, row := range page.Items {
		if row.CanSearch || row.RequiresDecision || row.SearchTargetID != nil || row.TaskID != nil || row.Group != "protected" {
			t.Fatalf("unsafe historical row %+v", row)
		}
	}
	var sub struct{ ExpectedCount, PresentCount, MissingCount int }
	projectRead(t, s.handleV6SubscriptionDetail, "/api/v1/subscriptions/sub-0", "sub-0", &sub)
	if sub.ExpectedCount != 69 || sub.PresentCount != 0 || sub.MissingCount != 0 {
		t.Fatalf("subscription %+v", sub)
	}
	var subs []struct {
		ID           string
		MissingCount int
	}
	projectRead(t, s.handleV6SubscriptionsList, "/api/v1/subscriptions", "", &subs)
	total := 0
	for _, row := range subs {
		total += row.MissingCount
	}
	if len(subs) != 8 || total != 34 {
		t.Fatalf("subscriptions list %+v", subs)
	}
	var lib struct{ ExpectedEpisodeCount, PresentEpisodeCount, MissingEpisodeCount int }
	projectRead(t, s.handleV6LibraryDetail, "/api/v1/library/tv:1", "tv:1", &lib)
	if lib.ExpectedEpisodeCount != 69 || lib.PresentEpisodeCount != 56 || lib.MissingEpisodeCount != 13 {
		t.Fatalf("library %+v", lib)
	}
	if _, err := s.resolveGapTarget(ctx, gapTargetID("sub-0", "new-id")); err == nil {
		t.Fatal("native sync or forged scoped target released hold")
	}
	err := s.store.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		return s.upsertOrderFromTask(ctx, tx, &v6TaskContext{WorkID: "tv:1", Season: 1, Episode: 42, CanonicalEpisodeID: "new-id", SubscriptionID: "sub-0"}, "search", "queued", "", "", "", false, false)
	})
	if err == nil {
		t.Fatal("manual path forged order for historical gap")
	}
	// A pack URL has no evidence of a safe file subset. No provider is configured.
	s.orch = orchestrator.New(s.store, nil, nil, nil, orchestrator.Config{})
	req := httptest.NewRequest("POST", "/api/v1/subscriptions/sub-0/pack/commit", strings.NewReader(`{"url":"https://example.invalid/test","operationId":"test","selections":[{"taskId":"new-id","fileId":"x"}]}`))
	req.SetPathValue("id", "sub-0")
	w := httptest.NewRecorder()
	s.handleV6PackCommit(w, req)
	if w.Code != 422 {
		t.Fatalf("historical pack accepted: %d %s", w.Code, w.Body.String())
	}
	for _, table := range []string{"acquisition_order", "job_run", "transfer_execution"} {
		var n int
		if err := s.store.Runtime.ReadDB().QueryRow("SELECT COUNT(*) FROM " + table).Scan(&n); err != nil || n != 0 {
			t.Fatalf("%s=%d err=%v", table, n, err)
		}
	}
}

// Missing-only restoration never authorizes a backfill of dates on stocked episodes.
func TestSubscriptionMissingOnlyHistoricalScope(t *testing.T) {
	s := readModelServer(t)
	ctx := context.Background()
	const created = "2024-01-01T12:00:00Z"
	if err := s.store.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		if _, err := tx.Exec("INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:1','tv',1,'fixture','x'); INSERT INTO subscription(id,work_id,season_number,status,created_at,updated_at) VALUES('s1','tv:1',1,'active',?,'x')", created); err != nil {
			return err
		}
		for i := 1; i <= 56; i++ {
			id := fmt.Sprintf("native-%d", i)
			if _, err := tx.Exec("INSERT INTO media_episode(id,work_id,season_number,episode_number) VALUES(?,'tv:1',1,?)", id, i); err != nil {
				return err
			}
			if _, err := tx.Exec("INSERT INTO media_asset(id,work_id,episode_id,remote_id,remote_path,strm_path,status,created_at,updated_at) VALUES(?,'tv:1',?,?,'/fixture','/fixture.strm','active','x','x')", id, id, id); err != nil {
				return err
			}
		}
		var history []catalogrecovery.Episode
		for i := 57; i <= 69; i++ {
			history = append(history, catalogrecovery.Episode{Sub: "s1", Work: "tv:1", Season: 1, Number: i, Air: "2024-01-01", Created: created})
		}
		report, err := catalogrecovery.Project(ctx, tx, history, false)
		if err != nil {
			return err
		}
		if report.CatalogOnly != 13 || report.DatedInventory != 0 {
			return fmt.Errorf("wrong synthetic projection: %+v", report)
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	var sub struct {
		ExpectedCount, PresentCount, MissingCount int
		Episodes                                  []struct {
			Episode                                              int
			WatchReason, FunctionLabel, InventoryState, AirState string
			TaskID                                               *string
			Aired                                                bool
		}
	}
	projectRead(t, s.handleV6SubscriptionDetail, "/api/v1/subscriptions/s1", "s1", &sub)
	if len(sub.Episodes) != 69 || sub.ExpectedCount != 13 || sub.PresentCount != 0 || sub.MissingCount != 0 {
		t.Fatalf("scope total=%d due=%d present=%d missing=%d", len(sub.Episodes), sub.ExpectedCount, sub.PresentCount, sub.MissingCount)
	}
	for _, e := range sub.Episodes {
		if e.Episode <= 56 {
			if e.Aired || e.AirState != "unknown" || e.InventoryState != "unverified" || e.WatchReason != "" {
				t.Fatalf("incorrect stocked row: %+v", e)
			}
		} else if !e.Aired || e.InventoryState != "unknown" || e.WatchReason != "historical_transfer" || e.FunctionLabel != historicalGapReason || e.TaskID != nil {
			t.Fatalf("incorrect historical row: %+v", e)
		}
	}
	for _, filter := range []string{"all", "protected", "watched"} {
		var gaps struct {
			Total, Searchable int
			Counts            map[string]int
			Items             []struct {
				Group, Reason               string
				CanSearch, RequiresDecision bool
				TaskID, SearchTargetID      *string
			}
		}
		projectRead(t, s.handleV6SubscriptionGaps, "/api/v1/subscriptions/gaps?filter="+filter, "", &gaps)
		if gaps.Total != 13 || gaps.Counts["protected"] != 13 || len(gaps.Items) != 13 || gaps.Searchable != 0 {
			t.Fatalf("filter %s incomplete: %+v", filter, gaps)
		}
		for _, e := range gaps.Items {
			if e.Group != "protected" || e.Reason != historicalGapReason || e.CanSearch || e.RequiresDecision || e.TaskID != nil || e.SearchTargetID != nil {
				t.Fatalf("bad filtered row: %+v", e)
			}
		}
	}
}

// Inventory uncertainty and current-task locks are not historical transfer
// records. A real native order on a held episode is still a readable fact.
func TestHistoricalAndCurrentGapUncertaintyStaySeparate(t *testing.T) {
	s := readModelServer(t)
	ctx := context.Background()
	const created = "2024-01-01T12:00:00Z"
	if err := s.store.Core.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.Exec(`INSERT INTO media_work(id,media_type,primary_tmdb_id,title,updated_at) VALUES('tv:1','tv',1,'fixture','x');
 INSERT INTO subscription(id,work_id,season_number,status,created_at,updated_at) VALUES('s1','tv:1',1,'active',?,'x');
 INSERT INTO media_episode(id,work_id,season_number,episode_number,air_date) VALUES
 ('e1','tv:1',1,1,'2024-01-01'),('e2','tv:1',1,2,'2024-01-01'),
 ('e4','tv:1',1,4,'2024-01-01'),('e5','tv:1',1,5,'2024-01-01'),('e6','tv:1',1,6,'2024-01-01');
 INSERT INTO media_asset(id,work_id,episode_id,remote_id,remote_path,strm_path,status,created_at,updated_at)
 VALUES('un','tv:1','e1','un','/fixture','/fixture.strm','unverified','x','x')`, created)
		if err != nil {
			return err
		}
		_, err = catalogrecovery.Project(ctx, tx, []catalogrecovery.Episode{
			{Sub: "s1", Work: "tv:1", Season: 1, Number: 2, Air: "2024-01-01", Created: created},
			{Sub: "s1", Work: "tv:1", Season: 1, Number: 3, Air: "2024-01-01", Created: created},
		}, false)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	if err := s.store.Runtime.Write(ctx, func(ctx context.Context, tx *sql.Tx) error {
		_, err := tx.Exec(`INSERT INTO acquisition_order(id,work_id,canonical_episode_id,trigger_type,trigger_ref_id,stage,status,active_lock_key,created_at,updated_at)
 VALUES ('held-job','tv:1','e2','subscription','s1','select','waiting_user','e2','x','x'),
 ('other-job','tv:1','e4','manual_wash','other','select','waiting_resource','e4','x','x'),
 ('decision-job','tv:1','e5','subscription','s1','select','waiting_user','e5','x','x')`)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	type gap struct {
		Episode                     int
		Group, Reason, WatchReason  string
		CanSearch, RequiresDecision bool
		TaskID, SearchTargetID      *string
	}
	type page struct {
		Total, Searchable int
		Counts            map[string]int
		Items             []gap
	}
	list := func(filter string) page {
		var v page
		projectRead(t, s.handleV6SubscriptionGaps, "/api/v1/subscriptions/gaps?filter="+filter, "", &v)
		return v
	}
	all := list("all")
	if all.Total != 6 || all.Searchable != 1 || all.Counts["protected"] != 2 || all.Counts["review"] != 3 || all.Counts["waiting"] != 1 {
		t.Fatalf("mixed count %+v", all)
	}
	rows := map[int]gap{}
	for _, row := range all.Items {
		rows[row.Episode] = row
	}
	for _, i := range []int{1, 2, 3, 4} {
		row := rows[i]
		if row.CanSearch || row.RequiresDecision || row.SearchTargetID != nil {
			t.Fatalf("uncertainty exposed action: %+v", row)
		}
	}
	if row := rows[1]; row.Group != "review" || row.TaskID != nil || row.WatchReason != "" || !strings.Contains(row.Reason, "库存待核实") {
		t.Fatalf("inventory falsely recorded as transfer: %+v", row)
	}
	if row := rows[2]; row.Group != "protected" || row.TaskID == nil || *row.TaskID != "held-job" || row.WatchReason != "historical_transfer" || row.Reason != historicalGapReason {
		t.Fatalf("held actual association lost: %+v", row)
	}
	if row := rows[3]; row.Group != "protected" || row.TaskID != nil || row.WatchReason != "historical_transfer" {
		t.Fatalf("fabricated historic task: %+v", row)
	}
	if row := rows[4]; row.Group != "review" || row.TaskID != nil || row.WatchReason != "" || !strings.Contains(row.Reason, "已有获取任务待核实") {
		t.Fatalf("current lock wrongly historic: %+v", row)
	}
	if row := rows[5]; row.Group != "review" || !row.RequiresDecision || row.CanSearch || row.TaskID == nil || *row.TaskID != "decision-job" {
		t.Fatalf("true decision was hidden: %+v", row)
	}
	if row := rows[6]; row.Group != "waiting" || !row.CanSearch || row.SearchTargetID == nil {
		t.Fatalf("normal gap changed: %+v", row)
	}
	for _, filter := range []string{"protected", "watched"} {
		filtered := list(filter)
		if filtered.Total != 2 || len(filtered.Items) != 2 || filtered.Items[0].Episode != 2 || filtered.Items[1].Episode != 3 {
			t.Fatalf("filtered protection %+v", filtered)
		}
	}
	if filtered := list("review"); filtered.Total != 3 || len(filtered.Items) != 3 {
		t.Fatalf("filtered uncertainty %+v", filtered)
	}
	var sub struct {
		ActiveTaskCount int
		Episodes        []struct {
			Episode                                            int
			TaskID                                             *string
			Status, WatchReason, FunctionLabel, InventoryState string
		}
	}
	projectRead(t, s.handleV6SubscriptionDetail, "/api/v1/subscriptions/s1", "s1", &sub)
	for _, row := range sub.Episodes {
		if row.Episode == 2 && (row.TaskID == nil || *row.TaskID != "held-job" || row.Status != "waiting_user" || row.WatchReason != "historical_transfer" || row.FunctionLabel != historicalGapReason) {
			t.Fatalf("real held job detail lost: %+v", row)
		}
		if row.Episode == 3 && (row.TaskID != nil || row.Status != "unverified" || row.WatchReason != "historical_transfer") {
			t.Fatalf("pure history created an active job: %+v", row)
		}
		if row.Episode == 1 && (row.WatchReason != "" || row.InventoryState != "unverified") {
			t.Fatalf("inventory fact changed: %+v", row)
		}
	}
	if _, err := s.resolveGapTarget(ctx, gapTargetID("s1", "e2")); err == nil {
		t.Fatal("held native order became searchable")
	}
	var count int
	if err := s.store.Runtime.ReadDB().QueryRow("SELECT COUNT(*) FROM acquisition_order").Scan(&count); err != nil || count != 3 {
		t.Fatalf("read paths changed orders: %d %v", count, err)
	}
}
